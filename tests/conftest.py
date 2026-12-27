from __future__ import annotations

import shutil
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "examples" / "fixture" / "source.mp4"


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "var"))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{(tmp_path / 'test.db').as_posix()}")
    monkeypatch.setenv("AUTONOMY_LEVEL", "L1")
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setenv("LIVE_PLATFORMS", "")          # the real .env may turn Instagram live
    monkeypatch.setenv("PEAK_HOURS", "")
    monkeypatch.setenv("WAKING_HOURS", "0-24")
    monkeypatch.setenv("AUDIENCE_HOURS_UTC", "")      # tests must not depend on the time of day
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setenv("CLIPAGENT_KEK", "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=")
    monkeypatch.setenv("CLIPAGENT_FINISH_INLINE", "0")
    from clipagent.media import bold_edit
    monkeypatch.setattr(bold_edit, "SKILL_DIR", tmp_path / "no-video-edit-skill")   # tests never need HyperFrames
    from clipagent import config, db
    config.reset_settings_cache()
    db.init_engine()
    yield
    config.reset_settings_cache()


def set_level(monkeypatch, level: str, dry_run: bool = True):
    from clipagent import config
    monkeypatch.setenv("AUTONOMY_LEVEL", level)
    monkeypatch.setenv("DRY_RUN", "true" if dry_run else "false")
    config.reset_settings_cache()


@pytest.fixture
def session():
    from clipagent.db import session_scope
    with session_scope() as s:
        yield s


def make_campaign(s, **over):
    from clipagent import campaigns
    raw = {
        "external_id": over.pop("external_id", "c-1"), "url": "https://example.test/c1", "title": "Test campaign",
        "brand": "B", "niche": "productivity", "cpm_usd": 1.5, "budget_remaining_usd": 3000,
        "burn_usd_per_day": 200, "creators_count": 100, "platforms": ["youtube", "tiktok"],
        "min_len_s": 15, "max_len_s": 60, "language": "en",
        "rules": {"required_hashtags": ["brand"], "banned_topics": ["crypto"]},
        "sources": [{"location": str(FIXTURE), "permission_basis": "open_license",
                     "permission_evidence": "self-made test footage"}],
    }
    raw.update(over)
    c, _ = campaigns.upsert(s, raw)
    s.flush()
    return c


def make_active_account(s, platform="youtube", handle="me", health=95, history=True):
    from clipagent import accounts
    from clipagent.models import AccountHealthSnapshot, OnboardingTask
    a = accounts.add_account(s, platform, handle, ["productivity"], has_posting_history=history)
    for t in s.query(OnboardingTask).filter_by(account_id=a.id, phase="SETUP"):
        from clipagent.models import utcnow
        t.done_at = utcnow()
    a.cr_linked_verified = True
    a.onboarding_started_on = date.today() - timedelta(days=40)
    s.add(AccountHealthSnapshot(account_id=a.id, score=health, components={}, flags=[]))
    s.flush()
    accounts.advance_onboarding(s, a)
    s.flush()
    return a


def make_clip(s, camp, state="AWAITING_APPROVAL", caption="Title #brand", fingerprint=None):
    """A clip row without rendering, for policy/scheduler tests."""
    from clipagent.models import Clip, ClipCandidate, SourceAsset, utcnow
    asset = SourceAsset(campaign_id=camp.id, origin_url=f"file://{FIXTURE}", permission_basis="open_license",
                        permission_evidence="self-made", ingested_at=utcnow(), storage_key="x.mp4")
    s.add(asset)
    s.flush()
    cand = ClipCandidate(asset_id=asset.id, start_s=0, end_s=30, scores={"total": 0.5, "risk_flags": []})
    s.add(cand)
    s.flush()
    clip = Clip(campaign_id=camp.id, candidate_id=cand.id, state=state, caption_text=caption,
                title="Title", duration_s=30, fingerprint=fingerprint, render_key="clips/x/clip.mp4")
    s.add(clip)
    s.flush()
    return clip


def activate(s, camp):
    from clipagent import campaigns
    campaigns.qualify(s, camp)
    campaigns.accept_terms(s, camp)
    s.flush()
