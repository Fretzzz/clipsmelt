"""Fake sink: writes to the DB only (plan §2 principle 5)."""
from __future__ import annotations

import hashlib

from sqlalchemy.orm import Session

from ..models import PlatformAccount
from .base import Preflight, PostRef, PublishRequest


class DryRunPublisher:
    supports_disclosure = True
    supports_ai_label = True

    def __init__(self, platform: str):
        self.platform = platform

    def preflight(self, s: Session, req: PublishRequest) -> Preflight:
        reasons = []
        if not req.video.exists():
            reasons.append("rendered file missing")
        return Preflight(ok=not reasons, reasons=reasons, info={"sink": "dry_run"})

    def publish(self, s: Session, req: PublishRequest) -> PostRef:
        ext = hashlib.sha1(f"{req.clip.id}:{req.account.id}".encode()).hexdigest()[:12]
        return PostRef(self.platform, ext, f"dryrun://{self.platform}/{req.account.handle}/{ext}", "live")

    def poll(self, s: Session, account: PlatformAccount, ref: PostRef) -> PostRef:
        ref.status = "live"
        return ref

    def metrics(self, s: Session, account: PlatformAccount, ref: PostRef) -> dict:
        return {}
