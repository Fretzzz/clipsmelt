"""Dashboard API: REST for tables, SSE for live updates (plan §10).

Binds to localhost by default. Set DASHBOARD_TOKEN to require a sign-in (the /login page sets a
cookie; scripts can send the X-Agent-Token header). Mutating requests must also come from the
same origin (CSRF guard).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from sqlalchemy import func, select

from .. import accounts as acc_mod
from .. import audit, campaigns, publish, submission
from ..config import get_settings
from ..db import init_engine, session_scope
from ..models import (Approval, Campaign, Clip, ClipCandidate, Event, Incident, OnboardingTask,
                      PlatformAccount, Post, Submission, utcnow)
from ..policy import is_halted, latest_health, on_hold, set_halt
from ..states import CLIP_COLUMNS
from ..storage import storage

STATIC = Path(__file__).parent / "static"
TOKEN = os.environ.get("DASHBOARD_TOKEN", "")

app = FastAPI(title="clipagent", docs_url="/api/docs")


@app.on_event("startup")
def _startup() -> None:
    init_engine()


@app.middleware("http")
async def guard(request: Request, call_next):
    if TOKEN and request.url.path not in ("/login", "/healthz", "/fonts/nunito.woff2", "/oauth/youtube/callback"):
        supplied = request.headers.get("x-agent-token") or request.cookies.get("agent_token") or ""
        if not secrets.compare_digest(supplied.encode(), TOKEN.encode()):
            if request.method == "GET" and "text/html" in request.headers.get("accept", ""):
                return RedirectResponse("/login", status_code=303)
            return JSONResponse({"detail": "sign in first"}, status_code=401)
    if request.method in ("POST", "PUT", "DELETE", "PATCH"):
        origin = request.headers.get("origin") or request.headers.get("referer")
        if origin and urlparse(origin).netloc != request.url.netloc:
            return JSONResponse({"detail": "cross-origin request refused"}, status_code=403)
        if request.headers.get("x-requested-with") != "clipagent":
            return JSONResponse({"detail": "missing X-Requested-With"}, status_code=403)
    resp = await call_next(request)
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "same-origin"
    return resp


# ------------------------------------------------------------------ sign-in and health

_misses: list[float] = []          # recent wrong passwords, all visitors together (there is one user)
MAX_MISSES, MISS_WINDOW_S = 10, 900


@app.get("/login", response_class=HTMLResponse)
def login_page():
    return (STATIC / "login.html").read_text(encoding="utf-8")


@app.post("/login")
def login(request: Request, body: dict = Body(...)):
    now = time.monotonic()
    _misses[:] = [t for t in _misses if now - t < MISS_WINDOW_S]
    if len(_misses) >= MAX_MISSES:
        raise HTTPException(429, "Too many wrong tries. Wait 15 minutes.")
    if not TOKEN or not secrets.compare_digest(str(body.get("password", "")).strip().encode(), TOKEN.encode()):
        _misses.append(now)
        raise HTTPException(401, "That's not the dashboard password.")
    resp = JSONResponse({"result": "ok"})
    resp.set_cookie("agent_token", TOKEN, httponly=True, samesite="strict", max_age=90 * 86400,
                    secure=request.url.scheme == "https")
    return resp


@app.get("/healthz")
def healthz():
    """For the server's own checks; says nothing about clips or accounts."""
    with session_scope() as s:
        s.scalar(select(func.count(Campaign.id)))
    return {"ok": True}


def _id(v) -> str:
    return str(v)


def _ok(fn):
    try:
        return fn()
    except (ValueError, PermissionError) as e:
        raise HTTPException(400, str(e))


def _row_clip(s, c: Clip) -> dict:
    cand = s.get(ClipCandidate, c.candidate_id)
    camp = s.get(Campaign, c.campaign_id)
    thumb = None
    if c.render_key:
        tkey = str(Path(c.render_key).parent.as_posix()) + "/thumb.jpg"
        thumb = f"/media/{tkey}" if storage().exists(tkey) else None
    return {"id": _id(c.id), "state": c.state, "title": c.title, "caption": c.caption_text,
            "campaign": camp.title, "campaign_id": _id(camp.id), "duration": c.duration_s,
            "score": (cand.scores or {}).get("total"), "scores": cand.scores, "qa": c.qa_report,
            "video": f"/media/{c.render_key}" if storage().exists(c.render_key) else None, "thumb": thumb,
            "transcript": cand.transcript, "window": [cand.start_s, cand.end_s],
            "updated_at": c.updated_at.isoformat() if c.updated_at else None,
            "last_error": c.last_error}


