"""Turn the PC off when the night's last post is up and submitted (`agent poster --power-off`).

Only at night (NIGHT, your local time) and after this poster has posted something, so switching the PC on during the day never turns it straight off again.
Anything unfinished or failed keeps it on. You get five minutes to press Cancel.
"""
from __future__ import annotations

import os
import subprocess
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import session_scope
from .models import Clip, Post, Submission, utcnow

NEXT_SOON = timedelta(hours=3)       # a post due sooner than this belongs to the same night
TONIGHT = timedelta(hours=12)
NIGHT = (23, 7)                      # posts may go out at any hour, but the PC only turns off between these, local time
WARN_S = 300
BUSY = ("CLAIMED", "PUBLISHING", "CHECKING", "RETRY")


class PowerOff:
    def __init__(self, now: datetime | None = None):
        self.since = now or utcnow()
        self.failed: dict = {}                 # post id -> when it was first seen as failed; None = before we started
        self.first = True

    def waiting_for(self, s: Session, now: datetime) -> str | None:
        """Why the PC has to stay on, or None when the night is over."""
        from .posting import view
        for pid in s.scalars(select(Post.id).where(Post.status.in_(("FAILED", "BLOCKED")), Post.mode != "dry_run")).all():
            self.failed.setdefault(pid, None if self.first else now)
        self.first = False
        if not _night(now):
            return "it's still daytime"
        since = max(self.since, now - TONIGHT)
        done = s.scalars(select(Post).where(Post.status == "PUBLISHED", Post.mode != "dry_run", Post.published_at >= since)).all()
        if not done:
            return "nothing has been posted yet"
        if any(t and t >= since for t in self.failed.values()):
            return "a post failed"
        if s.scalars(select(Post.id).where(Post.status.in_(BUSY), Post.mode != "dry_run")).first():
            return "a post is on its way"
        subs = {x.post_id: x.status for x in s.scalars(select(Submission).where(Submission.post_id.in_([p.id for p in done]))).all()}
        if any(subs.get(p.id, "PENDING") == "PENDING" for p in done):
            return "a post isn't submitted yet"
        if s.scalars(select(Clip.id).where(Clip.state.in_(("RENDERING", "FINISHING")))).first():
            return "a clip is still being edited"
        etas = [datetime.fromisoformat(q["eta"]) for q in view(s, now) if q["eta"]]
        if etas and min(etas) - now < NEXT_SOON:
            return "another post is due soon"
        return None

    def step(self, now: datetime | None = None, log=print) -> bool:
        now = now or utcnow()
        with session_scope() as s:
            if self.waiting_for(s, now):
                return False
        self.since = now                       # ask once a night, whatever the answer
        if not _ask():
            log("poster: the PC stays on, you pressed Cancel")
            return False
        log("poster: the night's posts are up and submitted, turning the PC off")
        _shutdown()
        return True


def check_supported() -> None:
    if os.name != "nt":
        raise RuntimeError("turning the PC off is only built for Windows")


def _night(now: datetime) -> bool:
    h = now.astimezone().hour
    return h >= NIGHT[0] or h < NIGHT[1]


def _ask() -> bool:
    text = f"Tonight''s posts are up and submitted. The PC turns off in {WARN_S // 60} minutes. Press Cancel to keep it on."
    r = subprocess.run(["powershell", "-NoProfile", "-Command",
                        f"(New-Object -ComObject WScript.Shell).Popup('{text}', {WARN_S}, 'ClipSmelt', {1 + 48 + 4096})"],
                       capture_output=True, text=True)
    return r.stdout.strip() in ("1", "-1")     # OK, or nobody answered


def _shutdown() -> None:
    subprocess.run(["shutdown", "/s", "/t", "0"], check=True)      # not forced: unsaved work can still stop it
