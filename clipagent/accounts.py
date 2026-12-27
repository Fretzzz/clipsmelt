"""Accounts: onboarding/ramp-up, health score, capacity allocation (plan §7).

This replaces "warm-up and rotation". It never automates engagement (likes, follows,
comments, watching), never creates accounts, and never routes around a restriction.
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import audit
from .models import (
    AccountHealthSnapshot, Campaign, Clip, Incident, OnboardingTask, Operator, PlatformAccount,
    Post, Submission, utcnow,
)
from .policy import PLATFORM_DAILY_CEILING, latest_health, posts_in_last_24h
from .transitions import transition

# ------------------------------------------------------------------ ramp-up (§7.2)

PHASES = [  # (name, task phase, first day, last day, posts/day)
    ("A. Setup", "SETUP", 0, 2, 0),
    ("B. Organic presence", "PRESENCE", 3, 7, 0),
    ("C. Low volume", "LOW_VOLUME", 8, 14, 1),
    ("D. Ramp", "RAMP", 15, 28, 2),
    ("E. Steady state", "STEADY", 29, 10_000, None),   # None = daily_cap
]

SETUP_TASKS = [
    "Real name or consistent brand identity, profile photo and bio",
    "Email and phone verified, 2FA on",
    "Link this account inside Content Rewards and complete verification (linking in Whop settings alone does not count)",
    "Set the account's niche (agent account add ... --niche <niche>)",
]
PLATFORM_SETUP = {
    "instagram": ["Switch to a Professional (Creator or Business) account; complete Page Publishing Authorization if asked"],
    "youtube": ["Verify the channel (phone) so uploads over 15 minutes and custom thumbnails work"],
    "tiktok": ["Keep the account public; CR only counts public accounts"],
}
PRESENCE_TASKS = [  # manual only: the agent only reminds
    "15-20 min of genuine use in your niche today (you, not a bot)",
    "Follow accounts you actually care about (about 10, by hand)",
    "Write a real comment or two yourself",
]


def ramp_phase(acct: PlatformAccount, today: date | None = None) -> tuple[int, str]:
    """Index into PHASES and its name. Accounts with posting history start at phase C."""
    today = today or date.today()
    start = acct.onboarding_started_on or today
    day = (today - start).days
    if acct.has_posting_history:
        day += 8
    for i, (name, _, lo, hi, _) in enumerate(PHASES):
        if lo <= day <= hi:
            return i, name
    return len(PHASES) - 1, PHASES[-1][0]


def effective_cap(acct: PlatformAccount, today: date | None = None, health: int | None = None) -> int:
    idx, _ = ramp_phase(acct, today)
    ramp = PHASES[idx][4]
    cap = acct.daily_cap if ramp is None or acct.cap_chosen else min(ramp, acct.daily_cap)
    if acct.state == "THROTTLED":
        cap = max(0, cap - 1)
    return cap


def choose_cap(s: Session, acct: PlatformAccount, per_day: int, actor: str = "operator") -> None:
    """Your own daily limit, used right away instead of the warm-up's. A throttled account still gets one less."""
    top = PLATFORM_DAILY_CEILING.get(acct.platform, 10)
    if not 0 <= per_day <= top:
        raise ValueError(f"pick 0 to {top} posts a day for {acct.platform}")
    old = effective_cap(acct)
    acct.daily_cap, acct.cap_chosen = per_day, True
    audit.log(s, actor, "account", acct.id, "account.cap_chosen", old=old, new=per_day)


def add_account(s: Session, platform: str, handle: str, niche: list[str] | None = None,
                has_posting_history: bool = False, daily_cap: int = 3) -> PlatformAccount:
    op = s.scalars(select(Operator)).first()
    if op is None:
        op = Operator(display_name="operator")
        s.add(op)
        s.flush()
    acct = PlatformAccount(operator_id=op.id, platform=platform.lower(), handle=handle,
                           niche=niche or [], has_posting_history=has_posting_history,
                           daily_cap=daily_cap, onboarding_started_on=date.today())
    s.add(acct)
    s.flush()
    audit.log(s, "operator", "account", acct.id, "account.added", platform=platform, handle=handle)
    transition(s, acct, "ONBOARDING", "operator")
    create_onboarding_tasks(s, acct)
    return acct


