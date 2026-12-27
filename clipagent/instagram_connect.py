"""Connect your own Instagram professional accounts, and post an approved clip from the dashboard.

Connecting uses an access token you generate yourself in your Meta app
(Instagram API with Instagram login -> Generate token). The agent never sees your password:
you paste the token into the dashboard, it is checked against Instagram, then sealed with the
envelope encryption in crypto.py. Tokens last 60 days and are refreshed before they expire.
"""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import accounts, audit, versions
from .db import session_scope
from .models import Campaign, Clip, OAuthCredential, PlatformAccount, Post, utcnow
from .publishers.base import load_tokens, store_tokens
from .publishers.instagram import GRAPH_IG

SCOPES = ["instagram_business_basic", "instagram_business_content_publish"]
LONG_LIVED_S = 60 * 24 * 3600
REFRESH_WHEN_LEFT = timedelta(days=10)
MAX_HASHTAGS = 30      # Instagram's own limit
MAX_CAPTION = 2200


def _get(url: str, **params) -> dict:
    r = httpx.get(url, params=params, timeout=30)
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code >= 400 or "error" in body:
        msg = (body.get("error") or {}).get("message") or r.text[:300]
        raise ValueError(f"Instagram said: {msg}")
    return body


def _account_for(s: Session, handle: str) -> PlatformAccount:
    """Find the account by handle (stored without "@", any case), or add it."""
    for a in s.scalars(select(PlatformAccount).where(PlatformAccount.platform == "instagram")):
        if a.handle.lstrip("@").lower() == handle.lower():
            return a
    return accounts.add_account(s, "instagram", handle, has_posting_history=True)


def _check_kind(username: str, kind: str) -> None:
    if kind and kind.upper() not in ("BUSINESS", "MEDIA_CREATOR", "CREATOR"):
        raise ValueError(f"@{username} is a {kind.lower()} account; switch it to a "
                         "Professional (Creator or Business) account in the Instagram app first")


def _accounts_for_fb_token(token: str, ig_id_hint: str = "") -> tuple[list[tuple[str, str, str]], list[str]]:
    """Instagram accounts a Facebook/Unified-login token can post to. Returns (found, notes for the error)."""
    from .publishers.instagram import GRAPH_FB
    found: dict[str, tuple[str, str, str]] = {}
    notes: list[str] = []

    def probe(label, url, **params):
        try:
            return _get(url, access_token=token, **params)
        except ValueError as e:
            notes.append(f"{label}: {str(e).replace('Instagram said: ', '')[:140]}")
            return {}

    hint = re.sub(r"\D", "", ig_id_hint or "")
    if hint:                       # the Instagram account ID shown next to the username in the Meta app
        for host, label in ((GRAPH_FB, "account via Facebook"), (GRAPH_IG, "account via Instagram")):
            info = probe(label, f"{host}/{hint}", fields="id,username")
            if info.get("username"):
                found[hint] = (hint, info["username"], "BUSINESS")
                break
    if not found:                  # Unified-login tokens are "Instagram login compatible"
        me = probe("Instagram me", f"{GRAPH_IG}/me", fields="user_id,username,account_type")
        if me.get("username"):
            i = str(me.get("user_id") or me.get("id"))
            found[i] = (i, me["username"], me.get("account_type") or "")
    if not found:                  # Instagram accounts linked to Facebook Pages the token manages
        for pg in probe("pages", f"{GRAPH_FB}/me/accounts", fields="instagram_business_account{id,username}").get("data") or []:
            ig = pg.get("instagram_business_account") or {}
            if ig.get("id"):
                found[str(ig["id"])] = (str(ig["id"]), ig.get("username") or str(ig["id"]), "BUSINESS")
    if not found and not hint:
        notes.append("add the Instagram account ID shown next to the username in your Meta app")
    return list(found.values()), notes


def connect_with_token(s: Session, token: str, ig_id: str = "") -> PlatformAccount:
    """Check the token with Instagram, then add or update that account and store the token sealed.

    Accepts both token kinds Meta hands out: Instagram-login tokens (IG...) and Facebook / Unified-login
    tokens (EAA..., including never-expiring system-user tokens), which reach Instagram through a Page.
    """
    token = (token or "").strip()
    if not token:
        raise ValueError("paste the access token first")
    found: list[tuple[str, str, str]] = []            # (ig user id, username, account type)
    if token.startswith("IG"):
        me = _get(f"{GRAPH_IG}/me", fields="user_id,username,account_type", access_token=token)
        found.append((str(me.get("user_id") or me.get("id")), me["username"], me.get("account_type") or ""))
        expires = LONG_LIVED_S
    elif token.startswith("EAA"):
        found, notes = _accounts_for_fb_token(token, ig_id)
        if not found:
            raise ValueError("Meta accepted the token but no Instagram professional account came with it ("
                             + "; ".join(notes)[:400] + ")")
        expires = None                                  # system-user tokens don't expire
    else:
        raise ValueError("that doesn't look like an Instagram access token (they start with IG or EAA)")
    first = None
    for ig_id, username, kind in found:
        _check_kind(username, kind)
        acct = _account_for(s, username)
        acct.external_id = ig_id
        store_tokens(s, acct, token, None, SCOPES, expires)
        audit.log(s, "operator", "account", acct.id, "account.instagram_connected", handle=username,
                  account_type=kind or None)
        first = first or acct
    return first


