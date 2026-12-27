"""Titles for clips approved in one go. A clip's first title is just its first spoken words, which reads
badly as an on-screen title; use the AI's title, or the campaign's own fallback line, unless you wrote one."""
from __future__ import annotations

import zlib

from sqlalchemy.orm import Session

from .models import Campaign, Clip, ClipCandidate


def untouched(s: Session, clip: Clip) -> bool:
    cand = s.get(ClipCandidate, clip.candidate_id)
    return (clip.title or "") == (cand.title or "")


def for_bulk(s: Session, clip: Clip) -> str:
    if not untouched(s, clip):
        return clip.title
    ai = (clip.qa_report or {}).get("ai_preview") or {}
    lines = (s.get(Campaign, clip.campaign_id).rules_json or {}).get("fallback_titles") or []
    if ai.get("title"):
        return ai["title"]
    return lines[zlib.crc32(str(clip.id).encode()) % len(lines)] if lines else clip.title


def caption(s: Session, clip: Clip, title: str) -> str:
    """Rebuild the caption when the title changed; keep one you edited."""
    from .instagram_connect import default_caption
    from .pipeline import build_caption
    camp = s.get(Campaign, clip.campaign_id)
    if clip.caption_text and clip.caption_text != build_caption(clip.title or "", camp):
        return clip.caption_text
    old, clip.title = clip.title, title
    try:
        return default_caption(clip, camp)
    finally:
        clip.title = old
