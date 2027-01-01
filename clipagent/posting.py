"""The posting queue: clips you queued go out on their own when the daily limit and gap allow.

Pressing "Add to queue" on an approved clip is your consent for that clip, caption and account.
`agent poster` runs this in a small process of its own, because the main worker can be busy
rendering for hours. Everything lives in the database, so a restart loses nothing.

Post.status here:  QUEUED -> CLAIMED -> PUBLISHING -> PUBLISHED
                                   \\-> CHECKING (outcome unknown or temporary failure)
                                   \\-> BLOCKED / FAILED (needs you; never retried by itself)
CHECKING looks at the account's own posts before anything is sent again, so a dropped
connection can never put the same clip up twice.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from . import accounts, audit
from . import instagram_connect as igc
from .config import get_settings
from .db import session_scope
from .models import Campaign, Clip, OAuthCredential, PlatformAccount, Post, SystemFlag, utcnow
from .notifier import notify
from .policy import is_halted, on_hold

WAITING = ("QUEUED", "CHECKING")
IN_FLIGHT = ("CLAIMED", "PUBLISHING")
STUCK_AFTER = timedelta(minutes=20)       # an upload plus Instagram's processing takes at most about 10
CHECK_AFTER = timedelta(minutes=10)       # give Instagram time to show a post before calling it missing
MAX_TRIES = 4
HEARTBEAT = "last_run:poster"


def _aware(d: datetime | None) -> datetime | None:
    return d if d is None or d.tzinfo else d.replace(tzinfo=timezone.utc)


# ------------------------------------------------------------------ you: add / remove

def enqueue(s: Session, clip: Clip, acct: PlatformAccount, caption: str, actor: str = "operator:dashboard") -> Post:
    if acct.platform not in igc.POSTABLE:
        raise ValueError("pick an Instagram or YouTube account")
    pv = igc.preview(s, clip, acct, caption)
    if pv["hard_blockers"]:
        raise ValueError("can't queue yet: " + "; ".join(pv["hard_blockers"]))
    key = f"{clip.id}:{acct.platform}:publish"
    post = s.scalars(select(Post).where(Post.idempotency_key == key)).first()
    if post and post.status in ("PUBLISHED", "UNKNOWN", "CHECKING", *IN_FLIGHT):
        raise ValueError(f"already {post.status.lower()}")
    if post is None:
        post = Post(clip_id=clip.id, account_id=acct.id, platform=acct.platform, mode="direct", idempotency_key=key)
        s.add(post)
    if clip.state == "READY_MANUAL":
        clip.caption_text, clip.account_id, clip.last_error = caption, acct.id, None
    post.caption = caption
    post.account_id, post.mode, post.status, post.last_error = acct.id, "direct", "QUEUED", None
    post.scheduled_for = None
    if not post.attempts:              # a retry keeps the first request time: find_live() searches from there
        post.consent_recorded_at = utcnow()
    s.flush()
    audit.log(s, actor, "post", post.id, "post.queued", account=acct.handle)
    return post


def remove(s: Session, post: Post) -> None:
    n = s.execute(update(Post).where(Post.id == post.id, Post.status == "QUEUED")
                  .values(status="CANCELLED", scheduled_for=None)).rowcount
    if not n:
        raise ValueError("too late: this clip is already being posted")
    s.refresh(post)
    audit.log(s, "operator:dashboard", "post", post.id, "post.unqueued")


def _line(s: Session, account_id) -> list[Post]:
    return list(s.scalars(select(Post).where(Post.account_id == account_id, Post.status.in_(WAITING))
                          .order_by(Post.consent_recorded_at, Post.id)).all())


def next_time(times: list[datetime], cap: int, now: datetime) -> datetime | None:
    """Earliest moment another post fits, given when earlier ones went out."""
    if cap <= 0:
        return None
    t, times = now, sorted(times)
    if times:
        t = max(t, times[-1] + timedelta(minutes=get_settings().min_gap_minutes))
    if len(times) >= cap:
        t = max(t, times[-cap] + timedelta(hours=24))
    return t


def awake(t: datetime) -> datetime:
    """Content Rewards only takes a post within 30 minutes. When you are the one who submits, posts wait for
    your daytime (WAKING_HOURS, your local time)."""
    a, b = get_settings().waking_hours
    loc = t.astimezone()
    if a <= loc.hour < b:
        return t
    day = loc.replace(hour=a, minute=0, second=0, microsecond=0)
    return day if loc.hour < a else day + timedelta(days=1)


def new_york(t: datetime) -> datetime:
    """t on New York's clock, daylight saving included (Windows has no time zone database)."""
    u = t.astimezone(timezone.utc)
    sunday = lambda month, n: (lambda d: d + timedelta(days=(6 - d.weekday()) % 7 + 7 * (n - 1)))(datetime(u.year, month, 1, tzinfo=timezone.utc))
    summer = sunday(3, 2) + timedelta(hours=7) <= u < sunday(11, 1) + timedelta(hours=6)
    return u.astimezone(timezone(timedelta(hours=-4 if summer else -5)))


