import subprocess

import pytest
from clipagent import instagram_connect as igc
from clipagent import posting, versions
from clipagent.db import session_scope
from clipagent.models import Clip, Post, utcnow
from clipagent.publishers.base import Preflight, PostRef
from clipagent.publishers.instagram import InstagramPublisher
from clipagent.storage import storage

from .test_instagram import _ready


def _video(key, size="1080x1920", secs=20):
    p = storage().path(key)
    p.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"color=c=gray:s={size}:r=5:d={secs}",
                    "-pix_fmt", "yuv420p", str(p)], check=True)
    return p


def test_only_that_platform_gets_the_new_cut(session, monkeypatch):
    camp, acct, clip = _ready(session, monkeypatch)
    old_key, old_title = clip.render_key, clip.title
    versions.put(session, clip, "instagram", _video("clips/x/new.mp4"), "He pulled a big one")
    session.commit()
    assert (clip.render_key, clip.title) == (old_key, old_title)
    assert versions.get(clip, "youtube")["key"] == old_key
    assert igc.default_caption(clip, camp, "instagram").startswith("He pulled a big one")
    assert igc.default_caption(clip, camp, "youtube").startswith(old_title or camp.title)

    sent = []
    monkeypatch.setattr(InstagramPublisher, "preflight", lambda self, s, req: Preflight(True))
    monkeypatch.setattr(InstagramPublisher, "publish", lambda self, s, req: sent.append((req.video.name, req.title))
                        or PostRef("instagram", "m1", "https://www.instagram.com/reel/1/", "live"))
    posting.enqueue(session, clip, acct, igc.default_caption(clip, camp))
    session.commit()
    posting.run_once(utcnow(), log=lambda *_: None)
    assert sent == [("new.mp4", "He pulled a big one")]
    with session_scope() as s, pytest.raises(ValueError, match="already has"):
        versions.put(s, s.get(Clip, clip.id), "instagram", storage().path("clips/x/new.mp4"), "Too late")


def test_a_missing_file_stops_the_post(session, monkeypatch):
    camp, acct, clip = _ready(session, monkeypatch)
    v = _video("clips/x/new.mp4")
    versions.put(session, clip, "instagram", v, "New")
    v.unlink()
    with pytest.raises(ValueError, match="missing"):
        posting.enqueue(session, clip, acct, igc.default_caption(clip, camp))
    assert not session.query(Post).count()


def test_wrong_shape_or_length_is_refused(session, monkeypatch):
    camp, acct, clip = _ready(session, monkeypatch)
    with pytest.raises(ValueError, match="1080x1920"):
        versions.put(session, clip, "instagram", _video("clips/x/a.mp4", "540x960"), "New")
    camp.max_len_s = 10
    with pytest.raises(ValueError, match="campaign takes"):
        versions.put(session, clip, "instagram", _video("clips/x/b.mp4"), "New")
