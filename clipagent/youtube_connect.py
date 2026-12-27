"""Connect your own YouTube channel through Google's normal sign-in (OAuth), using your own Google app.

You sign in on Google's page; the agent only receives a token for uploading and reading your channel.
Set the Google app's publishing status to "In production": in "Testing", Google ends the
connection after 7 days, which would quietly stop posting.
"""
from __future__ import annotations

import base64
import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import accounts, audit, vault
from .config import get_settings
from .models import Clip, OAuthCredential, PlatformAccount, Post, SystemFlag, utcnow
from .publishers.base import store_tokens
from .publishers.youtube import API, SCOPES, TOKEN_URL, YouTubePublisher

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
STATE = "youtube_oauth"


def client(s: Session) -> tuple[str, str]:
    v = vault.get(s, "youtube_client") or {}
    st = get_settings()
    return v.get("id") or st.youtube_client_id, v.get("secret") or st.youtube_client_secret


def save_client(s: Session, client_id: str, client_secret: str) -> None:
    client_id, client_secret = client_id.strip(), client_secret.strip()
    if not client_id.endswith(".apps.googleusercontent.com") or not client_secret:
        raise ValueError("paste both values from Google: the client ID ends in .apps.googleusercontent.com")
    vault.put(s, "youtube_client", {"id": client_id, "secret": client_secret})
    audit.log(s, "operator:dashboard", "system", None, "youtube.client_saved")


def start(s: Session, redirect_uri: str) -> str:
    cid, sec = client(s)
    if not (cid and sec):
        raise ValueError("save your Google app's client ID and secret first")
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    s.merge(SystemFlag(key=STATE, value={"state": hashlib.sha256(state.encode()).hexdigest(), "verifier": verifier,
                                         "redirect": redirect_uri, "at": utcnow().isoformat()}))
    chal = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return AUTH_URL + "?" + urlencode({
        "client_id": cid, "redirect_uri": redirect_uri, "response_type": "code", "scope": " ".join(SCOPES),
        "access_type": "offline", "prompt": "consent", "state": state,
        "code_challenge": chal, "code_challenge_method": "S256"})


def finish(s: Session, state: str, code: str) -> PlatformAccount:
    f = s.get(SystemFlag, STATE)
    v = f.value if f else {}
    fresh = v.get("at") and utcnow() - datetime.fromisoformat(v["at"]) < timedelta(minutes=15)
    if not (fresh and secrets.compare_digest(v.get("state", ""), hashlib.sha256((state or "").encode()).hexdigest())):
        raise ValueError("this sign-in link is old or was not started here; press Connect again")
    s.delete(f)                                             # one use
    cid, sec = client(s)
    r = httpx.post(TOKEN_URL, timeout=30, data={"grant_type": "authorization_code", "code": code, "client_id": cid,
                                                "client_secret": sec, "redirect_uri": v["redirect"],
                                                "code_verifier": v["verifier"]})
    if r.status_code >= 400:
        raise ValueError(f"Google refused the sign-in: {r.json().get('error_description') or r.json().get('error')}")
    tok = r.json()
    if not tok.get("refresh_token"):
        raise ValueError("Google gave no lasting permission; remove the app at myaccount.google.com/permissions and connect again")
    if SCOPES[0] not in tok.get("scope", ""):
        raise ValueError("the upload permission was not ticked on Google's page; connect again and allow it")
    r = httpx.get(f"{API}/channels", params={"part": "snippet,statistics,contentDetails", "mine": "true"},
                  headers={"Authorization": f"Bearer {tok['access_token']}"}, timeout=30)
    if r.status_code >= 400:
        raise ValueError(f"YouTube said: {r.json().get('error', {}).get('message', r.status_code)}")
    items = r.json().get("items") or []
    if not items:
        raise ValueError("that Google account has no YouTube channel yet; create one, then connect again")
    ch = items[0]
    handle = (ch["snippet"].get("customUrl") or ch["snippet"]["title"]).lstrip("@")
    acct = next((a for a in s.scalars(select(PlatformAccount).where(PlatformAccount.platform == "youtube"))
                 if a.external_id == ch["id"] or a.handle.lstrip("@").lower() == handle.lower()), None)
    if acct is None:
        acct = accounts.add_account(s, "youtube", handle,
                                    has_posting_history=int(ch.get("statistics", {}).get("videoCount", 0)) > 0)
    acct.external_id = ch["id"]
    store_tokens(s, acct, tok["access_token"], tok["refresh_token"], tok["scope"].split(), tok.get("expires_in"))
    audit.log(s, "operator:dashboard", "account", acct.id, "account.youtube_connected", handle=handle)
    return acct


def connected(s: Session) -> list[dict]:
    out = []
    for a in s.scalars(select(PlatformAccount).where(PlatformAccount.platform == "youtube")).all():
        cred = s.get(OAuthCredential, a.id)
        out.append({"id": str(a.id), "handle": "@" + a.handle.lstrip("@"),
                    "connected": bool(cred and not cred.revoked_at and a.external_id)})
    return out


def find_live(s: Session, post: Post, clip: Clip, acct: PlatformAccount):
    """Is this clip already on the channel? Matches our exact description among recent uploads."""
    from .instagram_connect import LiveRef
    from .publishers.base import raise_for
    token = YouTubePublisher()._token(s, acct)
    r = httpx.get(f"{API}/playlistItems", timeout=30, headers={"Authorization": f"Bearer {token}"}, params={
        "part": "snippet,status", "maxResults": 25, "playlistId": "UU" + acct.external_id[2:]})
    if r.status_code == 404:                                # a channel without any upload has no list yet
        return None
    raise_for(r, "youtube")
    norm = lambda t: re.sub(r"\s+", " ", t or "").strip()
    want = norm(YouTubePublisher.description(post.caption or clip.caption_text or ""))
    asked = post.consent_recorded_at
    asked = asked if asked is None or asked.tzinfo else asked.replace(tzinfo=timezone.utc)
    taken = {x for x in s.scalars(select(Post.external_post_id).where(Post.id != post.id)) if x}
    for it in r.json().get("items", []):
        sn = it["snippet"]
        vid = sn["resourceId"]["videoId"]
        at = datetime.fromisoformat(sn["publishedAt"].replace("Z", "+00:00"))
        if vid not in taken and norm(sn.get("description")) == want and it.get("status", {}).get("privacyStatus") == "public" \
                and (asked is None or at >= asked - timedelta(minutes=5)):
            return LiveRef(vid, f"https://www.youtube.com/shorts/{vid}", at)
    return None