def maybe_refresh(s: Session, acct: PlatformAccount) -> str:
    """Return a usable token, refreshing a long-lived Instagram token when under 10 days are left."""
    token, _, cred = load_tokens(s, acct)
    exp = cred.expires_at
    if exp is not None and exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    if token.startswith("IG") and exp and exp - datetime.now(timezone.utc) < REFRESH_WHEN_LEFT:
        try:
            body = _get(f"{GRAPH_IG.rsplit('/', 1)[0]}/refresh_access_token",
                        grant_type="ig_refresh_token", access_token=token)
            token = body["access_token"]
            store_tokens(s, acct, token, None, cred.scopes or SCOPES, int(body.get("expires_in", LONG_LIVED_S)))
            audit.log(s, "system", "account", acct.id, "account.token_refreshed")
        except (ValueError, KeyError):
            pass          # still valid for now; the dashboard shows the expiry date
    return token


def connected(s: Session) -> list[dict]:
    out = []
    for a in s.scalars(select(PlatformAccount).where(PlatformAccount.platform == "instagram")).all():
        cred = s.get(OAuthCredential, a.id)
        ok = bool(cred and not cred.revoked_at and a.external_id)
        out.append({"id": str(a.id), "handle": "@" + a.handle.lstrip("@"), "connected": ok,
                    "expires": cred.expires_at.date().isoformat() if ok and cred.expires_at else None})
    return out


def disconnect(s: Session, acct: PlatformAccount) -> None:
    cred = s.get(OAuthCredential, acct.id)
    if cred:
        cred.revoked_at = utcnow()
    audit.log(s, "operator", "account", acct.id, "account.instagram_disconnected")


# ------------------------------------------------------------------ caption + hashtags

def _hashtags(rules: dict) -> list[str]:
    tags = []
    for t in list(rules.get("required_hashtags") or []) + list(rules.get("hashtags") or []):
        t = t if t.startswith("#") else f"#{t}"
        if t.lower() not in (x.lower() for x in tags):
            tags.append(t)
    return tags


def default_caption(clip: Clip, camp: Campaign, platform: str = "instagram") -> str:
    rules = camp.rules_json or {}
    title = versions.get(clip, platform)["title"] or camp.title
    line = (rules.get("caption_template") or "{title}").replace("{title}", title)
    for ph in rules.get("required_phrases") or []:
        if ph.lower() not in line.lower():
            line += f" | {ph}"
    mentions = [m if m.startswith("@") else f"@{m}" for m in
                list(rules.get("required_mentions") or []) + list((rules.get("platform_mentions") or {}).get(platform) or [])]
    parts = [line]
    if mentions:
        parts.append(" ".join(dict.fromkeys(mentions)))
    tags = _hashtags(rules)
    if tags:
        parts.append(" ".join(tags))
    return "\n\n".join(parts)


def caption_problems(caption: str, camp: Campaign, platform: str = "instagram") -> list[str]:
    from .policy import missing_required_text
    rules = camp.rules_json or {}
    probs = []
    room = 4900 if platform == "youtube" else MAX_CAPTION
    if len(caption) > room:
        probs.append(f"caption is {len(caption)} characters; {platform.capitalize()} allows {room}")
    n = len(re.findall(r"(?<!\w)#\w+", caption))
    if n > MAX_HASHTAGS:
        probs.append(f"{n} hashtags; the limit is {MAX_HASHTAGS}")
    missing = missing_required_text(caption, rules)
    for m in (rules.get("platform_mentions") or {}).get(platform) or []:
        m = m if m.startswith("@") else f"@{m}"
        if m.lower() not in caption.lower():
            missing.append(m)
    if missing:
        probs.append("the brief needs " + ", ".join(missing) + " in the caption")
    for t in rules.get("banned_caption_words") or []:
        if t.lower() in caption.lower():
            probs.append(f'the brief does not allow "{t}" in the caption')
    return probs


# ------------------------------------------------------------------ Post button