def create_onboarding_tasks(s: Session, acct: PlatformAccount) -> None:
    start = acct.onboarding_started_on or date.today()
    for title in SETUP_TASKS + PLATFORM_SETUP.get(acct.platform, []):
        s.add(OnboardingTask(account_id=acct.id, phase="SETUP", title=title, due_on=start + timedelta(days=2)))
    if not acct.has_posting_history:
        for d in range(3, 8):
            for title in PRESENCE_TASKS:
                s.add(OnboardingTask(account_id=acct.id, phase="PRESENCE",
                                     title=f"Day {d}: {title}", due_on=start + timedelta(days=d)))


def setup_complete(s: Session, acct: PlatformAccount) -> bool:
    open_setup = s.scalar(select(func.count(OnboardingTask.id)).where(
        OnboardingTask.account_id == acct.id, OnboardingTask.phase == "SETUP",
        OnboardingTask.done_at.is_(None))) or 0
    return open_setup == 0 and acct.cr_linked_verified


def advance_onboarding(s: Session, acct: PlatformAccount, today: date | None = None) -> str:
    """ONBOARDING -> ACTIVE once setup is done, CR link verified, and the ramp reaches phase C."""
    if acct.state != "ONBOARDING":
        return acct.state
    idx, name = ramp_phase(acct, today)
    if not setup_complete(s, acct):
        return "ONBOARDING (setup tasks or CR verification open)"
    if idx < 2:
        return f"ONBOARDING ({name})"
    h = latest_health(s, acct.id)
    if h is not None and h < 80:
        return f"ONBOARDING (health {h} < 80)"
    transition(s, acct, "ACTIVE", "system", phase=name)
    return "ACTIVE"


# ------------------------------------------------------------------ health (§7.3)

@dataclass
class Health:
    score: int
    components: dict
    flags: list[str]


def compute_health(s: Session, acct: PlatformAccount, now: datetime | None = None) -> Health:
    now = now or datetime.now(timezone.utc)
    flags: list[str] = []
    comp: dict = {}

    posts = s.scalars(select(Post).where(Post.account_id == acct.id, Post.mode != "dry_run")
                      .order_by(Post.published_at.desc().nulls_last())).all()
    published = [p for p in posts if p.status == "PUBLISHED" and p.published_at]

    # Reach trend: median views of last 7 posts / 14-day baseline (25)
    def _aware(d):
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    with_views = [p for p in published if p.metrics.get("views") is not None]
    recent = [int(p.metrics["views"]) for p in with_views[:7]]
    window = [p for p in with_views if _aware(p.published_at) >= now - timedelta(days=14)]
    older = window[7:]                       # baseline excludes the posts being judged
    base = [int(p.metrics["views"]) for p in (older if len(older) >= 3 else window)]
    if len(recent) >= 3 and len(base) >= 3 and statistics.median(base) > 0:
        ratio = statistics.median(recent) / statistics.median(base)
        comp["reach"] = round(25 * min(1.0, ratio), 1)
        if ratio < 0.5:
            flags.append("reach_drop")
    else:
        comp["reach"] = 25.0

    # Publish reliability: failures in last 20 attempts (15)
    last20 = posts[:20]
    failed = sum(1 for p in last20 if p.status in ("FAILED", "PUBLISH_FAILED"))
    comp["publish_reliability"] = round(15 * (1 - failed / max(1, len(last20))), 1) if last20 else 15.0

    # Verification / login: challenges, re-auth, revoked tokens in 14 days (15)
    incidents = s.scalars(select(Incident).where(
        Incident.entity_type == "account", Incident.entity_id == acct.id,
        Incident.opened_at >= now - timedelta(days=14))).all()
    auth_events = sum(1 for i in incidents if i.error_class in ("auth", "challenge"))
    cred = acct.credential
    if cred and cred.revoked_at:
        auth_events += 1
        flags.append("token_revoked")
    comp["verification_login"] = max(0.0, 15 - 5 * auth_events)

    # Campaign outcomes: CR rejection rate on last 20 submissions (25)
    subs = s.scalars(select(Submission).join(Post, Post.id == Submission.post_id)
                     .where(Post.account_id == acct.id,
                            Submission.status.in_(("APPROVED", "REJECTED", "PAID", "CLOSED")))
                     .order_by(Submission.decided_at.desc().nulls_last()).limit(20)).all()
    if subs:
        rejected = sum(1 for x in subs if x.status in ("REJECTED", "CLOSED"))
        comp["campaign_outcomes"] = round(25 * (1 - rejected / len(subs)), 1)
    else:
        comp["campaign_outcomes"] = 25.0

    # Copyright / audio flags (20)
    claims = sum(1 for p in published[:20] if p.metrics.get("copyright_claim") or p.metrics.get("audio_muted"))
    comp["copyright_audio"] = max(0.0, 20 - 10 * claims)
    if claims:
        flags.append("copyright_or_muted_audio")

    score = int(round(sum(comp.values())))
    strikes = [i for i in incidents if i.error_class == "platform_safety" and i.resolved_at is None]
    if strikes:
        flags.append("active_strike_or_restriction")
        score = min(score, 40)
    return Health(max(0, min(100, score)), comp, flags)


