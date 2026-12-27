"""YouTube Shorts via the YouTube Data API v3 (resumable videos.insert).

Quota: 100 uploads a day per Google project (checked in Google's docs, Dec 2026); preflight counts
today's inserts from our own posts table. Since 2 Nov 2026 uploads from unaudited projects are no
longer forced private, but a channel's own default can still be: publish() reports that.
"""
from __future__ import annotations

from datetime import datetime, timezone

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import PlatformAccount, Post
from ..retry import AuthError, PermanentInput, Transient
from .base import Preflight, PostRef, PublishRequest, load_tokens, raise_for, store_tokens, token_expired

API = "https://www.googleapis.com/youtube/v3"
UPLOAD = "https://www.googleapis.com/upload/youtube/v3/videos"
TOKEN_URL = "https://oauth2.googleapis.com/token"
DAILY_INSERT_BUDGET = 100
SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube.readonly"]


class YouTubePublisher:
    platform = "youtube"
    # Both labels are settable on insert: status.containsSyntheticMedia and
    # paidProductPlacementDetails.hasPaidProductPlacement (Google's docs, Dec 2026).
    supports_disclosure = True
    supports_ai_label = True

    def _token(self, s: Session, acct: PlatformAccount) -> str:
        access, refresh, cred = load_tokens(s, acct)
        if not token_expired(cred):
            return access
        from ..youtube_connect import client
        cid, secret = client(s)
        if not (refresh and cid and secret):
            raise AuthError("YouTube token expired and cannot be refreshed; re-authorize")
        r = httpx.post(TOKEN_URL, data={"grant_type": "refresh_token", "refresh_token": refresh,
                                        "client_id": cid, "client_secret": secret}, timeout=30)
        if r.status_code >= 500:
            raise Transient(f"YouTube sign-in server error {r.status_code}")
        if r.status_code >= 400:
            raise AuthError(f"YouTube refresh failed: {r.text[:200]}")
        d = r.json()
        store_tokens(s, acct, d["access_token"], None, cred.scopes, d.get("expires_in"))
        return d["access_token"]

    def preflight(self, s: Session, req: PublishRequest) -> Preflight:
        reasons = []
        day0 = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        used = s.scalar(select(func.count(Post.id)).where(
            Post.platform == "youtube", Post.mode == "direct", Post.published_at >= day0)) or 0
        if used >= DAILY_INSERT_BUDGET * 0.95:
            reasons.append(f"YouTube insert quota nearly used ({used}/{DAILY_INSERT_BUDGET})")
        if req.disclosure and not self.supports_disclosure:
            reasons.append("paid-promotion disclosure cannot be set via the API")
        try:
            self._token(s, req.account)
        except AuthError as e:
            reasons.append(str(e))
        if req.video.stat().st_size > 256 * 1024**3:
            reasons.append("file too large")
        return Preflight(not reasons, reasons, {"quota_used_today": used})

    @staticmethod
    def description(caption: str) -> str:
        """The caption as YouTube gets it: no < or > (refused by the API), tagged as a Short."""
        t = caption.replace("<", "‹").replace(">", "›")
        return (t if "#shorts" in t.lower() else f"{t}\n\n#Shorts")[:4900]

    def publish(self, s: Session, req: PublishRequest) -> PostRef:
        token = self._token(s, req.account)
        title = (req.title or "").replace("<", "‹").replace(">", "›")
        title = title if len(title) <= 95 else title[:94].rsplit(" ", 1)[0] + "…"
        desc = self.description(req.caption)
        body = {
            "snippet": {"title": title, "description": desc, "categoryId": "24"},
            "status": {"privacyStatus": req.privacy, "selfDeclaredMadeForKids": False,
                       "containsSyntheticMedia": bool(req.synthetic_media)},
            # every post here is made for a paying campaign, so it is declared as one
            "paidProductPlacementDetails": {"hasPaidProductPlacement": True},
        }
        size = req.video.stat().st_size
        r = httpx.post(UPLOAD, params={"uploadType": "resumable", "part": "snippet,status,paidProductPlacementDetails"},
                       headers={"Authorization": f"Bearer {token}",
                                "X-Upload-Content-Type": "video/mp4",
                                "X-Upload-Content-Length": str(size)},
                       json=body, timeout=60)
        raise_for(r, "youtube")
        location = r.headers["Location"]
        with req.video.open("rb") as f:
            up = httpx.put(location, content=f.read(), timeout=None,
                           headers={"Authorization": f"Bearer {token}", "Content-Type": "video/mp4"})
        raise_for(up, "youtube")
        d = up.json()
        vid = d["id"]
        seen = d.get("status", {}).get("privacyStatus")
        if req.privacy == "public" and seen and seen != "public":
            raise PermanentInput(f"uploaded, but YouTube made it {seen}. Set it to Public in YouTube Studio, "
                                 f"then press Post again to record it (https://studio.youtube.com/video/{vid}/edit)")
        return PostRef("youtube", vid, f"https://www.youtube.com/shorts/{vid}", "processing",
                       {"privacyStatus": d.get("status", {}).get("privacyStatus")})

    def poll(self, s: Session, account: PlatformAccount, ref: PostRef) -> PostRef:
        token = self._token(s, account)
        r = httpx.get(f"{API}/videos", params={"part": "status,processingDetails", "id": ref.external_id},
                      headers={"Authorization": f"Bearer {token}"}, timeout=30)
        raise_for(r, "youtube")
        items = r.json().get("items", [])
        if not items:
            ref.status = "failed"
            return ref
        stt = items[0].get("status", {})
        if stt.get("uploadStatus") in ("processed", "uploaded") and stt.get("privacyStatus") == "public":
            ref.status = "live"
        elif stt.get("uploadStatus") in ("failed", "rejected"):
            ref.status = "failed"
            ref.raw["reason"] = stt.get("failureReason") or stt.get("rejectionReason")
        ref.raw["privacyStatus"] = stt.get("privacyStatus")
        return ref

    def metrics(self, s: Session, account: PlatformAccount, ref: PostRef) -> dict:
        token = self._token(s, account)
        r = httpx.get(f"{API}/videos", params={"part": "statistics", "id": ref.external_id},
                      headers={"Authorization": f"Bearer {token}"}, timeout=30)
        raise_for(r, "youtube")
        items = r.json().get("items", [])
        if not items:
            return {}
        st = items[0].get("statistics", {})
        return {"views": int(st.get("viewCount", 0)), "likes": int(st.get("likeCount", 0)),
                "comments": int(st.get("commentCount", 0))}
