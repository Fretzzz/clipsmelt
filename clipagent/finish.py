"""Finishing edit after approval: the video-edit skill's bold look (see media/bold_edit.py).

AWAITING_APPROVAL --approve--> FINISHING --finished--> READY_MANUAL (L1, operator posts by hand)
                                          --finished--> AWAITING_APPROVAL again (L2+: the finished file is what
                                                         gets posted automatically, so it needs its own preview)
A failed finishing edit falls back to the approved preview (L1) or back to the inbox (L2+); it never blocks.

A render takes minutes, so the database is touched only before and after it, never during.
The claim (qa_report.finish.status == "running" + started_at) keeps the dashboard thread and the
worker tick from finishing the same clip twice.
"""
from __future__ import annotations

import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from . import audit
from .config import get_settings
from .db import session_scope
from .media import bold_edit as be
from .media import cold_open
from .media import ffmpeg as ff
from .media import render as rd
from .media import tighten
from .media import reframe as rf_mod
from .models import Campaign, Clip, ClipCandidate, Post, SourceAsset
from .policy import is_halted
from .storage import storage
from .transitions import transition

STALE = timedelta(minutes=40)
_lock = threading.Lock()


def look_for(rules: dict) -> str:
    """Campaign key "look": "bold" (default) or "none". No skill installed -> "none"."""
    look = (rules or {}).get("look", "bold")
    return look if look == "bold" and be.skill_ready() else "none"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _finish_info(clip: Clip) -> dict:
    return dict((clip.qa_report or {}).get("finish") or {})


def _set_finish(clip: Clip, **kw) -> None:
    qa = dict(clip.qa_report or {})
    qa["finish"] = {**(qa.get("finish") or {}), **kw}
    clip.qa_report = qa                      # new dict so the JSON column is marked dirty


def is_finished(clip: Clip) -> bool:
    return _finish_info(clip).get("status") == "done"


def _after(s, clip: Clip, actor: str, ok: bool, reason: str) -> str:
    if get_settings().level_at_least("L2"):
        target = "AWAITING_APPROVAL"
        if ok:
            audit.request_approval(s, "clip", clip.id, "CLIP")
    else:
        target = "READY_MANUAL"
    transition(s, clip, target, actor, reason=reason)
    return target


def claim(clip_id: uuid.UUID) -> dict | None:
    """Mark the clip as being finished and return what the render needs (or None)."""
    with session_scope() as s:
        if is_halted(s):
            return None
        clip = s.get(Clip, clip_id)
        if not clip or clip.state != "FINISHING":
            return None
        info = _finish_info(clip)
        if info.get("status") == "running":
            started = datetime.fromisoformat(info.get("started_at"))
            if _now() - started < STALE:
                return None
        cand = s.get(ClipCandidate, clip.candidate_id)
        asset = s.get(SourceAsset, cand.asset_id)
        camp = s.get(Campaign, clip.campaign_id)
        from .pipeline import clip_words, load_transcript
        t = load_transcript(s, asset, lambda *_: None)
        _set_finish(clip, status="running", started_at=_now().isoformat(), look="bold",
                    preview_key=info.get("preview_key") or clip.render_key)
        st = storage()
        return {"clip_id": clip.id, "src": st.path(asset.storage_key), "start": cand.start_s, "end": cand.end_s,
                "words": clip_words(cand, t, camp.rules_json), "max_len": float(camp.max_len_s or 60),
                "min_len": float(camp.min_len_s or 0),
                "teaser": (cand.scores or {}).get("teaser"),
                "rules": {**(camp.rules_json or {}), "_hook": clip.title or ""},
                "out_dir": st.dir(f"clips/{clip.id}")}


def render_job(job: dict, log=print) -> dict:
    """The slow part, no database: caption-free base -> HyperFrames bold edit -> final.mp4."""
    t0 = time.time()
    src, out_dir, rules = job["src"], job["out_dir"], job["rules"]
    pr = ff.probe(src)
    rf = rf_mod.for_rules(src, job["start"], job["end"], pr.width, pr.height, rules)   # same as the preview
    proj = out_dir / "finish"
    base = rd.render(src, job["start"], job["end"], job["words"], proj / "work", rf,
                     pr.width or 1920, pr.height or 1080, rules, pr.has_audio,
                     burn_captions=False, out_name="base.mp4")
    path, words, end = base.path, job["words"], job["end"]
    stacked = list(rf.segments or ([(0.0, end - job["start"])] if rf.mode == "stack" else []))
    teaser, cut_s = job.get("teaser"), 0.0
    if rules.get("cut_silence", True) and pr.has_audio:
        path, words, end, stacked, teaser, cut_s = tighten.apply(path, words, job["start"], end, job.get("min_len", 0) + .5, stacked, teaser)
    if rules.get("cold_open"):
        t = teaser
        t = cold_open.pick(path, end - job["start"]) if t is None else t
        path, words, end, cold = cold_open.apply(path, words, job["start"], end, job.get("max_len", 60), t)
        rules = {**rules, "_cold_open_s": cold}
        if cold:                                   # the same moments, on the new video's clock
            stacked = [(max(a, t) - t, min(b, t + cold) - t) for a, b in stacked if a < t + cold and b > t] \
                + [(a + cold, b + cold) for a, b in stacked]
    info = be.build_project(proj, path, words, job["start"], end, rules,
                            content=rd.content_rect(rf, pr.width or 1920, pr.height or 1080),
                            prefer_y=rd.OUT_H // 2 if rf.mode == "stack" else None,
                            stacked=stacked)
    final = out_dir / "final.mp4"
    be.render(proj, final, log=lambda *_: None)
    level(final)
    rd.thumbnail(final, out_dir / "thumb.jpg", at=min(1.5, info["duration"] / 2))
    return {"path": final, "secs": round(time.time() - t0), "punches": info["punches"], "cut_s": round(cut_s, 1)}


