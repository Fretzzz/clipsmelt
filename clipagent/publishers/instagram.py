"""Instagram Reels via the Instagram Graph API (Professional accounts only).

Flow: create a REELS container with resumable upload -> upload bytes to rupload ->
poll status_code until FINISHED -> media_publish. The rolling 24 h publish limit is read
from content_publishing_limit at runtime instead of being hard-coded.
Store the Instagram user id in platform_accounts.external_id.
"""
from __future__ import annotations

import os
import time

import httpx
from sqlalchemy.orm import Session

from ..models import PlatformAccount
from ..retry import PermanentInput, Transient
from .base import Preflight, PostRef, PublishRequest, load_tokens, raise_for

GRAPH_VERSION = os.environ.get("GRAPH_API_VERSION", "v23.0")
GRAPH_FB = f"https://graph.facebook.com/{GRAPH_VERSION}"
GRAPH_IG = f"https://graph.instagram.com/{GRAPH_VERSION}"     # tokens from "Instagram API with Instagram login"


def graph_for(token: str) -> str:
    """Instagram-login tokens (IG...) talk to graph.instagram.com; Facebook-login tokens (EAA...) to graph.facebook.com."""
    return GRAPH_IG if token.startswith("IG") else GRAPH_FB
RUPLOAD = f"https://rupload.facebook.com/ig-api-upload/{GRAPH_VERSION}"


class InstagramPublisher:
    platform = "instagram"
    # Branded-content (paid partnership) and AI labels are not settable for Reels through
    # this API as verified; the policy engine denies those cases and you post manually.
    supports_disclosure = False
    supports_ai_label = False

    def _ctx(self, s: Session, acct: PlatformAccount) -> tuple[str, str]:
        if not acct.external_id:
            raise PermanentInput("Instagram account has no external_id (IG user id)")
        from ..instagram_connect import maybe_refresh
        token = maybe_refresh(s, acct)
        return token, acct.external_id

    def preflight(self, s: Session, req: PublishRequest) -> Preflight:
        reasons, info = [], {}
        token, ig = self._ctx(s, req.account)
        G = graph_for(token)
        r = httpx.get(f"{G}/{ig}/content_publishing_limit",
                      params={"fields": "quota_usage,config", "access_token": token}, timeout=30)
        raise_for(r, "instagram")
        data = (r.json().get("data") or [{}])[0]
        usage = data.get("quota_usage", 0)
        total = (data.get("config") or {}).get("quota_total", 50)
        info.update(quota_usage=usage, quota_total=total)
        if usage >= total:
            reasons.append(f"Instagram publish limit reached ({usage}/{total})")
        if req.disclosure and not self.supports_disclosure:
            reasons.append("paid-partnership label cannot be set via the API")
        if req.synthetic_media and not self.supports_ai_label:
            reasons.append("AI label cannot be set via the API")
        return Preflight(not reasons, reasons, info)

    def publish(self, s: Session, req: PublishRequest) -> PostRef:
        token, ig = self._ctx(s, req.account)
        G = graph_for(token)
        r = httpx.post(f"{G}/{ig}/media", timeout=60, data={
            "media_type": "REELS", "upload_type": "resumable", "caption": req.caption[:2200],
            "share_to_feed": "true", "access_token": token})
        raise_for(r, "instagram")
        container = r.json()["id"]
        size = req.video.stat().st_size
        with req.video.open("rb") as f:
            up = httpx.post(f"{RUPLOAD}/{container}", content=f.read(), timeout=None, headers={
                "Authorization": f"OAuth {token}", "offset": "0", "file_size": str(size)})
        raise_for(up, "instagram")
        for _ in range(60):  # up to ~5 minutes
            st = httpx.get(f"{G}/{container}", params={"fields": "status_code,status",
                                                           "access_token": token}, timeout=30)
            raise_for(st, "instagram")
            code = st.json().get("status_code")
            if code == "FINISHED":
                break
            if code in ("ERROR", "EXPIRED"):
                raise PermanentInput(f"instagram container {code}: {st.json().get('status')}")
            time.sleep(5)
        else:
            raise Transient("instagram container still processing")
        pub = httpx.post(f"{G}/{ig}/media_publish", timeout=60,
                         data={"creation_id": container, "access_token": token})
        raise_for(pub, "instagram")
        media_id = pub.json()["id"]
        link = httpx.get(f"{G}/{media_id}", params={"fields": "permalink", "access_token": token},
                         timeout=30)
        url = link.json().get("permalink") if link.status_code < 400 else None
        return PostRef("instagram", media_id, url, "live")

    def poll(self, s: Session, account: PlatformAccount, ref: PostRef) -> PostRef:
        return ref

    def metrics(self, s: Session, account: PlatformAccount, ref: PostRef) -> dict:
        token, _ = self._ctx(s, account)
        G = graph_for(token)
        r = httpx.get(f"{G}/{ref.external_id}/insights",
                      params={"metric": "views,likes,comments,shares", "access_token": token}, timeout=30)
        if r.status_code >= 400:
            return {}
        out = {}
        for m in r.json().get("data", []):
            vals = m.get("values") or [{}]
            out[m["name"]] = vals[0].get("value", 0)
        return out