def preview(s: Session, clip: Clip, acct: PlatformAccount | None, caption: str | None = None) -> dict:
    """What would happen if you pressed Post now: the caption and everything that blocks it."""
    from .policy import check_publish
    from .publishers import get_publisher
    from .publish import LIVE_CLIP
    camp = s.get(Campaign, clip.campaign_id)
    plat = acct.platform if acct else "instagram"
    caption = default_caption(clip, camp, plat) if caption is None else caption
    blockers, waits = list(caption_problems(caption, camp, plat)), []
    if why := versions.problem(clip, plat):
        blockers.append(why)
    if s.scalars(select(Post.id).where(Post.clip_id == clip.id, Post.platform == plat, Post.mode != "dry_run",
                                       Post.status.in_(("PUBLISHED", "PUBLISHING", "CLAIMED")))).first():
        blockers.append(f"this clip is already on {plat.capitalize()}")
    elif clip.state not in ("READY_MANUAL", "PUBLISHING", *LIVE_CLIP):
        blockers.append(f"clip is {clip.state.replace('_', ' ').lower()}, not ready to post")
    live = None
    if acct is not None:
        pub = get_publisher(plat, "direct")
        live = pub.__class__.__name__ != "DryRunPublisher"
        d = check_publish(s, clip, acct, "direct", publisher_supports_disclosure=pub.supports_disclosure,
                          publisher_supports_ai_label=pub.supports_ai_label, consent_recorded=True, caption=caption)
        blockers += [r for r in d.reasons if not r.startswith(("caption is missing", "daily cap reached"))]
        waits = pacing_problems(s, acct)                # only time fixes these: the queue waits for you
        cred = s.get(OAuthCredential, acct.id)
        if not (cred and not cred.revoked_at and acct.external_id):
            blockers.append(f"@{acct.handle.lstrip('@')} is not connected yet")
    return {"caption": caption, "blockers": blockers + waits, "hard_blockers": blockers, "live": live,
            "hashtags": len(re.findall(r"(?<!\w)#\w+", caption)), "chars": len(caption)}


def pacing_problems(s: Session, acct: PlatformAccount, now: datetime | None = None) -> list[str]:
    """The account's warm-up daily limit and the minimum gap between posts (same rules as the scheduler)."""
    from .config import get_settings
    from .policy import posts_in_last_24h
    now = now or datetime.now(timezone.utc)
    out = []
    cap, used = accounts.effective_cap(acct), posts_in_last_24h(s, acct.id, now)
    if s.scalar(select(Post.id).where(Post.account_id == acct.id, Post.status.in_(("CLAIMED", "PUBLISHING"))).limit(1)):
        out.append("another clip is being posted right now")
    times = sorted(p.published_at if p.published_at.tzinfo else p.published_at.replace(tzinfo=timezone.utc)
                   for p in s.scalars(select(Post).where(Post.account_id == acct.id, Post.status == "PUBLISHED",
                                                         Post.published_at >= now - timedelta(hours=24))))
    local = lambda d: d.astimezone().strftime("%H:%M")
    if used >= cap:
        nxt = f"; next one after {local(times[-cap] + timedelta(hours=24))}" if len(times) >= cap and cap else ""
        out.append(f"daily limit reached for @{acct.handle.lstrip('@')} ({used}/{cap} in 24 h){nxt}")
    gap = timedelta(minutes=get_settings().min_gap_minutes)
    if times and now - times[-1] < gap:
        out.append(f"{get_settings().min_gap_minutes} minutes between posts: next one after {local(times[-1] + gap)}")
    return out


POSTABLE = ("instagram", "youtube")
_running: set[str] = set()


