"""TikTok Content Posting API.

Default is DRAFT upload (`video.upload` scope): the video lands in the creator's TikTok
inbox and the operator taps Post in the app, setting the commercial-content and AI labels
there. DIRECT post (`video.publish`) is only used when TIKTOK_AUDITED=true; unaudited
clients can only post SELF_ONLY to private accounts, which CR does not count.
Both paths require that the operator saw a preview and consented (policy check #8).
"""
from __future__ import annotations

import httpx
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import PlatformAccount
from ..retry import PermanentInput, PolicyError
from .base import Preflight, PostRef, PublishRequest, load_tokens, raise_for

API = "https://open.tiktokapis.com/v2"
MAX_SINGLE_CHUNK = 64 * 1024 * 1024


class TikTokPublisher:
    platform = "tiktok"
    supports_disclosure = True     # draft: operator sets it in-app; direct: brand_content_toggle
    supports_ai_label = True       # draft: operator sets it in-app; direct: is_aigc

    def _h(self, token: str) -> dict:
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"}

    def preflight(self, s: Session, req: PublishRequest) -> Preflight:
        reasons, info = [], {}
        token, _, _ = load_tokens(s, req.account)
        if req.mode == "direct":
            if not get_settings().tiktok_audited:
                reasons.append("direct post needs an audited TikTok client; use draft")
            r = httpx.post(f"{API}/post/publish/creator_info/query/", headers=self._h(token), timeout=30)
            raise_for(r, "tiktok")
            d = r.json().get("data", {})
            info["privacy_level_options"] = d.get("privacy_level_options")
            info["max_video_post_duration_sec"] = d.get("max_video_post_duration_sec")
            if "PUBLIC_TO_EVERYONE" not in (d.get("privacy_level_options") or []):
                reasons.append("account cannot post publicly (private account or unaudited client)")
            if req.clip.duration_s and d.get("max_video_post_duration_sec") and \
                    req.clip.duration_s > d["max_video_post_duration_sec"]:
                reasons.append("clip longer than this creator's max duration")
        if req.video.stat().st_size > MAX_SINGLE_CHUNK:
            reasons.append("file over 64 MB; chunked upload not implemented")
        return Preflight(not reasons, reasons, info)

    def publish(self, s: Session, req: PublishRequest) -> PostRef:
        token, _, _ = load_tokens(s, req.account)
        size = req.video.stat().st_size
        source = {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": size, "total_chunk_count": 1}
        if req.mode == "draft":
            url = f"{API}/post/publish/inbox/video/init/"
            body = {"source_info": source}
        elif req.mode == "direct":
            if not get_settings().tiktok_audited:
                raise PolicyError("direct post on an unaudited client")
            url = f"{API}/post/publish/video/init/"
            body = {"post_info": {"title": req.caption[:2200], "privacy_level": "PUBLIC_TO_EVERYONE",
                                  "disable_comment": False, "disable_duet": False, "disable_stitch": False,
                                  "brand_content_toggle": bool(req.disclosure),
                                  "brand_organic_toggle": False, "is_aigc": bool(req.synthetic_media)},
                    "source_info": source}
        else:
            raise PermanentInput(f"unsupported TikTok mode {req.mode}")
        r = httpx.post(url, headers=self._h(token), json=body, timeout=60)
        raise_for(r, "tiktok")
        d = r.json().get("data", {})
        with req.video.open("rb") as f:
            up = httpx.put(d["upload_url"], content=f.read(), timeout=None, headers={
                "Content-Type": "video/mp4", "Content-Length": str(size),
                "Content-Range": f"bytes 0-{size - 1}/{size}"})
        raise_for(up, "tiktok")
        return PostRef("tiktok", d["publish_id"], None,
                       "draft_sent" if req.mode == "draft" else "processing")

    def poll(self, s: Session, account: PlatformAccount, ref: PostRef) -> PostRef:
        token, _, _ = load_tokens(s, account)
        r = httpx.post(f"{API}/post/publish/status/fetch/", headers=self._h(token),
                       json={"publish_id": ref.external_id}, timeout=30)
        raise_for(r, "tiktok")
        d = r.json().get("data", {})
        status = d.get("status")
        ref.raw["status"] = status
        if status == "PUBLISH_COMPLETE":
            ref.status = "live"
            ids = d.get("publicaly_available_post_id") or d.get("publicly_available_post_id") or []
            if ids:
                ref.url = f"https://www.tiktok.com/@{account.handle}/video/{ids[0]}"
        elif status == "SEND_TO_USER_INBOX":
            ref.status = "draft_sent"
        elif status == "FAILED":
            ref.status = "failed"
            ref.raw["reason"] = d.get("fail_reason")
        return ref

    def metrics(self, s: Session, account: PlatformAccount, ref: PostRef) -> dict:
        return {}   # needs the video.list scope (Display API); record views manually until then
