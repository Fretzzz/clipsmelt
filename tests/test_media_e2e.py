"""End to end on real media: ingest -> transcribe -> analyze -> render -> QA (plan §12.1
media golden tests + integration). Uses the self-made fixture and whisper 'tiny' for speed."""
import shutil

import pytest

from .conftest import FIXTURE, activate, make_active_account, make_campaign

pytestmark = pytest.mark.skipif(not (FIXTURE.exists() and shutil.which("ffmpeg")),
                                reason="needs ffmpeg and examples/fixture/source.mp4 (scripts/make_fixture.py)")


def test_full_tick_produces_reviewable_clips(monkeypatch):
    monkeypatch.setenv("WHISPER_MODEL", "tiny")
    monkeypatch.setenv("RENDER_PRESET", "veryfast")
    from clipagent import config
    config.reset_settings_cache()
    from clipagent.db import session_scope
    from clipagent.media import ffmpeg as ff
    from clipagent.models import Approval, Clip, SourceAsset
    from clipagent.orchestrator import tick
    from clipagent.storage import storage

    with session_scope() as s:
        make_active_account(s, "youtube", "me")
        camp = make_campaign(s, rules={"required_hashtags": ["brand"], "banned_topics": ["gambling"],
                                       "required_on_screen_text": ["Demo overlay"]})
        activate(s, camp)

    logs = []
    tick(log=logs.append)

    with session_scope() as s:
        asset = s.query(SourceAsset).one()
        assert asset.sha256 and asset.analyzed_at and asset.language == "en"
        clips = s.query(Clip).all()
        assert clips, "\n".join(map(str, logs))
        waiting = [c for c in clips if c.state == "AWAITING_APPROVAL"]
        assert waiting, [(c.state, c.qa_report) for c in clips]
        for c in waiting:
            p = ff.probe(storage().path(c.render_key))
            assert (p.width, p.height) == (1080, 1920)
            assert 15 - 0.5 <= p.duration <= 60 + 0.5
            assert p.has_audio and p.vcodec == "h264" and p.acodec == "aac"
            li = c.qa_report["measurements"]["loudness"]["integrated"]
            assert abs(li - (-14)) <= 2
            assert "#brand" in c.caption_text
            ass = (storage().path(c.render_key).parent / "captions.ass").read_text(encoding="utf-8")
            assert "Demo overlay" in ass
            assert s.query(Approval).filter_by(entity_id=c.id, kind="CLIP", decided_at=None).count() == 1
        fps = [c.fingerprint for c in waiting]
        assert all(fps) and len(set(fps)) == len(fps)
