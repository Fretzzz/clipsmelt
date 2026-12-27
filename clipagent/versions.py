"""A different cut of the same clip for one platform, e.g. a new opening for YouTube after the first one went to Instagram.

Kept in clip.qa_report["versions"][platform] = {key, title, duration}. Platforms without one use the clip itself.
"""
from __future__ import annotations

from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import audit
from .media import ffmpeg as ff
from .models import Campaign, Clip, Post
from .storage import storage


def get(clip: Clip, platform: str) -> dict:
    v = ((clip.qa_report or {}).get("versions") or {}).get(platform)
    return v or {"key": clip.render_key, "title": clip.title, "duration": clip.duration_s}


def problem(clip: Clip, platform: str) -> str | None:
    """A version that lost its file must stop the post, never fall back to the other cut."""
    v = ((clip.qa_report or {}).get("versions") or {}).get(platform)
    return f"the {platform.capitalize()} version's video file is missing" if v and not storage().path(v["key"]).exists() else None


def put(s: Session, clip: Clip, platform: str, video: Path, title: str, actor: str = "operator") -> dict:
    camp, title = s.get(Campaign, clip.campaign_id), title.strip()
    if not title:
        raise ValueError("the version needs a title")
    old = s.scalars(select(Post).where(Post.clip_id == clip.id, Post.platform == platform, Post.mode != "dry_run",
                                       Post.status != "CANCELLED")).first()
    if old:
        raise ValueError(f"this clip already has a {platform.capitalize()} post ({old.status.lower()})")
    pr = ff.probe(video)
    if (pr.width, pr.height) != (1080, 1920):
        raise ValueError(f"the video is {pr.width}x{pr.height}; it must be 1080x1920")
    lo, hi = camp.min_len_s or 0, camp.max_len_s or 10 ** 6
    if not lo <= pr.duration <= hi:
        raise ValueError(f"the video is {pr.duration:.1f}s; the campaign takes {lo} to {hi}s")
    v = {"key": storage().key_for(video), "title": title, "duration": pr.duration}
    qa = dict(clip.qa_report or {})
    clip.qa_report = {**qa, "versions": {**(qa.get("versions") or {}), platform: v}}      # new dict: marks the column dirty
    audit.log(s, actor, "clip", clip.id, "clip.version", platform=platform, key=v["key"], title=title)
    return v