def peak(t: datetime, hours: tuple[float, float]) -> datetime:
    """The first moment from t on inside the peak hours, New York time."""
    a, b = hours
    ny = new_york(t)
    at = ny.hour + ny.minute / 60
    if a <= at < b:
        return t
    day = ny.date() if at < a else ny.date() + timedelta(days=1)
    guess = datetime(day.year, day.month, day.day, int(a), round(a % 1 * 60), tzinfo=ny.tzinfo)
    return guess + timedelta(hours=int(a) - new_york(guess).hour)          # the clocks changed in between


def good_time(t: datetime, by_itself: bool, platform: str = "") -> datetime:
    """The first moment from t on that suits a post: your daytime when you submit by hand, otherwise the platform's
    peak hours (PEAK_HOURS), or the hours your viewers are up (AUDIENCE_HOURS_UTC, may run past midnight)."""
    if not by_itself:
        return awake(t)
    if best := get_settings().peak_hours.get(platform):
        return peak(t, best)
    hours = get_settings().audience_hours_utc
    if not hours:
        return t
    a, b = hours
    u = t.astimezone(timezone.utc)
    if (a <= u.hour < b) if a <= b else (u.hour >= a or u.hour < b):
        return t
    start = u.replace(hour=a, minute=0, second=0, microsecond=0)
    return start if start > u else start + timedelta(days=1)


def view(s: Session, now: datetime | None = None) -> list[dict]:
    """The queue in order, with the time each clip should go out."""
    now = now or utcnow()
    from .cr_submit import ready
    by_itself = ready(s)
    out = []
    for aid in s.scalars(select(Post.account_id).where(Post.status.in_(WAITING)).distinct()).all():
        acct = s.get(PlatformAccount, aid)
        held = on_hold(s, aid)
        times = [_aware(t) for t in s.scalars(select(Post.published_at).where(
            Post.account_id == aid, Post.status == "PUBLISHED", Post.published_at >= now - timedelta(hours=24)))]
        for p in _line(s, aid):
            eta = None if held else next_time(times, accounts.effective_cap(acct), now)
            if eta:
                eta = good_time(eta, by_itself, acct.platform)
                times.append(eta)
            out.append({"id": str(p.id), "clip_id": str(p.clip_id), "account": "@" + acct.handle.lstrip("@"),
                        "platform": acct.platform, "held": held,
                        "status": p.status, "eta": eta.astimezone(timezone.utc).isoformat() if eta else None, "error": p.last_error})
    return sorted(out, key=lambda x: x["eta"] or "9")


# ------------------------------------------------------------------ the poster process

def _to_checking(s: Session, post: Post, now: datetime, why: str) -> None:
    from .transitions import transition
    clip = s.get(Clip, post.clip_id)
    if clip.state == "PUBLISHING":
        transition(s, clip, "PUBLISH_FAILED", "worker:poster", reason=why[:300])
    if clip.state == "PUBLISH_FAILED":
        transition(s, clip, "READY_MANUAL", "worker:poster", reason="checking whether it went out")
    post.status, post.last_error = "CHECKING", why[:2000]
    post.scheduled_for = now + CHECK_AFTER


def _recover(s: Session, now: datetime) -> None:
    """Posts cut off mid-way by a crash or restart."""
    for p in s.scalars(select(Post).where(Post.status.in_((*IN_FLIGHT, "RETRY")), Post.mode == "direct",
                                          Post.platform.in_(igc.POSTABLE))).all():
        if _aware(p.scheduled_for or p.consent_recorded_at or now) < now - STUCK_AFTER:
            _to_checking(s, p, now - CHECK_AFTER, "interrupted while posting")


def _check(s: Session, post: Post, now: datetime) -> None:
    from .publish import mark_published
    clip, acct = s.get(Clip, post.clip_id), s.get(PlatformAccount, post.account_id)
    try:
        ref = igc.find_live(s, post, clip, acct)
    except Exception as e:  # noqa: BLE001  (can't tell yet: look again later, send nothing)
        post.scheduled_for = now + CHECK_AFTER
        if not (post.last_error or "").startswith("can't check"):
            notify("warn", f"Can't check {acct.platform.capitalize()} for '{clip.title}'; I'll keep trying and won't re-post meanwhile.")
        post.last_error = f"can't check {acct.platform.capitalize()}: {e}"[:2000]
        return
    if ref:
        post.external_post_id = ref.external_id
        post.published_at = ref.published_at
        mark_published(s, post, ref.url, "worker:poster")
        clip.last_error = None
        _announce(clip, post)
    elif post.attempts >= MAX_TRIES:
        post.status = "FAILED"
        clip.last_error = post.last_error
        notify("error", f"Couldn't post '{clip.title}' after {post.attempts} tries: {post.last_error}")
    else:
        post.status, post.scheduled_for = "QUEUED", None


def _announce(clip: Clip, post: Post) -> None:
    from .cr_submit import ready
    with session_scope() as s:
        auto = ready(s)
    notify("info", f"Posted '{clip.title}' on {post.platform.capitalize()}. "
                   + ("Submitting it in Content Rewards now." if auto else
                      "Submit it in Content Rewards within 30 minutes, or it earns nothing."), post.url)