@app.get("/", response_class=HTMLResponse)
def index():
    return (STATIC / "index.html").read_text(encoding="utf-8")


@app.get("/fonts/nunito.woff2")
def font():
    """The page's lettering. Open to everyone, because the sign-in page uses it too."""
    return FileResponse(STATIC / "nunito.woff2", media_type="font/woff2", headers={"Cache-Control": "public, max-age=31536000"})


@app.get("/media/{key:path}")
def media(key: str):
    try:
        p = storage().path(key)
    except ValueError:
        raise HTTPException(404)
    if not p.exists() or p.suffix.lower() not in (".mp4", ".jpg", ".png"):
        raise HTTPException(404)
    return FileResponse(p)


@app.get("/api/overview")
def overview():
    st = get_settings()
    now = datetime.now(timezone.utc)
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week = now - timedelta(days=7)
    with session_scope() as s:
        counts = dict(s.execute(select(Clip.state, func.count()).group_by(Clip.state)).all())
        def ev_count(action_prefix: str, since) -> int:
            return s.scalar(select(func.count(Event.id)).where(Event.action.like(action_prefix + "%"),
                                                               Event.ts >= since)) or 0
        subs = s.scalars(select(Submission)).all()
        decided = [x for x in subs if x.status in ("APPROVED", "REJECTED", "PAID", "CLOSED")]
        approved = [x for x in decided if x.status in ("APPROVED", "PAID")]
        views = [int((p.metrics or {}).get("views", 0)) for p in s.scalars(
            select(Post).where(Post.status == "PUBLISHED", Post.mode != "dry_run")).all()]
        approvals = s.scalars(select(Approval).where(Approval.decided_at.is_(None))
                              .order_by(Approval.requested_at)).all()
        return {
            "settings": {"autonomy": st.autonomy_level, "dry_run": st.dry_run, "halt": is_halted(s)},
            "columns": [{"name": n, "count": sum(counts.get(x, 0) for x in g), "states": sorted(g)}
                        for n, g in CLIP_COLUMNS],
            "today": {"rendered": ev_count("state.RENDERED", day0), "published": ev_count("post.published", day0),
                      "submitted": ev_count("submission.submitted", day0),
                      "approved": ev_count("submission.approved", day0),
                      "errors": ev_count("incident.opened", day0)},
            "week": {
                "earnings_usd": sum((x.earnings_cents or 0) for x in approved
                                    if x.decided_at and (x.decided_at if x.decided_at.tzinfo else
                                                         x.decided_at.replace(tzinfo=timezone.utc)) >= week) / 100,
                "pending": sum(1 for x in subs if x.status in ("PENDING", "SUBMITTED", "APPEALED")),
                "approval_rate": round(len(approved) / len(decided) * 100, 1) if decided else None,
                "avg_views": round(sum(views) / len(views)) if views else None},
            "needs_you": [{"id": _id(a.id), "kind": a.kind, "entity_type": a.entity_type,
                           "entity_id": _id(a.entity_id), "summary": a.summary,
                           "age_h": round((now - (a.requested_at if a.requested_at.tzinfo else
                                                  a.requested_at.replace(tzinfo=timezone.utc))).total_seconds() / 3600, 1)}
                          for a in approvals],
            "incidents": s.scalar(select(func.count(Incident.id)).where(Incident.resolved_at.is_(None))),
        }