def post_now(s: Session, clip: Clip, acct: PlatformAccount, caption: str) -> Post:
    """You pressed Post: record your consent, save the caption, and publish in the background."""
    if acct.platform not in POSTABLE:
        raise ValueError("pick an Instagram or YouTube account")
    pv = preview(s, clip, acct, caption)
    if pv["blockers"]:
        raise ValueError("can't post yet: " + "; ".join(pv["blockers"]))
    if str(clip.id) in _running:
        raise ValueError("this clip is already being posted")
    if clip.state == "READY_MANUAL":
        clip.caption_text, clip.account_id = caption, acct.id
    key = f"{clip.id}:{acct.platform}:publish"
    post = s.scalars(select(Post).where(Post.idempotency_key == key)).first()
    if post and post.status in ("PUBLISHED", "PUBLISHING", "CLAIMED", "CHECKING"):
        raise ValueError(f"already {post.status.lower()}")
    if post is None:
        post = Post(clip_id=clip.id, account_id=acct.id, platform=acct.platform, mode="direct",
                    idempotency_key=key)
        s.add(post)
    post.account_id, post.mode, post.status = acct.id, "direct", "CLAIMED"   # not SCHEDULED: the worker's own pass must not pick it up too
    post.scheduled_for, post.last_error, post.caption = utcnow(), None, caption
    if not post.attempts:                          # a retry keeps the first request time: find_live() searches from there
        post.consent_recorded_at = utcnow()
    s.flush()
    audit.log(s, "operator:dashboard", "post", post.id, "post.requested", account=acct.handle)
    pid, cid = post.id, str(clip.id)
    _running.add(cid)

    def work():
        try:
            publish_claimed(pid)
            with session_scope() as s2:
                p = s2.get(Post, pid)
                if p.status in ("RETRY", "CLAIMED"):          # you are at the screen: say so instead of retrying
                    p.status = "FAILED"
                    p.last_error = p.last_error or f"{p.platform.capitalize().replace('tube', 'Tube')} has been failing; try again in half an hour"
                    s2.get(Clip, p.clip_id).last_error = p.last_error
        finally:
            _running.discard(cid)

    s.commit()
    threading.Thread(target=work, daemon=True).start()
    return post


def publish_claimed(pid) -> None:
    """Publish one post that this process has claimed (status CLAIMED), and leave the clip in a clear state.
    Ends as PUBLISHED, BLOCKED, FAILED, RETRY (temporary problem) or CLAIMED (nothing was tried)."""
    from .publish import mark_published, publish_one
    from .transitions import transition
    with session_scope() as s:
        p = s.get(Post, pid)
        c, acct = s.get(Clip, p.clip_id), s.get(PlatformAccount, p.account_id)
        try:
            if p.attempts:                                     # an earlier try may have gone out after all
                ref = find_live(s, p, c, acct)
                if ref:
                    p.external_post_id, p.published_at = ref.external_id, ref.published_at
                    mark_published(s, p, ref.url, "worker:publish")
                    return
            publish_one(s, p, log=lambda *_: None)
        except Exception as e:  # noqa: BLE001
            s.rollback()
            p = s.get(Post, pid)
            p.status, p.last_error = "RETRY", f"{type(e).__name__}: {e}"[:2000]
        c = s.get(Clip, p.clip_id)
        if p.status == "PUBLISHED":
            c.last_error = None
            return
        if p.status == "CLAIMED":
            return
        # nothing confirmed live: back to Ready to post, with the reason on the card
        if c.state == "PUBLISHING":
            transition(s, c, "PUBLISH_FAILED", "worker:publish", reason="post failed")
        if c.state == "PUBLISH_FAILED":
            transition(s, c, "READY_MANUAL", "worker:publish", reason="post failed; try again")
        elif c.state in ("NEEDS_HUMAN", "SCHEDULED"):
            audit.log(s, "worker:publish", "clip", c.id, "state.READY_MANUAL", frm=c.state,
                      to="READY_MANUAL", reason="post failed; try again")
            c.state = "READY_MANUAL"
        if p.status == "SCHEDULED":                            # publish_one's word for "temporary, try later"
            p.status = "RETRY"
        elif p.status not in ("BLOCKED", "RETRY"):
            p.status = "FAILED"
        c.last_error = p.last_error


@dataclass
class LiveRef:
    external_id: str
    url: str | None
    published_at: datetime


def find_live(s: Session, post: Post, clip: Clip, acct: PlatformAccount) -> LiveRef | None:
    """Is this clip already on the account? Matches the exact caption among recent posts made since you
    asked for it, ignoring posts that belong to other clips. Raises if Instagram can't be asked."""
    if acct.platform == "youtube":
        from .youtube_connect import find_live as yt_find
        return yt_find(s, post, clip, acct)
    token = maybe_refresh(s, acct)
    from .publishers.instagram import graph_for
    body = _get(f"{graph_for(token)}/{acct.external_id}/media", fields="id,caption,permalink,timestamp",
                limit=25, access_token=token)
    taken = {x for x in s.scalars(select(Post.external_post_id).where(Post.id != post.id)) if x}
    norm = lambda t: re.sub(r"\s+", " ", t or "").strip()
    asked = post.consent_recorded_at
    asked = asked if asked is None or asked.tzinfo else asked.replace(tzinfo=timezone.utc)
    for m in body.get("data") or []:
        at = datetime.strptime(m["timestamp"], "%Y-%m-%dT%H:%M:%S%z")
        if m["id"] not in taken and norm(m.get("caption")) == norm(post.caption or clip.caption_text) \
                and (asked is None or at >= asked - timedelta(minutes=5)):
            return LiveRef(m["id"], m.get("permalink"), at)
    return None
