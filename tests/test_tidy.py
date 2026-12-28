"""A clip's video files go only when it is posted everywhere it's going and every post is submitted."""
import pytest

from clipagent import autopilot, tidy
from clipagent.api.app import _row_clip
from clipagent.config import reset_settings_cache
from clipagent.models import Clip, Post
from clipagent.storage import storage

from .test_posting_queue import q  # noqa: F401
from .test_poweroff import _posted


@pytest.fixture
def files(q, session, monkeypatch):  # noqa: F811
    monkeypatch.setenv("DELETE_POSTED_CLIPS", "true")
    reset_settings_cache()
    monkeypatch.setattr(tidy, "_delete", lambda paths: [__import__("shutil").rmtree(p) if p.is_dir() else p.unlink() for p in paths])
    d = storage().dir(f"clips/{q.clip.id}")
    (d / "youtube").mkdir(exist_ok=True)
    for name in ("final.mp4", "clip.mp4", "thumb.jpg", "youtube/final.mp4"):
        (d / name).write_bytes(b"x")
    clip = session.get(Clip, q.clip.id)
    clip.render_key = f"clips/{q.clip.id}/final.mp4"
    session.commit()
    yield d
    reset_settings_cache()


def _tidy():
    return tidy.run_once(log=lambda *_: None)


def test_deleted_once_posted_and_submitted(q, session, files):  # noqa: F811
    assert _tidy() == 0 and (files / "final.mp4").exists()                    # still in the queue
    _, sub = _posted(session, "PENDING")
    assert _tidy() == 0 and (files / "final.mp4").exists()                    # posted, not submitted
    sub.status = "SUBMITTED"; session.commit()
    assert _tidy() == 1 and [p.name for p in files.iterdir()] == ["thumb.jpg"]
    assert _tidy() == 0                                                       # only once
    session.expire_all()
    row = _row_clip(session, session.get(Clip, q.clip.id))
    assert row["video"] is None and row["thumb"]


@pytest.mark.parametrize("status", ["QUEUED", "CHECKING", "RETRY", "FAILED", "BLOCKED"])
def test_kept_while_another_post_is_open(q, session, files, status):  # noqa: F811
    p, _ = _posted(session)
    session.add(Post(clip_id=p.clip_id, account_id=p.account_id, platform="youtube", mode="direct", status=status,
                     idempotency_key="second"))
    session.commit()
    assert _tidy() == 0 and (files / "youtube" / "final.mp4").exists()


def test_kept_while_autopilot_still_owes_a_platform(q, session, files, monkeypatch):  # noqa: F811
    p, _ = _posted(session)
    cfg = {"on": True, "campaigns": [str(q.camp.id)], "submit": True}
    monkeypatch.setattr(autopilot, "settings", lambda s: cfg)
    acct = session.get(type(q.acct), p.account_id)
    was = p.platform
    p.platform = "youtube"; session.commit()                                  # only YouTube so far, Instagram is connected
    assert acct.platform == "instagram" and _tidy() == 0
    p.platform = was; session.commit()
    assert _tidy() == 1


def test_off_by_default_and_a_locked_file_is_tried_again(q, session, files, monkeypatch):  # noqa: F811
    _posted(session)
    monkeypatch.setenv("DELETE_POSTED_CLIPS", ""); reset_settings_cache()
    assert _tidy() == 0
    monkeypatch.setenv("DELETE_POSTED_CLIPS", "true"); reset_settings_cache()
    real, said = tidy._delete, []

    def locked(paths):
        raise OSError("in use")
    monkeypatch.setattr(tidy, "_delete", locked)
    assert tidy.run_once(log=said.append) == 0 and tidy.run_once(log=said.append) == 0 and len(said) == 1
    monkeypatch.setattr(tidy, "_delete", real)
    assert _tidy() == 1
