"""Posting slots (plan §6.5). Deterministic and logged.

Slots come from audience prime hours and caps: at least MIN_GAP between posts on one
account, at most the account's effective cap per day. There is deliberately NO random
jitter: timing posts to look human is what CR's terms prohibit.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from .accounts import effective_cap
from .config import get_settings
from .models import PlatformAccount, Post


def _aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def next_slot(s: Session, acct: PlatformAccount, now: datetime | None = None,
              horizon_days: int = 7) -> datetime | None:
    st = get_settings()
    now = now or datetime.now(timezone.utc)
    gap = timedelta(minutes=st.min_gap_minutes)
    taken = [_aware(p.scheduled_for or p.published_at) for p in s.scalars(select(Post).where(
        Post.account_id == acct.id, Post.status.in_(("SCHEDULED", "PUBLISHING", "PUBLISHED")),
        Post.mode != "dry_run")).all() if (p.scheduled_for or p.published_at)]
    cap = effective_cap(acct)
    if cap <= 0:
        return None
    local_tz = datetime.now().astimezone().tzinfo
    for d in range(horizon_days):
        day = (now.astimezone(local_tz) + timedelta(days=d)).date()
        day_taken = [t for t in taken if t.astimezone(local_tz).date() == day]
        if len(day_taken) >= cap:
            continue
        for hour in st.prime_hours:
            slot = datetime(day.year, day.month, day.day, hour, 0, tzinfo=local_tz).astimezone(timezone.utc)
            if slot < now + timedelta(minutes=5):
                continue
            if all(abs(slot - t) >= gap for t in taken):
                return slot
    return None
