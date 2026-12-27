"""Campaign ranking (plan §6.1): hard filters, then expected value per hour of work."""
from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Campaign, PlatformAccount, Post, Submission

PERMITTED_BASES = {"campaign_provided", "written_permission", "open_license"}


@dataclass
class Ctx:
    linked_verified_platforms: set[str] = field(default_factory=set)
    fan_page_brands: set[str] = field(default_factory=set)
    pipeline_uses_synthetic_media: bool = False
    view_history: list[int] = field(default_factory=list)
    approvals: int = 0
    decided: int = 0
    minutes_per_clip: float = 12.0
    prior_median_views: int = 2000        # conservative prior until there's history
    prior_approval_rate: float = 0.6
    now: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def has_fan_page(self, c: Campaign) -> bool:
        return (c.brand or "").lower() in self.fan_page_brands

    def median_views(self) -> float:
        if len(self.view_history) >= 5:
            return statistics.median(self.view_history)
        return self.prior_median_views

    def approval_rate(self) -> float:
        if self.decided >= 5:
            return self.approvals / self.decided
        return self.prior_approval_rate


def has_permitted_source(c: Campaign) -> bool:
    for src in (c.rules_json or {}).get("sources", []):
        if src.get("permission_basis") in PERMITTED_BASES and (src.get("permission_evidence") or "").strip():
            return True
    return False


def _aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def score(c: Campaign, ctx: Ctx) -> tuple[float | None, str]:
    # ---- hard filters ----
    if not (set(c.platforms or []) & ctx.linked_verified_platforms):
        return None, "no linked+verified account on any platform this campaign accepts"
    if c.requires_fan_page and not ctx.has_fan_page(c):
        return None, "campaign requires a fan page you do not have"
    if c.runway_days is not None and c.runway_days < 2:
        return None, f"budget runs out in {c.runway_days:.1f} days"
    if not has_permitted_source(c):
        return None, "no source footage with a recorded permission basis"
    if c.ai_allowed is not True and ctx.pipeline_uses_synthetic_media:
        return None, "pipeline uses synthetic media and the campaign does not allow AI"
    deadline = _aware(c.deadline_at)
    if deadline and deadline < ctx.now + timedelta(hours=12):
        return None, "deadline is less than 12 h away"
    if not c.cpm_cents:
        return None, "no reward rate known"

    # ---- expected value per hour ----
    revenue = ctx.median_views() / 1000 * (c.cpm_cents / 100) * ctx.approval_rate()
    hours = max(ctx.minutes_per_clip / 60, 0.1)
    runway = min(1.0, (c.runway_days or 7) / 7)
    crowd = 1 / (1 + (c.creators_count or 0) / 300)
    return round((revenue / hours) * runway * crowd, 2), "ok"


def build_ctx(s: Session) -> Ctx:
    accts = s.scalars(select(PlatformAccount).where(
        PlatformAccount.cr_linked_verified.is_(True), PlatformAccount.is_public.is_(True),
        PlatformAccount.state.notin_(("SUSPENDED", "RETIRED")))).all()
    views = [int((p.metrics or {}).get("views", 0)) for p in s.scalars(
        select(Post).where(Post.status == "PUBLISHED", Post.mode != "dry_run")).all()
        if (p.metrics or {}).get("views") is not None]
    subs = s.scalars(select(Submission).where(Submission.status.in_(
        ("APPROVED", "REJECTED", "PAID", "CLOSED")))).all()
    approved = sum(1 for x in subs if x.status in ("APPROVED", "PAID"))
    return Ctx(linked_verified_platforms={a.platform for a in accts},
               view_history=views, approvals=approved, decided=len(subs))