def run_once(now: datetime | None = None, log=print, blocked=None) -> int:
    """One pass: settle unknown posts, then publish at most one clip per account. Returns how many went out.
    blocked(campaign url) says why a clip couldn't be submitted right now; such clips keep waiting."""
    now = now or utcnow()
    with session_scope() as s:
        if is_halted(s):
            return 0
        _recover(s, now)
        s.commit()
        for p in s.scalars(select(Post).where(Post.status == "CHECKING", Post.scheduled_for <= now)).all():
            _check(s, p, now)
            s.commit()
        account_ids = list(s.scalars(select(Post.account_id).where(Post.status == "QUEUED").distinct()).all())
    sent = 0
    for aid in account_ids:
        pid = _claim_next(aid, now, log, blocked)
        if pid is None:
            continue
        igc.publish_claimed(pid)
        with session_scope() as s:
            p = s.get(Post, pid)
            clip = s.get(Clip, p.clip_id)
            log(f"  {clip.title[:60]!r}: {p.status} {p.url or p.last_error or ''}")
            if p.status == "PUBLISHED":
                sent += 1
                _announce(clip, p)
            elif p.status == "RETRY":                     # temporary: look first, then try again
                _to_checking(s, p, now, p.last_error or "temporary failure")
            elif p.status == "CLAIMED":                   # platform breaker is open: nothing was sent
                p.status = "QUEUED"
            else:
                notify("error", f"Not posted: '{clip.title}': {p.last_error}")
    return sent


def _claim_next(account_id, now: datetime, log=print, blocked=None):
    with session_scope() as s:
        acct = s.get(PlatformAccount, account_id)
        if on_hold(s, account_id):
            return None
        line = _line(s, account_id)
        if any(p.status == "CHECKING" for p in line) or igc.pacing_problems(s, acct, now):
            return None
        from .cr_submit import ready
        if good_time(now, ready(s), acct.platform) != now:
            return None
        for p in line:
            clip = s.get(Clip, p.clip_id)
            bad = igc.preview(s, clip, acct, p.caption or clip.caption_text or "")["hard_blockers"]
            if bad:                                       # e.g. the campaign ended while it waited
                p.status, p.last_error = "BLOCKED", "; ".join(bad)[:2000]
                clip.last_error = p.last_error
                notify("warn", f"Took '{clip.title}' out of the queue: {p.last_error}")
                continue
            if blocked:
                url = s.get(Campaign, clip.campaign_id).url
                s.commit()                                # looking takes seconds: don't hold the database
                if url and blocked(url):
                    continue
            won = s.execute(update(Post).where(Post.id == p.id, Post.status == "QUEUED")
                            .values(status="CLAIMED", scheduled_for=now)).rowcount
            if won:
                return p.id
    return None


def keep_tokens_fresh() -> None:
    """Long-lived Instagram tokens die after 60 days unless someone renews them."""
    with session_scope() as s:
        for cred in s.scalars(select(OAuthCredential).where(OAuthCredential.revoked_at.is_(None))).all():
            acct = s.get(PlatformAccount, cred.account_id)
            if not acct or acct.platform != "instagram":
                continue
            igc.maybe_refresh(s, acct)
            exp = _aware(cred.expires_at)
            if exp and exp - utcnow() < timedelta(days=5):
                notify("warn", f"The Instagram token for @{acct.handle} runs out on {exp:%d %b}. Reconnect it in Accounts.")


def beat(now: datetime | None = None) -> None:
    with session_scope() as s:
        s.merge(SystemFlag(key=HEARTBEAT, value={"at": (now or utcnow()).isoformat()}))


def last_beat(s: Session) -> datetime | None:
    f = s.get(SystemFlag, HEARTBEAT)
    return datetime.fromisoformat(f.value["at"]) if f else None


def run_forever(every: int = 60, log=print, power_off: bool = False) -> None:
    from . import analytics, autopilot, cr_submit, cr_watch, poweroff, tidy
    from .backup import backup_if_due
    daily = 0.0
    steps = [beat, lambda: run_once(log=log, blocked=cr_submit.blocked), lambda: cr_submit.run_due(log=log), lambda: autopilot.step(log=log),
             lambda: tidy.run_once(log=log), lambda: analytics.run_once(log=log), lambda: cr_watch.run_once(log=log)]
    if power_off:
        night = poweroff.PowerOff()
        steps.append(lambda: night.step(log=log))
    while True:
        for step in steps:
            try:
                step()
            except Exception as e:  # noqa: BLE001  (one bad pass must not stop the poster)
                log(f"poster: {type(e).__name__}: {e}")
        if time.monotonic() - daily > 6 * 3600 or not daily:
            daily = time.monotonic()
            for step in (keep_tokens_fresh, lambda: backup_if_due(log=log)):
                try:
                    step()
                except Exception as e:  # noqa: BLE001
                    log(f"poster upkeep: {type(e).__name__}: {e}")
                    notify("warn", f"Upkeep problem: {e}")
        time.sleep(every)
