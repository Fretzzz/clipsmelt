"""Orchestrator tick (plan §3.1). One pass over every stage; safe to run repeatedly.

Phase 1 runs this from the CLI (`agent tick` / `agent run`). Phase 2 moves each stage onto
a Celery queue with the same functions; the stage functions are already idempotent.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from . import accounts, audit, campaigns, ingest, pipeline, publish
from .db import session_scope
from .models import (AccountHealthSnapshot, Campaign, Clip, PlatformAccount, Post, SourceAsset,
                     Submission, SystemFlag)
from .notifier import notify
from .policy import is_halted
from .publishers import get_publisher
from .publishers.base import PostRef
from .retry import due

HEALTH_EVERY = timedelta(hours=2)
METRICS_EVERY = timedelta(hours=2)


def _last_run(s, key: str) -> datetime | None:
    f = s.get(SystemFlag, f"last_run:{key}")
    return datetime.fromisoformat(f.value["at"]) if f else None


def _mark_run(s, key: str, now: datetime) -> None:
    s.merge(SystemFlag(key=f"last_run:{key}", value={"at": now.isoformat()}))


def tick(log=print, now: datetime | None = None, render_limit: int = 10) -> dict:
    now = now or datetime.now(timezone.utc)
    stats: dict[str, int] = {}
    with session_scope() as s:
        if is_halted(s):
            log("halted: kill switch is on. `agent resume` to continue.")
            return {"halted": 1}

    # S6b: final edit for approved clips (first: you are waiting for them; a couple per tick)
    from . import finish
    for cid in finish.pending(limit=2):
        if finish.finish_clip(cid, log):
            stats["finished"] = stats.get("finished", 0) + 1

    # S1/S2: lifecycle and qualification
    with session_scope() as s:
        campaigns.expire_and_exhaust(s, now)
        from . import discovery
        for c in s.scalars(select(Campaign).where(Campaign.state.in_(("DISCOVERED",)))).all():
            if discovery.is_suggestion(c):
                continue          # suggestions wait for the operator's yes or no
            r = campaigns.qualify(s, c)
            log(f"campaign '{c.title}': {c.state} ({r})")

    # S3: ingest
    with session_scope() as s:
        for c in s.scalars(select(Campaign).where(Campaign.state == "ACTIVE")).all():
            have = {a.origin_url for a in c.assets if a.ingested_at}
            todo = [x for x in (c.rules_json or {}).get("sources", []) if x.get("location") not in have]
            if todo:
                log(f"ingest '{c.title}': {len(todo)} source(s)")
                stats["ingested"] = stats.get("ingested", 0) + len(ingest.ingest_campaign(s, c, log))

    # S4: analyze
    with session_scope() as s:
        assets = s.scalars(select(SourceAsset).join(Campaign).where(
            SourceAsset.ingested_at.is_not(None), SourceAsset.analyzed_at.is_(None),
            Campaign.state == "ACTIVE")).all()
        ids = [a.id for a in assets]
    for aid in ids:
        with session_scope() as s:
            a = s.get(SourceAsset, aid)
            log(f"analyze asset {a.id}")
            stats["selected"] = stats.get("selected", 0) + len(pipeline.analyze_asset(s, a, log))

    # A render cut off by a restart would stay "Editing" forever: put it back in line
    with session_scope() as s:
        for c in s.scalars(select(Clip).where(Clip.state == "RENDERING")).all():
            at = c.updated_at if c.updated_at.tzinfo else c.updated_at.replace(tzinfo=timezone.utc)
            if now - at > timedelta(minutes=45):
                pipeline.transition(s, c, "RENDER_FAILED", "worker:edit", error="interrupted by a restart")

    # S5/S6: render + QA (retry failed renders after backoff)
    with session_scope() as s:
        sel = s.scalars(select(Clip.id).where(Clip.state == "SELECTED").limit(render_limit)).all()
        failed = [c.id for c in s.scalars(select(Clip).where(Clip.state == "RENDER_FAILED")).all()
                  if due(c.updated_at, c.render_attempts, now)]
    for cid in list(sel) + failed:
        with session_scope() as s:
            clip = s.get(Clip, cid)
            if clip.state == "RENDER_FAILED":
                pipeline.render_clip(s, clip, log)
                if clip.state == "RENDERED":
                    pipeline.qa_clip(s, clip, log)
            else:
                pipeline.process_selected(s, clip, log)
            stats["rendered"] = stats.get("rendered", 0) + 1

    # S7: approvals housekeeping
    with session_scope() as s:
        publish.expire_approvals(s, now, notify)

    # Accounts: health every 2 h, onboarding gates
    with session_scope() as s:
        last = _last_run(s, "health")
        if last is None or now - last >= HEALTH_EVERY:
            for acct in s.scalars(select(PlatformAccount).where(
                    PlatformAccount.state.notin_(("RETIRED",)))).all():
                h = accounts.record_health(s, acct, now)
                if acct.state == "PAUSED":
                    notify("warn", f"@{acct.handle} paused (health {h.score})")
            _mark_run(s, "health", now)
        for acct in s.scalars(select(PlatformAccount).where(PlatformAccount.state == "ONBOARDING")).all():
            accounts.advance_onboarding(s, acct)

    # S8: schedule and publish
    with session_scope() as s:
        publish.schedule_waiting(s, now)
    with session_scope() as s:
        publish.publish_due(s, now, log)

    # S10: metrics from official analytics
    with session_scope() as s:
        last = _last_run(s, "metrics")
        if last is None or now - last >= METRICS_EVERY:
            refresh_metrics(s, log)
            _mark_run(s, "metrics", now)
    return stats


def refresh_metrics(s, log=print) -> None:
    for post in s.scalars(select(Post).where(Post.status.in_(("PUBLISHED", "DRAFT_SENT")),
                                             Post.mode.in_(("direct", "draft")))).all():
        acct = s.get(PlatformAccount, post.account_id)
        pub = get_publisher(post.platform, post.mode)
        ref = PostRef(post.platform, post.external_post_id or "", post.url)
        try:
            if post.status == "DRAFT_SENT":
                ref = pub.poll(s, acct, ref)
                if ref.status == "live" and ref.url:
                    publish.mark_published(s, post, ref.url, "worker:publish")
                continue
            m = pub.metrics(s, acct, ref)
            if m:
                post.metrics = {**(post.metrics or {}), **m}
        except Exception as e:  # noqa: BLE001
            audit.log(s, "worker:metrics", "post", post.id, "metrics.failed", error=str(e)[:300])