@app.get("/api/state")
def whole_state(request: Request, have: str = ""):
    """Everything the dashboard shows, in one request. `have` is the version the page already has:
    if nothing changed since, only that is said."""
    data = {"overview": overview(), "clips": list_clips(), "campaigns": list_campaigns(), "accounts": list_accounts(),
            "posts": list_posts(), "subs": list_submissions(), "incidents": list_incidents(), "events": recent_events(60),
            "found": discover_list(), "ig": ig_accounts(), "line": posting_queue(), "yt": yt_accounts(request),
            "auto": autopilot_status()}
    v = hashlib.sha1(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()[:16]
    return {"v": v} if v == have else {"v": v, **data}


@app.get("/api/clips")
def list_clips(state: str | None = None):
    with session_scope() as s:
        q = select(Clip).order_by(Clip.updated_at.desc())
        if state:
            q = q.where(Clip.state.in_(state.upper().split(",")))
        clips = s.scalars(q.limit(300)).all()
        # load what each row needs in one go, not one lookup per clip (kept: the session forgets unused rows)
        near = [s.scalars(select(m).where(m.id.in_({getattr(c, k) for c in clips}))).all()
                for m, k in ((ClipCandidate, "candidate_id"), (Campaign, "campaign_id"))]
        rows = [_row_clip(s, c) for c in clips]
        del near
        return [{k: v for k, v in r.items() if k not in ("transcript", "scores")} for r in rows]


@app.get("/api/clips/{cid}")
def get_clip(cid: str):
    with session_scope() as s:
        c = s.get(Clip, _uuid(cid))
        if not c:
            raise HTTPException(404)
        row = _row_clip(s, c)
        row["events"] = [{"ts": e.ts.isoformat(), "actor": e.actor, "action": e.action, "payload": e.payload}
                         for e in s.scalars(select(Event).where(Event.entity_id == c.id)
                                            .order_by(Event.id.desc()).limit(50)).all()]
        return row


@app.post("/api/clips/{cid}/approve")
def approve(cid: str, body: dict = Body(default={})):
    with session_scope() as s:
        c = s.get(Clip, _uuid(cid))
        result = _ok(lambda: publish.approve_clip(s, c, "operator:dashboard", body.get("note", ""),
                                                  caption=body.get("caption"), title=body.get("title")))
        clip_id = c.id
    if result == "FINISHING" and os.environ.get("CLIPAGENT_FINISH_INLINE", "1") == "1":
        from .. import finish
        finish.start_background(clip_id)      # starts after the approval is committed
    return {"result": result}


@app.post("/api/clips/approve-all")
def approve_all(body: dict = Body(...)):
    """You pressed Approve all: every clip that was on your screen (the ids you were shown), nothing newer."""
    from .. import finish, titles
    ok, failed, edits = 0, [], False
    for cid in body.get("ids") or []:
        with session_scope() as s:
            c = s.get(Clip, _uuid(cid))
            if not c or c.state != "AWAITING_APPROVAL":
                continue
            if why := (c.qa_report or {}).get("hold"):
                failed.append(f"left for you to decide: {why}")
                continue
            try:
                t = titles.for_bulk(s, c)
                r = publish.approve_clip(s, c, "operator:dashboard", "approved in one go", title=t,
                                         caption=titles.caption(s, c, t))
                ok, edits = ok + 1, edits or r == "FINISHING"
            except (ValueError, PermissionError) as e:
                s.rollback()
                failed.append(str(e))
    if edits and os.environ.get("CLIPAGENT_FINISH_INLINE", "1") == "1":
        finish.start_background_all()
    return {"approved": ok, "failed": failed}


@app.get("/api/autopilot")
def autopilot_status():
    from .. import autopilot
    with session_scope() as s:
        return autopilot.status(s)


@app.post("/api/autopilot")
def autopilot_save(body: dict = Body(...)):
    from .. import autopilot
    with session_scope() as s:
        _ok(lambda: autopilot.save(s, bool(body.get("on")), [str(x) for x in body.get("campaigns") or []], bool(body.get("submit"))))
        s.flush()
        return autopilot.status(s)


@app.post("/api/ai-key")
def ai_key(body: dict = Body(...)):
    from .. import vault
    key = str(body.get("key", "")).strip()
    if not key.startswith("sk-ant-"):
        raise HTTPException(400, "that doesn't look like an Anthropic API key (they start with sk-ant-)")
    with session_scope() as s:
        vault.put(s, "anthropic", {"key": key})
        audit.log(s, "operator:dashboard", "system", None, "ai.key_saved")
    return {"result": "ok"}


@app.get("/api/youtube")
def yt_accounts(request: Request):
    from .. import youtube_connect as yt
    with session_scope() as s:
        return {"accounts": yt.connected(s), "ready": all(yt.client(s)), "redirect": _yt_redirect(request),
                "live": "youtube" in get_settings().live_platforms or not get_settings().dry_run}


def _yt_redirect(request: Request) -> str:
    return str(request.base_url).replace("//127.0.0.1", "//localhost") + "oauth/youtube/callback"


@app.post("/api/youtube/client")
def yt_client(body: dict = Body(...)):
    from .. import youtube_connect as yt
    with session_scope() as s:
        _ok(lambda: yt.save_client(s, str(body.get("client_id", "")), str(body.get("client_secret", ""))))
    return {"result": "ok"}


@app.post("/api/youtube/start")
def yt_start(request: Request):
    from .. import youtube_connect as yt
    with session_scope() as s:
        return {"url": _ok(lambda: yt.start(s, _yt_redirect(request)))}


@app.get("/oauth/youtube/callback", response_class=HTMLResponse)
def yt_callback(state: str = "", code: str = "", error: str = ""):
    """Google sends you back here. Open without the sign-in cookie, so it accepts only the one-time state."""
    from html import escape
    from .. import youtube_connect as yt
    try:
        if error or not code:
            raise ValueError("Google sign-in was cancelled" if error == "access_denied" else f"Google said: {error or 'no code'}")
        with session_scope() as s:
            msg = f"Connected @{yt.finish(s, state, code).handle.lstrip('@')}."
    except ValueError as e:
        msg = f"Not connected: {e}"
    return ("<!doctype html><meta charset=utf-8><meta name=color-scheme content=dark><title>YouTube</title>"
            "<body style='font:16px system-ui;background:#0c0a0b;color:#f6f1ee;display:grid;place-items:center;height:90vh'>"
            f"<div><p>{escape(msg)}</p><a style='color:#ff8a4d' href='/#accounts'>Back to ClipSmelt</a></div>")


@app.post("/api/clips/{cid}/reject")
def reject(cid: str, body: dict = Body(default={})):
    with session_scope() as s:
        c = s.get(Clip, _uuid(cid))
        _ok(lambda: publish.reject_clip(s, c, "operator:dashboard", body.get("note", "")))
        return {"result": "DISCARDED"}


@app.get("/api/discover")
def discover_list():
    from .. import discovery
    with session_scope() as s:
        return discovery.suggestions(s)


@app.post("/api/discover/link")
def discover_link(body: dict = Body(...)):
    from .. import discovery
    with session_scope() as s:
        c = _ok(lambda: discovery.add_link(s, str(body.get("url", "")), str(body.get("note", ""))[:500]))
        return {"id": _id(c.id)}


@app.post("/api/discover/refresh")
def discover_refresh():
    from .. import discovery
    with session_scope() as s:
        return {"message": discovery.refresh_from_feed(s)}


@app.post("/api/discover/{cid}/go")
def discover_go(cid: str):
    from .. import discovery
    with session_scope() as s:
        c = s.get(Campaign, _uuid(cid))
        if not c:
            raise HTTPException(404)
        return {"result": _ok(lambda: discovery.go(s, c, "operator:dashboard"))}


@app.post("/api/discover/{cid}/skip")
def discover_skip(cid: str, body: dict = Body(default={})):
    from .. import discovery
    with session_scope() as s:
        c = s.get(Campaign, _uuid(cid))
        if not c:
            raise HTTPException(404)
        return {"result": discovery.skip(s, c, str(body.get("reason", ""))[:200], "operator:dashboard")}


@app.post("/api/clips/{cid}/posted")
def posted(cid: str, body: dict = Body(...)):
    """L1: you posted the clip yourself; record the link and build the submission pack."""
    url = (body.get("url") or "").strip()
    if not url.startswith("https://"):
        raise HTTPException(400, "paste the full https:// link of your post")
    with session_scope() as s:
        c = s.get(Clip, _uuid(cid))
        a = s.get(PlatformAccount, _uuid(body.get("account_id", "")))
        if not c or not a:
            raise HTTPException(404)
        p = _ok(lambda: publish.record_manual_post(s, c, a, url))
        sub = s.scalars(select(Submission).where(Submission.post_id == p.id)).first()
        return {"result": "PUBLISHED", "submission_id": _id(sub.id) if sub else None}


@app.get("/api/instagram")
def ig_accounts():
    from .. import instagram_connect as igc
    with session_scope() as s:
        return {"accounts": igc.connected(s), "live": "instagram" in get_settings().live_platforms
                or not get_settings().dry_run}


@app.post("/api/instagram/connect")
def ig_connect(body: dict = Body(...)):
    """You paste a token generated in your own Meta app; it is checked with Instagram and stored sealed."""
    from .. import instagram_connect as igc
    with session_scope() as s:
        a = _ok(lambda: igc.connect_with_token(s, str(body.get("token", "")), str(body.get("ig_id", ""))))
        return {"id": _id(a.id), "handle": a.handle}


@app.post("/api/instagram/{aid}/disconnect")
def ig_disconnect(aid: str):
    from .. import instagram_connect as igc
    with session_scope() as s:
        a = s.get(PlatformAccount, _uuid(aid))
        if not a:
            raise HTTPException(404)
        igc.disconnect(s, a)
        return {"result": "ok"}


@app.post("/api/clips/{cid}/post-preview")
def post_preview(cid: str, body: dict = Body(...)):
    from .. import instagram_connect as igc
    with session_scope() as s:
        c = s.get(Clip, _uuid(cid))
        if not c:
            raise HTTPException(404)
        a = s.get(PlatformAccount, _uuid(body["account_id"])) if body.get("account_id") else None
        out = igc.preview(s, c, a, body.get("caption"))
        s.rollback()                     # preview never changes anything
        return out


@app.post("/api/clips/{cid}/publish")
def publish_now(cid: str, body: dict = Body(...)):
    """You pressed Post: publish this approved clip to the Instagram account you picked."""
    from .. import instagram_connect as igc
    with session_scope() as s:
        c = s.get(Clip, _uuid(cid))
        a = s.get(PlatformAccount, _uuid(body.get("account_id", "")))
        if not c or not a:
            raise HTTPException(404)
        p = _ok(lambda: igc.post_now(s, c, a, str(body.get("caption", ""))))
        return {"post_id": _id(p.id), "status": "PUBLISHING"}


@app.post("/api/clips/{cid}/queue")
def queue_clip(cid: str, body: dict = Body(...)):
    """You pressed Add to queue: post this approved clip by itself once the daily limit and gap allow."""
    from .. import posting
    with session_scope() as s:
        c = s.get(Clip, _uuid(cid))
        a = s.get(PlatformAccount, _uuid(body.get("account_id", "")))
        if not c or not a:
            raise HTTPException(404)
        p = _ok(lambda: posting.enqueue(s, c, a, str(body.get("caption", ""))))
        eta = next((q["eta"] for q in posting.view(s) if q["id"] == str(p.id)), None)
        return {"post_id": _id(p.id), "status": "QUEUED", "eta": eta}


@app.post("/api/posts/{pid}/unqueue")
def unqueue(pid: str):
    from .. import posting
    with session_scope() as s:
        p = s.get(Post, _uuid(pid))
        if not p:
            raise HTTPException(404)
        _ok(lambda: posting.remove(s, p))
        return {"result": "removed"}


@app.get("/api/queue")
def posting_queue():
    from .. import posting
    with session_scope() as s:
        beat = posting.last_beat(s)
        return {"items": posting.view(s), "peak": get_settings().peak_hours,
                "running": bool(beat and datetime.now(timezone.utc) - beat < timedelta(minutes=15))}


@app.get("/api/posts/{pid}")
def post_status(pid: str):
    with session_scope() as s:
        p = s.get(Post, _uuid(pid))
        if not p:
            raise HTTPException(404)
        return {"status": p.status, "url": p.url, "error": p.last_error}


@app.get("/api/events")
def recent_events(limit: int = 40):
    with session_scope() as s:
        rows = s.scalars(select(Event).order_by(Event.id.desc()).limit(min(limit, 200))).all()
        return [{"id": e.id, "ts": e.ts.isoformat(), "actor": e.actor, "entity": e.entity_type,
                 "entity_id": str(e.entity_id) if e.entity_id else None, "action": e.action,
                 "payload": {k: v for k, v in (e.payload or {}).items()
                             if k in ("reason", "failures", "error", "url", "reframe", "frm", "to")}}
                for e in rows]


@app.get("/api/campaigns")
def list_campaigns():
    with session_scope() as s:
        out = []
        for c in s.scalars(select(Campaign).order_by(Campaign.score.desc().nulls_last())).all():
            inflight = s.scalar(select(func.count(Clip.id)).where(
                Clip.campaign_id == c.id, Clip.state.notin_(("DISCARDED", "PAID", "CLOSED")))) or 0
            out.append({"id": _id(c.id), "title": c.title, "state": c.state, "score": c.score,
                        "cpm_usd": c.cpm_cents / 100 if c.cpm_cents else None, "runway_days": c.runway_days,
                        "platforms": c.platforms, "creators": c.creators_count, "url": c.url,
                        "inflight": inflight, "rule_diff": campaigns.rule_diff(s, c),
                        "deadline": c.deadline_at.isoformat() if c.deadline_at else None})
        return out


@app.post("/api/campaigns/{cid}/accept")
def accept(cid: str):
    with session_scope() as s:
        _ok(lambda: campaigns.accept_terms(s, s.get(Campaign, _uuid(cid)), "operator:dashboard"))
        return {"result": "ACTIVE"}


@app.post("/api/campaigns/{cid}/recorded")
def analytics_recorded(cid: str):
    from .. import analytics
    with session_scope() as s:
        analytics.recorded(s, s.get(Campaign, _uuid(cid)), "operator:dashboard")
        return {"result": "ok"}


@app.post("/api/campaigns/{cid}/reply-read")
def reply_read(cid: str):
    from .. import cr_watch
    with session_scope() as s:
        cr_watch.read(s, s.get(Campaign, _uuid(cid)), "operator:dashboard")
        return {"result": "ok"}


@app.post("/api/campaigns/{cid}/reapprove")
def reapprove(cid: str):
    with session_scope() as s:
        campaigns.reapprove_rules(s, s.get(Campaign, _uuid(cid)), "operator:dashboard")
        return {"result": "ok"}


@app.get("/api/accounts")
def list_accounts():
    with session_scope() as s:
        out = []
        for a in s.scalars(select(PlatformAccount)).all():
            idx, phase = acc_mod.ramp_phase(a)
            tasks = s.scalars(select(OnboardingTask).where(OnboardingTask.account_id == a.id)
                              .order_by(OnboardingTask.due_on)).all()
            out.append({"id": _id(a.id), "platform": a.platform, "handle": a.handle, "state": a.state,
                        "health": latest_health(s, a.id), "phase": phase, "phase_index": idx,
                        "cap": acc_mod.effective_cap(a), "daily_cap": a.daily_cap, "held": on_hold(s, a.id),
                        "today": acc_mod.scheduled_or_posted_today(s, a),
                        "cr_verified": a.cr_linked_verified, "public": a.is_public,
                        "tasks": [{"id": _id(t.id), "phase": t.phase, "title": t.title,
                                   "due": str(t.due_on), "done": bool(t.done_at)} for t in tasks]})
        return out


@app.post("/api/tasks/{tid}/done")
def task_done(tid: str):
    with session_scope() as s:
        t = s.get(OnboardingTask, _uuid(tid))
        t.done_at = utcnow()
        audit.log(s, "operator:dashboard", "account", t.account_id, "onboarding.task_done", task=t.title)
        s.flush()
        acct = s.get(PlatformAccount, t.account_id)
        return {"result": "ok", "account": acc_mod.advance_onboarding(s, acct)}   # last box ticked -> Active


@app.get("/api/posts")
def list_posts():
    with session_scope() as s:
        return [{"id": _id(p.id), "status": p.status, "mode": p.mode, "platform": p.platform,
                 "account": s.get(PlatformAccount, p.account_id).handle,
                 "scheduled_for": p.scheduled_for.isoformat() if p.scheduled_for else None,
                 "published_at": p.published_at.isoformat() if p.published_at else None,
                 "url": p.url, "error": p.last_error, "metrics": p.metrics}
                for p in s.scalars(select(Post).order_by(Post.scheduled_for.desc().nulls_last()).limit(300)).all()]


@app.get("/api/submissions")
def list_submissions():
    with session_scope() as s:
        return [{"id": _id(x.id), "status": x.status, "pack": x.pack, "views": x.views_verified,
                 "earnings_usd": (x.earnings_cents or 0) / 100, "reason": x.rejection_reason,
                 "appeals": x.appeal_count} for x in s.scalars(select(Submission)).all()]


@app.post("/api/submissions/{sid}/confirm")
def confirm(sid: str):
    with session_scope() as s:
        _ok(lambda: submission.confirm_submitted(s, s.get(Submission, _uuid(sid)), True, "operator:dashboard"))
        return {"result": "SUBMITTED"}


@app.post("/api/submissions/{sid}/review")
def review(sid: str, body: dict = Body(...)):
    with session_scope() as s:
        _ok(lambda: submission.record_review(s, s.get(Submission, _uuid(sid)), body["outcome"],
                                             body.get("reason", ""), body.get("views"),
                                             body.get("earnings_usd"), "operator:dashboard"))
        return {"result": "ok"}


@app.post("/api/submissions/{sid}/close")
def close_submission(sid: str):
    with session_scope() as s:
        submission.close(s, s.get(Submission, _uuid(sid)), "operator:dashboard")
        return {"result": "CLOSED"}


@app.get("/api/incidents")
def list_incidents():
    with session_scope() as s:
        return [{"id": _id(i.id), "severity": i.severity, "class": i.error_class, "entity": i.entity_type,
                 "message": i.message, "opened_at": i.opened_at.isoformat()}
                for i in s.scalars(select(Incident).where(Incident.resolved_at.is_(None))
                                   .order_by(Incident.opened_at.desc())).all()]


@app.post("/api/incidents/{iid}/resolve")
def resolve_incident(iid: str):
    with session_scope() as s:
        i = s.get(Incident, _uuid(iid))
        i.resolved_at, i.resolution = utcnow(), "resolved from dashboard"
        audit.log(s, "operator:dashboard", "incident", i.id, "incident.resolved")
        return {"result": "ok"}


@app.post("/api/accounts/{aid}/hold")
def hold_account(aid: str, body: dict = Body(...)):
    from ..policy import set_hold
    with session_scope() as s:
        a = s.get(PlatformAccount, _uuid(aid))
        if a is None:
            raise HTTPException(404, "no such account")
        set_hold(s, a.id, bool(body.get("on")), "operator:dashboard")
        return {"hold": bool(body.get("on"))}


@app.post("/api/halt")
def halt(body: dict = Body(...)):
    with session_scope() as s:
        if body.get("on"):
            publish.halt_all(s, "operator:dashboard", body.get("reason", ""))
        else:
            set_halt(s, False, "operator:dashboard")
        return {"halt": bool(body.get("on"))}


@app.get("/events/stream")
async def stream(request: Request):
    """Server-sent events: the newest audit events. Postgres can push via LISTEN/NOTIFY;
    on SQLite this polls the append-only events table every 2 s."""
    async def gen():
        with session_scope() as s:
            last = s.scalar(select(func.max(Event.id))) or 0
        while not await request.is_disconnected():
            with session_scope() as s:
                rows = s.scalars(select(Event).where(Event.id > last).order_by(Event.id).limit(100)).all()
                for e in rows:
                    last = e.id
                    data = {"id": e.id, "ts": e.ts.isoformat(), "actor": e.actor, "entity": e.entity_type,
                            "entity_id": str(e.entity_id) if e.entity_id else None, "action": e.action}
                    yield f"id: {e.id}\ndata: {json.dumps(data)}\n\n"
            yield ": keepalive\n\n"
            await asyncio.sleep(2)
    return StreamingResponse(gen(), media_type="text/event-stream")


def _uuid(v: str):
    import uuid
    try:
        return uuid.UUID(v)
    except ValueError:
        raise HTTPException(404)
