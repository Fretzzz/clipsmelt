"""Delete a clip's video files once it is posted everywhere it's going and every post is submitted (DELETE_POSTED_CLIPS).

The small picture and the clip's history stay. On Windows the files go to the Recycle Bin, so a mistake can be undone.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import audit, autopilot
from . import instagram_connect as igc
from .config import get_settings
from .db import session_scope
from .models import Campaign, Clip, OAuthCredential, PlatformAccount, Post, Submission, utcnow
from .storage import storage

KEEP = "thumb.jpg"
_told: set = set()                       # clips whose files couldn't be deleted: say so once, keep trying


def is_done(s: Session, clip: Clip) -> bool:
    """Nothing will need this clip's video again."""
    posts = s.scalars(select(Post).where(Post.clip_id == clip.id, Post.mode != "dry_run", Post.status != "CANCELLED")).all()
    if not posts or any(p.status != "PUBLISHED" for p in posts):
        return False
    subs = {x.post_id: x.status for x in s.scalars(select(Submission).where(Submission.post_id.in_([p.id for p in posts]))).all()}
    if any(subs.get(p.id, "PENDING") == "PENDING" for p in posts):
        return False
    cfg = autopilot.settings(s)
    if not (cfg["on"] and str(clip.campaign_id) in cfg["campaigns"]):
        return True
    # Autopilot still sends it to every connected platform it hasn't tried, a paused account included
    camp = s.get(Campaign, clip.campaign_id)
    tried = set(s.scalars(select(Post.platform).where(Post.clip_id == clip.id, Post.mode != "dry_run")).all())
    for a in s.scalars(select(PlatformAccount).where(PlatformAccount.platform.in_(igc.POSTABLE))).all():
        cred = s.get(OAuthCredential, a.id)
        if cred and not cred.revoked_at and a.platform in (camp.platforms or []) and a.platform not in tried:
            return False
    return True


def run_once(log=print) -> int:
    if not get_settings().delete_posted_clips:
        return 0
    with session_scope() as s:
        ids = [c.id for c in s.scalars(select(Clip).where(Clip.id.in_(select(Post.clip_id).where(Post.status == "PUBLISHED")))).all()
               if not (c.qa_report or {}).get("files_deleted") and is_done(s, c)]
    n = 0
    for cid in ids:
        folder = storage().path(f"clips/{cid}")
        try:
            old = [p for p in folder.iterdir() if p.name != KEEP] if folder.is_dir() else []
            if old:
                _delete(old)
            left = [p.name for p in old if p.exists()]
            if left:
                raise OSError(f"still there: {', '.join(left)}")
        except (OSError, subprocess.SubprocessError) as e:
            if cid not in _told:
                _told.add(cid)
                log(f"  couldn't delete the files of clip {str(cid)[:8]}, trying again later: {e}")
            continue
        with session_scope() as s:
            c = s.get(Clip, cid)
            c.qa_report = {**(c.qa_report or {}), "files_deleted": utcnow().isoformat()}      # new dict: marks the column dirty
            audit.log(s, "system", "clip", cid, "clip.files_deleted")
            log(f"  posted and submitted, video files deleted: '{(c.title or '')[:50]}'")
        n += 1
    return n


def _delete(paths: list[Path]) -> None:
    if os.name != "nt":
        for p in paths:
            shutil.rmtree(p) if p.is_dir() else p.unlink()
        return
    script = ("$ErrorActionPreference='Stop'; Add-Type -AssemblyName Microsoft.VisualBasic; "
              "$fs=[Microsoft.VisualBasic.FileIO.FileSystem]; "
              "foreach($p in $env:CLIPSMELT_DELETE -split '\\|'){ "
              "if(Test-Path -LiteralPath $p -PathType Container){$fs::DeleteDirectory($p,'OnlyErrorDialogs','SendToRecycleBin')}"
              "else{$fs::DeleteFile($p,'OnlyErrorDialogs','SendToRecycleBin')} }")
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True, timeout=120,
                       env={**os.environ, "CLIPSMELT_DELETE": "|".join(str(p) for p in paths)})      # | can't be in a Windows path
    if r.returncode:
        raise OSError((r.stderr or "the Recycle Bin refused").strip()[:300])
