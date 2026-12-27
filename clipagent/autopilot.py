"""Autopilot: with your one-time switch, clips of the campaigns you pick go from preview to posted
and submitted without you. An AI reviewer (reviewer.py) stands in for your approval.

    preview -> AI review -> approve + title  or  reject with a reason
    finished edit -> AI look at the final video -> posting queue (every connected platform the campaign takes)
    posted -> submitted in Content Rewards (cr_submit.py)

Without an AI key nobody stands in for you: it approves nothing itself. You approve (one by one, or
"Approve all"), and the final edit, queue, posting and submission still run on their own.

It still can't: join campaigns, create accounts, pass human checks, or change payout details.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import audit, reviewer, vault
from . import instagram_connect as igc
from .db import session_scope
from .models import Campaign, Clip, ClipCandidate, OAuthCredential, PlatformAccount, Post, SourceAsset, SystemFlag, utcnow
from .notifier import notify
from .policy import is_halted, on_hold
from .storage import storage

FLAG = "autopilot"
MIN_QUALITY = 5
QUEUE_AHEAD = 6            # per account: about two days; better clips found later can still get in
REVIEWS_PER_PASS = 3
RETRY_REVIEW = timedelta(minutes=30)
DEFAULTS = {"on": False, "campaigns": [], "submit": False}


def settings(s: Session) -> dict:
    f = s.get(SystemFlag, FLAG)
    return {**DEFAULTS, **(f.value if f else {})}


def save(s: Session, on: bool, campaigns: list[str], submit: bool, actor: str = "operator:dashboard") -> dict:
    ok = {str(c.id) for c in s.scalars(select(Campaign).where(Campaign.state == "ACTIVE"))}
    campaigns = [c for c in campaigns if c in ok]
    if on and not campaigns:
        raise ValueError("pick at least one campaign for Autopilot")
    v = {"on": bool(on), "campaigns": campaigns, "submit": bool(submit), "at": utcnow().isoformat()}
    s.merge(SystemFlag(key=FLAG, value=v))
    audit.log(s, actor, "system", None, "autopilot.on" if on else "autopilot.off", campaigns=campaigns, submit=submit)
    return v


def accounts_for(s: Session, camp: Campaign) -> list[PlatformAccount]:
    out = []
    for a in s.scalars(select(PlatformAccount).where(PlatformAccount.state == "ACTIVE",
                                                     PlatformAccount.platform.in_(igc.POSTABLE))).all():
        cred = s.get(OAuthCredential, a.id)
        if a.platform in (camp.platforms or []) and a.cr_linked_verified and a.external_id and cred and not cred.revoked_at \
                and not on_hold(s, a.id):
            out.append(a)
    return out


def _review(clip_id, final: bool) -> dict | None:
    """Ask once per stage; None = no answer now, try later."""
    stage = "ai_final" if final else "ai_preview"
    with session_scope() as s:
        c = s.get(Clip, clip_id)
        qa = dict(c.qa_report or {})
        old = qa.get(stage) or {}
        if "post" in old and old.get("key") == c.render_key:
            return old
        if old.get("retry") and datetime.fromisoformat(old["retry"]) > utcnow():
            return None
        from .pipeline import clip_words, load_transcript
        cand = s.get(ClipCandidate, c.candidate_id)
        camp = s.get(Campaign, c.campaign_id)
        words = clip_words(cand, load_transcript(s, s.get(SourceAsset, cand.asset_id), lambda *_: None), camp.rules_json)
        text = " ".join(str(w.get("w") or w.get("word") or w.get("t") or "") for w in words)
        key, video, rules, name, rk = reviewer.api_key(s), storage().path(c.render_key), dict(camp.rules_json or {}), camp.title, c.render_key
    try:
        r = {**reviewer.review(key, video, text, rules, name, final), "key": rk}
    except reviewer.ReviewUnavailable as e:
        r = {"retry": (utcnow() + RETRY_REVIEW).isoformat(), "error": str(e)}
        if not old.get("error"):
            notify("warn", f"The AI check isn't answering ({e}). Autopilot waits and tries again.")
    with session_scope() as s:
        c = s.get(Clip, clip_id)
        c.qa_report = {**(c.qa_report or {}), stage: r}
    return r if "post" in r else None


def step(log=print) -> dict:
    """One pass: review a few previews, then queue finished clips."""
    from . import publish
    with session_scope() as s:
        cfg = settings(s)
        if not cfg["on"] or is_halted(s):
            return {}
        ai = bool(reviewer.api_key(s))
        picked = [c.id for c in s.scalars(select(Campaign).where(Campaign.state == "ACTIVE")) if str(c.id) in cfg["campaigns"]]
        waiting = s.scalars(select(Clip).join(ClipCandidate, Clip.candidate_id == ClipCandidate.id).where(
            Clip.state == "AWAITING_APPROVAL", Clip.campaign_id.in_(picked))).all()
        score = lambda c: (s.get(ClipCandidate, c.candidate_id).scores or {}).get("total") or 0
        waiting = [c.id for c in sorted(waiting, key=score, reverse=True)] if ai else []     # no key: approving is yours
        backlog = len(s.scalars(select(Clip.id).where(Clip.state.in_(("FINISHING", "READY_MANUAL")),
                                                      Clip.campaign_id.in_(picked))).all())
    stats = {"approved": 0, "rejected": 0, "queued": 0}
    asked = 0
    for cid in waiting:
        if asked >= REVIEWS_PER_PASS or backlog >= 2 * QUEUE_AHEAD:      # don't pay to review clips weeks early
            break
        asked += 1
        r = _review(cid, final=False)
        if r is None:
            continue
        with session_scope() as s:
            c = s.get(Clip, cid)
            if c.state != "AWAITING_APPROVAL":
                continue                                                 # you decided meanwhile
            if r["post"] and r["quality"] >= MIN_QUALITY and r["title"]:
                camp = s.get(Campaign, c.campaign_id)
                c.title = r["title"]
                publish.approve_clip(s, c, "autopilot", f"AI review {r['quality']}/10", caption=igc.default_caption(c, camp))
                stats["approved"] += 1
                backlog += 1
            else:
                why = "; ".join(r["problems"]) or f"too weak to hold a viewer ({r['quality']}/10)"
                publish.reject_clip(s, c, "autopilot", why[:500])
                stats["rejected"] += 1
                log(f"  autopilot rejected '{c.title[:50]}': {why[:120]}")
    stats["queued"] = _queue_finished(picked, log, ai)
    return stats


def _queue_finished(picked, log, ai: bool) -> int:
    from . import finish, posting
    from .publish import LIVE_CLIP
    n = 0
    with session_scope() as s:
        ids = list(s.scalars(select(Clip.id).where(Clip.campaign_id.in_(picked), Clip.state.in_(("READY_MANUAL", *LIVE_CLIP)))
                             .order_by(Clip.updated_at)).all())
    for cid in ids:
        with session_scope() as s:
            c, camp = s.get(Clip, cid), None
            camp = s.get(Campaign, c.campaign_id)
            have = {p.platform: p for p in s.scalars(select(Post).where(Post.clip_id == cid, Post.mode != "dry_run"))}
            todo = []
            for a in accounts_for(s, camp):
                line = len(s.scalars(select(Post.id).where(Post.account_id == a.id, Post.status.in_(posting.WAITING))).all())
                if a.platform not in have and line < QUEUE_AHEAD and a.platform not in [t[1] for t in todo]:
                    todo.append((a.id, a.platform))
            if not todo:
                continue
            if not finish.is_finished(c):
                if finish.look_for(camp.rules_json or {}) != "none":
                    continue                                             # the final edit failed: that one is yours to judge
        r = _review(cid, final=True) if ai else {"post": True}           # approved by you, and passed the technical checks
        if r is None:
            continue
        if not r["post"]:
            with session_scope() as s:
                c = s.get(Clip, cid)
                if not (c.qa_report or {}).get("ai_final", {}).get("told"):
                    c.qa_report = {**c.qa_report, "ai_final": {**r, "told": True}}
                    c.last_error = "Autopilot held it back: " + "; ".join(r["problems"])[:400]
                    notify("warn", f"Held back '{c.title}': {'; '.join(r['problems'])[:300]}")
            continue
        for aid, plat in todo:
            with session_scope() as s:
                c, a = s.get(Clip, cid), s.get(PlatformAccount, aid)
                try:
                    posting.enqueue(s, c, a, igc.default_caption(c, s.get(Campaign, c.campaign_id), plat), "autopilot")
                    n += 1
                    log(f"  autopilot queued '{c.title[:50]}' for {plat}")
                except ValueError as e:
                    log(f"  autopilot can't queue '{c.title[:50]}' for {plat}: {e}")
    return n


def status(s: Session) -> dict:
    """For the dashboard: what's switched on and what is still missing."""
    from . import cr_submit
    cfg = settings(s)
    need = s.get(SystemFlag, cr_submit.NEEDS_LOGIN)
    accts = {p: [a.handle for a in s.scalars(select(PlatformAccount).where(PlatformAccount.platform == p))
                 if (cr := s.get(OAuthCredential, a.id)) and not cr.revoked_at and a.external_id] for p in igc.POSTABLE}
    return {**cfg, "ai_key": bool(reviewer.api_key(s)), "accounts": accts,
            "cr_signed_in": vault.has(s, "cr_session") and not need, "cr_problem": need.value.get("why") if need else None,
            "campaign_list": [{"id": str(c.id), "title": c.title, "cautions": (c.rules_json or {}).get("autopilot_cautions") or []}
                              for c in s.scalars(select(Campaign).where(Campaign.state == "ACTIVE"))]}