def record_health(s: Session, acct: PlatformAccount, now: datetime | None = None) -> Health:
    h = compute_health(s, acct, now)
    s.add(AccountHealthSnapshot(account_id=acct.id, score=h.score, components=h.components, flags=h.flags))
    prev = acct.state
    if acct.state in ("ACTIVE", "THROTTLED"):
        strike = "active_strike_or_restriction" in h.flags
        if h.score < 50 or strike:
            transition(s, acct, "PAUSED", "worker:health", score=h.score, flags=h.flags)
            audit.request_approval(s, "account", acct.id, "HEALTH",
                                   f"@{acct.handle} ({acct.platform}) paused: health {h.score}, flags {h.flags}")
        elif h.score < 70 and acct.state == "ACTIVE":
            transition(s, acct, "THROTTLED", "worker:health", score=h.score)
        elif h.score > 80 and acct.state == "THROTTLED":
            transition(s, acct, "ACTIVE", "worker:health", score=h.score)
    if acct.state != prev:
        audit.log(s, "worker:health", "account", acct.id, "health.action", score=h.score,
                  frm=prev, to=acct.state)
    return h


def report_platform_safety(s: Session, acct: PlatformAccount, message: str) -> None:
    """Strike, restriction, CAPTCHA, 2FA or identity check (H4/H5): pause at once, human only."""
    audit.open_incident(s, "account", acct.id, "platform_safety", message, severity="critical")
    if acct.state in ("ACTIVE", "THROTTLED", "ONBOARDING"):
        transition(s, acct, "PAUSED", "system", reason=message[:200])
    audit.request_approval(s, "account", acct.id, "SAFETY",
                           f"@{acct.handle} ({acct.platform}): {message}. Resolve it on the platform yourself.")


# ------------------------------------------------------------------ capacity allocation (§7.4)

def niche_fit(acct: PlatformAccount, camp: Campaign) -> float:
    if not camp.niche or not acct.niche:
        return 0.5
    return 1.0 if camp.niche.lower() in [n.lower() for n in acct.niche] else 0.0


def already_on_platform(s: Session, clip: Clip, platform: str) -> bool:
    """A given edited clip goes to at most one account per platform; same for its source moment."""
    q = (select(func.count(Post.id)).join(Clip, Clip.id == Post.clip_id)
         .where(Post.platform == platform, Post.status != "CANCELLED",
                (Clip.id == clip.id) | (Clip.candidate_id == clip.candidate_id)))
    return (s.scalar(q) or 0) > 0


def pick_account(s: Session, clip: Clip, camp: Campaign, now: datetime | None = None) -> PlatformAccount | None:
    accounts = s.scalars(select(PlatformAccount)).all()
    eligible = []
    for a in accounts:
        h = latest_health(s, a.id)
        if (a.platform in (camp.platforms or []) and a.state == "ACTIVE" and a.cr_linked_verified
                and a.is_public and h is not None and h >= 80
                and scheduled_or_posted_today(s, a, now) < effective_cap(a)
                and niche_fit(a, camp) > 0
                and not already_on_platform(s, clip, a.platform)):
            eligible.append((a, h))
    if not eligible:
        return None
    return max(eligible, key=lambda ah: (niche_fit(ah[0], camp), ah[1],
                                         -scheduled_or_posted_today(s, ah[0], now)))[0]


def scheduled_or_posted_today(s: Session, acct: PlatformAccount, now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    sched = s.scalar(select(func.count(Post.id)).where(
        Post.account_id == acct.id, Post.status.in_(("SCHEDULED", "PUBLISHING")),
        Post.scheduled_for >= day0, Post.scheduled_for < day0 + timedelta(days=1))) or 0
    return sched + posts_in_last_24h(s, acct.id, now)
