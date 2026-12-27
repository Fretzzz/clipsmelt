"""Publisher adapters: official APIs only (plan §6.5)."""
from __future__ import annotations

from ..config import get_settings
from .base import Publisher
from .dryrun import DryRunPublisher


def get_publisher(platform: str, mode: str) -> Publisher:
    st = get_settings()
    if mode == "dry_run" or (st.dry_run and platform not in st.live_platforms):
        return DryRunPublisher(platform)
    if platform == "youtube":
        from .youtube import YouTubePublisher
        return YouTubePublisher()
    if platform == "instagram":
        from .instagram import InstagramPublisher
        return InstagramPublisher()
    if platform == "tiktok":
        from .tiktok import TikTokPublisher
        return TikTokPublisher()
    raise ValueError(f"no publisher for {platform}")


def default_mode(platform: str) -> str:
    st = get_settings()
    if st.dry_run:
        return "dry_run"
    if platform == "tiktok":
        return "direct" if st.tiktok_audited else "draft"
    return "direct"