def level(video, tolerance: float = 1.0) -> float:
    """Bring a finished video back to the target loudness, picture untouched: the final step plays one-channel sound
    on both speakers, which makes it 3 dB louder, and added sounds can raise it too. Returns the change in dB."""
    now = ff.loudness(video).get("integrated")
    if now is None or now < -50 or abs(rd.TARGET_LUFS - now) <= tolerance:
        return 0.0
    gain = rd.TARGET_LUFS - now
    out = video.with_name(video.stem + "_level.mp4")
    ff.ffmpeg("-y", "-i", str(video), "-map", "0:v", "-map", "0:a", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
              "-af", f"volume={gain:.2f}dB" + (",alimiter=limit=0.79:attack=2:release=60:level=false" if gain > 0 else ""),
              "-movflags", "+faststart", str(out))
    out.replace(video)
    return gain


def complete(clip_id: uuid.UUID, result: dict | None, error: str | None, log=print) -> str | None:
    with session_scope() as s:
        clip = s.get(Clip, clip_id)
        if not clip or clip.state != "FINISHING":
            return None                       # operator discarded it meanwhile
        st = storage()
        if result:
            clip.render_key = st.key_for(result["path"])
            clip.duration_s = ff.probe(result["path"]).duration
            _set_finish(clip, status="done", key=clip.render_key, secs=result["secs"],
                        punches=result["punches"], cut_s=result.get("cut_s"), finished_at=_now().isoformat())
            target = _after(s, clip, "worker:finish", True, "final edit applied (bold look)")
            log(f"  finished {clip.id} in {result['secs']}s -> {target}")
        else:
            _set_finish(clip, status="failed", error=(error or "")[:500])
            clip.render_key = _finish_info(clip).get("preview_key") or clip.render_key
            audit.open_incident(s, "clip", clip.id, "transient", f"final edit failed, using the preview: {error}",
                                severity="warn", job={"step": "finish", "clip_id": str(clip.id)})
            target = _after(s, clip, "worker:finish", False, "final edit failed; preview kept")
            log(f"  finish failed for {clip.id}: {error}")
        return target


def finish_clip(clip_id: uuid.UUID, log=print) -> str | None:
    with _lock:                               # one HyperFrames render at a time in this process
        job = claim(clip_id)
        if not job:
            return None
        try:
            result = render_job(job, log)
        except Exception as e:  # noqa: BLE001
            return complete(clip_id, None, str(e), log)
        return complete(clip_id, result, None, log)


def again(s, clip: Clip, actor: str = "operator") -> None:
    """Redo the final edit, e.g. after the editing rules changed, or one that was cut off by a restart. Not once it's queued or posted."""
    if s.scalars(select(Post.id).where(Post.clip_id == clip.id, Post.mode != "dry_run", Post.status != "CANCELLED")).first():
        raise ValueError("this clip is in the posting queue or already posted")
    if clip.state == "READY_MANUAL":
        transition(s, clip, "FINISHING", actor, reason="final edit again")
    elif clip.state != "FINISHING":
        raise ValueError(f"clip is {clip.state.replace('_', ' ').lower()}, not approved yet")
    _set_finish(clip, status="waiting")


def pending(limit: int = 2) -> list[uuid.UUID]:
    with session_scope() as s:
        return list(s.scalars(select(Clip.id).where(Clip.state == "FINISHING").order_by(Clip.updated_at)
                              .limit(limit)).all())


def start_background_all() -> None:
    """After "Approve all": work through everything approved, one after the other."""
    def run():
        tried: set = set()
        while ids := [i for i in pending(limit=200) if i not in tried]:
            tried.add(ids[0])
            finish_clip(ids[0], log=lambda *_: None)
    threading.Thread(target=run, daemon=True, name="finish-all").start()


def start_background(clip_id: uuid.UUID) -> None:
    """Dashboard approvals: start right away instead of waiting for the next worker tick."""
    threading.Thread(target=finish_clip, args=(clip_id,), kwargs={"log": lambda *_: None},
                     daemon=True, name=f"finish-{clip_id}").start()
