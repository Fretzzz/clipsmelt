"""S7 approve and S8 schedule/publish (plan §3.1, §6.5, §8)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import accounts, audit, scheduler, versions
from .config import get_settings
from .models import Approval, Campaign, Clip, PlatformAccount, Post, utcnow
from .policy import check_publish
from .publishers import default_mode, get_publisher
from .publishers.base import PublishRequest
from .retry import (MAX_ATTEMPTS, AgentError, AuthError, Breaker, PlatformSafety, RateLimited,
                    backoff_seconds)
from .storage import storage
from .transitions import transition, try_transition

STALE_PUBLISHING = timedelta(minutes=30)
LIVE_CLIP = ("PUBLISHED", "SUBMITTED", "UNDER_REVIEW", "APPROVED", "EARNING")     # live on one platform; another may follow


def _aware(d: datetime | None) -> datetime | None:
    return d if d is None or d.tzinfo else d.replace(tzinfo=timezone.utc)


# ------------------------------------------------------------------ kill switch (§8.3)

def halt_all(s: Session, actor: str = "operator", reason: str = "") -> int:
    """Set halt, cancel queued posts, park their clips. Returns how many posts were cancelled."""
    from .policy import set_halt
    set_halt(s, True, actor, reason)
    n = 0
    for p in s.scalars(select(Post).where(Post.status == "SCHEDULED")).all():
        p.status = "CANCELLED"
        clip = s.get(Clip, p.clip_id)
        if clip.state == "SCHEDULED":
            transition(s, clip, "NEEDS_HUMAN", actor, reason="halted; scheduled post cancelled")
        n += 1
    return n


# ------------------------------------------------------------------ approval (H3)

def approve_clip(s: Session, clip: Clip, actor: str = "operator", note: str = "",
                 caption: str | None = None, title: str | None = None) -> str:
    if clip.state != "AWAITING_APPROVAL":
        raise ValueError(f"clip is {clip.state}, not AWAITING_APPROVAL")
    if caption is not None:
        clip.caption_text = caption
    if title is not None:
        clip.title = title
    a = audit.open_approval(s, "clip", clip.id, "CLIP") or audit.request_approval(s, "clip", clip.id, "CLIP")
    audit.decide_approval(s, a, "approved", actor, note)
    audit.log(s, actor, "clip", clip.id, "clip.previewed_and_consented")
    from . import finish
    camp = s.get(Campaign, clip.campaign_id)
    if finish.look_for(camp.rules_json or {}) != "none" and not finish.is_finished(clip):
        transition(s, clip, "FINISHING", actor, reason="applying the final edit")
        return "FINISHING"
    if not get_settings().level_at_least("L2"):
        transition(s, clip, "READY_MANUAL", actor, reason="L1: operator posts by hand")
        return "READY_MANUAL"
    return schedule_clip(s, clip, actor)


def reject_clip(s: Session, clip: Clip, actor: str = "operator", note: str = "") -> None:
    a = audit.open_approval(s, "clip", clip.id, "CLIP")
    if a:
        audit.decide_approval(s, a, "rejected", actor, note)
    transition(s, clip, "DISCARDED", actor, reason=note or "rejected by operator")


def expire_approvals(s: Session, now: datetime | None = None, notify=None) -> None:
    st = get_settings()
    now = now or datetime.now(timezone.utc)
    for a in s.scalars(select(Approval).where(Approval.decided_at.is_(None))).all():
        age = now - _aware(a.requested_at)
        if a.kind == "CLIP" and age > timedelta(hours=st.approval_expire_h):
            audit.decide_approval(s, a, "expired", "system", "no answer in 48 h")
            clip = s.get(Clip, a.entity_id)
            if clip and clip.state == "AWAITING_APPROVAL":
                transition(s, clip, "DISCARDED", "system", reason="approval expired")
        elif a.reminded_at is None and age > timedelta(
                hours=6 if a.kind == "SUBMISSION" else st.approval_reminder_h):
            a.reminded_at = now
            audit.log(s, "system", a.entity_type, a.entity_id, "approval.reminder", kind=a.kind)
            if notify:
                notify("warn", f"Waiting on you: {a.kind} - {a.summary}")


# ------------------------------------------------------------------ scheduling

def schedule_clip(s: Session, clip: Clip, actor: str = "system", now: datetime | None = None) -> str:
    camp = s.get(Campaign, clip.campaign_id)
    acct = accounts.pick_account(s, clip, camp, now)
    if acct is None:
        audit.log(s, actor, "clip", clip.id, "schedule.waiting", reason="no eligible account")
        return "WAITING (no eligible account)"
    mode = default_mode(acct.platform)
    slot = (now or datetime.now(timezone.utc)) if mode == "dry_run" else scheduler.next_slot(s, acct, now)
    if slot is None:
        audit.log(s, actor, "clip", clip.id, "schedule.waiting", reason="no slot in horizon")
        return "WAITING (no slot)"
    post = Post(clip_id=clip.id, account_id=acct.id, platform=acct.platform, mode=mode,
                scheduled_for=slot, idempotency_key=f"{clip.id}:{acct.platform}:publish",
                consent_recorded_at=utcnow())
    s.add(post)
    clip.account_id = acct.id
    transition(s, clip, "SCHEDULED", actor, account=acct.handle, platform=acct.platform,
               slot=slot.isoformat(), mode=mode)
    return f"SCHEDULED {acct.platform}/@{acct.handle} at {slot.isoformat()}"


def schedule_waiting(s: Session, now: datetime | None = None) -> None:
    """Approved clips that found no account or slot yet."""
    if not get_settings().level_at_least("L2"):
        return
    for clip in s.scalars(select(Clip).where(Clip.state == "AWAITING_APPROVAL")).all():
        a = s.scalars(select(Approval).where(Approval.entity_id == clip.id, Approval.kind == "CLIP",
                                             Approval.decision == "approved")).first()
        if a:
            schedule_clip(s, clip, "system", now)


# ------------------------------------------------------------------ publishing

def publish_due(s: Session, now: datetime | None = None, log=print) -> None:
    now = now or datetime.now(timezone.utc)
    # A post stuck in PUBLISHING may or may not have gone out: never retry blindly.
    for post in s.scalars(select(Post).where(Post.status == "PUBLISHING")).all():
        clip = s.get(Clip, post.clip_id)
        if clip.state == "PUBLISHING" and _aware(clip.updated_at) < now - STALE_PUBLISHING:
            post.status = "UNKNOWN"
            transition(s, clip, "PUBLISH_FAILED", "worker:publish", reason="stale PUBLISHING")
            transition(s, clip, "NEEDS_HUMAN", "worker:publish",
                       reason="publish outcome unknown; check the platform before retrying")
            audit.open_incident(s, "post", post.id, "data_integrity",
                                "publish outcome unknown after a crash", severity="error")

    due = s.scalars(select(Post).where(Post.status == "SCHEDULED", Post.scheduled_for <= now)
                    .order_by(Post.scheduled_for)).all()
    for post in due:
        publish_one(s, post, now, log)


def publish_one(s: Session, post: Post, now: datetime | None = None, log=print) -> None:
    clip = s.get(Clip, post.clip_id)
    acct = s.get(PlatformAccount, post.account_id)
    camp = s.get(Campaign, clip.campaign_id)
    pub = get_publisher(post.platform, post.mode)
    breaker = Breaker(post.platform)
    if breaker.is_open(s, now):
        return
    decision = check_publish(s, clip, acct, post.mode, publisher_supports_disclosure=pub.supports_disclosure,
                             publisher_supports_ai_label=pub.supports_ai_label, now=now,
                             consent_recorded=post.consent_recorded_at is not None, caption=post.caption)
    if not decision.ok:
        post.status, post.last_error = "BLOCKED", decision.reason
        try_transition(s, clip, "NEEDS_HUMAN", "policy", reason=decision.reason)
        audit.log(s, "policy", "post", post.id, "publish.denied", reasons=list(decision.reasons))
        log(f"  publish denied: {decision.reason}")
        return
    version = versions.get(clip, post.platform)
    req = PublishRequest(clip=clip, account=acct, video=storage().path(version["key"]),
                         title=version["title"] or camp.title, caption=post.caption or clip.caption_text or "",
                         mode=post.mode, disclosure=camp.disclosure_required,
                         synthetic_media=clip.uses_synthetic_media)
    try:
        pf = pub.preflight(s, req)
        if not pf.ok:
            raise RateLimited("; ".join(pf.reasons)) if any("limit" in r or "quota" in r for r in pf.reasons) \
                else AgentError("; ".join(pf.reasons))
        # Mark PUBLISHING and commit before the side effect, so a crash can't double-post.
        post.status = "PUBLISHING"
        post.attempts += 1
        try_transition(s, clip, "PUBLISHING", "worker:publish")
        s.commit()
        ref = pub.publish(s, req)
    except RateLimited as e:
        post.status = "SCHEDULED"
        post.last_error = str(e)
        delay = e.retry_after_s or 3600
        post.scheduled_for = (now or datetime.now(timezone.utc)) + timedelta(seconds=delay)
        if clip.state == "PUBLISHING":
            transition(s, clip, "PUBLISH_FAILED", "worker:publish", error=str(e)[:300])
            transition(s, clip, "SCHEDULED", "worker:publish", reason="rate limited; rescheduled")
        audit.log(s, "worker:publish", "post", post.id, "publish.rate_limited", error=str(e)[:300])
        log(f"  rate limited, rescheduled: {e}")
        return
    except (AuthError, PlatformSafety, AgentError, Exception) as e:  # noqa: BLE001
        _publish_failed(s, post, clip, acct, e, breaker, now)
        log(f"  publish failed: {e}")
        return

    breaker.record(s, True, now)
    post.external_post_id = ref.external_id
    post.url = ref.url
    if ref.status == "draft_sent":
        post.status = "DRAFT_SENT"
        audit.request_approval(s, "post", post.id, "SUBMISSION",
                               f"TikTok draft sent to @{acct.handle}'s inbox: open TikTok, set labels, tap Post, "
                               f"then paste the URL with `agent post mark-live`")
        audit.log(s, "worker:publish", "post", post.id, "publish.draft_sent", publish_id=ref.external_id)
        log(f"  draft sent to TikTok inbox of @{acct.handle}")
        return
    mark_published(s, post, ref.url, actor="worker:publish")
    log(f"  published {post.platform} {post.url}")


def other_live(s: Session, post: Post) -> bool:
    """The same clip is already up on another platform."""
    return s.scalars(select(Post.id).where(Post.clip_id == post.clip_id, Post.id != post.id,
                                           Post.status == "PUBLISHED", Post.mode != "dry_run")).first() is not None


def _publish_failed(s: Session, post: Post, clip: Clip, acct: PlatformAccount, e: Exception,
                    breaker: Breaker, now: datetime | None) -> None:
    post.last_error = (str(e) or f"unexpected problem ({type(e).__name__})")[:2000]
    breaker.record(s, False, now)
    if clip.state == "PUBLISHING":
        transition(s, clip, "PUBLISH_FAILED", "worker:publish", error=str(e)[:300])
    cls = getattr(e, "error_class", "transient")
    if isinstance(e, PlatformSafety):
        post.status = "FAILED"
        accounts.report_platform_safety(s, acct, str(e)[:500])
        try_transition(s, clip, "NEEDS_HUMAN", "worker:publish", reason="platform safety event")
    elif isinstance(e, AuthError):
        post.status = "FAILED"
        audit.request_approval(s, "account", acct.id, "REAUTH", f"Re-authorize @{acct.handle} ({acct.platform})")
        audit.open_incident(s, "account", acct.id, "auth", str(e)[:500])
        try_transition(s, clip, "NEEDS_HUMAN", "worker:publish", reason="re-authorization needed")
    elif cls == "transient" and post.attempts < MAX_ATTEMPTS and (
            clip.state in ("PUBLISH_FAILED", "READY_MANUAL") or other_live(s, post)):   # READY: failed before sending
        post.status = "SCHEDULED"
        post.scheduled_for = (now or datetime.now(timezone.utc)) + timedelta(seconds=backoff_seconds(post.attempts))
        try_transition(s, clip, "SCHEDULED", "worker:publish", reason=f"retry {post.attempts}")
    else:
        post.status = "FAILED"
        if clip.state in ("PUBLISH_FAILED", "SCHEDULED"):
            transition(s, clip, "NEEDS_HUMAN", "worker:publish", reason=str(e)[:200])
        audit.open_incident(s, "post", post.id, cls, str(e)[:1000], severity="error",
                            job={"step": "publish", "post_id": str(post.id)})


def mark_published(s: Session, post: Post, url: str | None, actor: str = "operator") -> None:
    clip = s.get(Clip, post.clip_id)
    post.status = "PUBLISHED"
    post.url = url or post.url
    post.published_at = post.published_at or utcnow()
    if clip.state == "PUBLISHING":
        transition(s, clip, "PUBLISHED", actor, url=post.url)
    elif clip.state == "READY_MANUAL":
        transition(s, clip, "PUBLISHED", actor, url=post.url)
    audit.log(s, actor, "post", post.id, "post.published", url=post.url, mode=post.mode)
    from .submission import build_pack
    if post.mode != "dry_run":
        build_pack(s, post)


def record_manual_post(s: Session, clip: Clip, account: PlatformAccount, url: str) -> Post:
    """L1: the operator posted the clip by hand and pastes the link."""
    if clip.state not in ("READY_MANUAL",):
        raise ValueError(f"clip is {clip.state}; approve it first")
    if account.platform not in (s.get(Campaign, clip.campaign_id).platforms or []):
        raise ValueError(f"campaign does not accept {account.platform}")
    if accounts.already_on_platform(s, clip, account.platform):
        raise ValueError(f"this clip is already posted on {account.platform}")
    post = Post(clip_id=clip.id, account_id=account.id, platform=account.platform, mode="manual",
                idempotency_key=f"{clip.id}:{account.platform}:publish", status="PUBLISHING",
                consent_recorded_at=utcnow())
    s.add(post)
    clip.account_id = account.id
    s.flush()
    mark_published(s, post, url, "operator")
    return post
