"""Table-driven: the guard must deny what it must (plan §12.1 policy tests)."""
import pytest

from clipagent import policy
from clipagent.models import Approval, AccountHealthSnapshot, Post, utcnow

from .conftest import activate, make_active_account, make_campaign, make_clip, set_level


@pytest.fixture
def world(session, monkeypatch):
    set_level(monkeypatch, "L2", dry_run=True)
    acct = make_active_account(session, "youtube", "me")
    camp = make_campaign(session)
    activate(session, camp)
    clip = make_clip(session, camp)
    session.add(Approval(entity_type="clip", entity_id=clip.id, kind="CLIP", decision="approved",
                         decided_at=utcnow()))
    session.flush()
    return session, camp, acct, clip


def check(s, clip, acct, **kw):
    kw.setdefault("mode", "dry_run")
    return policy.check_publish(s, clip, acct, **kw)


def test_baseline_allows(world):
    s, camp, acct, clip = world
    d = check(s, clip, acct)
    assert d.ok, d


@pytest.mark.parametrize("mutate,needle", [
    (lambda s, c, a, k: policy.set_halt(s, True), "halted"),
    (lambda s, c, a, k: setattr(a, "cr_linked_verified", False), "not linked"),
    (lambda s, c, a, k: setattr(a, "is_public", False), "not public"),
    (lambda s, c, a, k: setattr(a, "state", "THROTTLED"), "not ACTIVE"),
    (lambda s, c, a, k: setattr(k, "caption_text", "no tags here"), "missing required"),
    (lambda s, c, a, k: setattr(c, "rules_hash", "different"), "rules changed"),
    (lambda s, c, a, k: setattr(k, "uses_synthetic_media", True), "synthetic media"),
    (lambda s, c, a, k: setattr(c, "platforms", ["tiktok"]), "does not accept"),
    (lambda s, c, a, k: s.add(AccountHealthSnapshot(account_id=a.id, score=60, components={}, flags=[])), "health 60"),
    (lambda s, c, a, k: setattr(a, "daily_cap", 0), "daily cap"),
])
def test_denials(world, mutate, needle):
    s, camp, acct, clip = world
    mutate(s, camp, acct, clip)
    s.flush()
    d = check(s, clip, acct)
    assert not d.ok
    assert needle in d.reason, d.reason


def test_unapproved_clip_denied(world):
    s, camp, acct, clip = world
    s.query(Approval).delete()
    assert "no operator approval" in check(s, clip, acct).reason


def test_l1_cannot_api_publish(world, monkeypatch):
    s, camp, acct, clip = world
    set_level(monkeypatch, "L1")
    assert "needs L2" in check(s, clip, acct).reason


def test_dry_run_blocks_real_modes(world):
    s, camp, acct, clip = world
    assert "DRY_RUN" in check(s, clip, acct, mode="direct").reason


def test_disclosure_required_but_unsupported(world):
    s, camp, acct, clip = world
    camp.disclosure_required = True
    assert "disclosure" in check(s, clip, acct, publisher_supports_disclosure=False).reason
    assert check(s, clip, acct, publisher_supports_disclosure=True).ok


def test_ai_allowed_null_means_not_allowed(world):
    s, camp, acct, clip = world
    clip.uses_synthetic_media = True
    camp.ai_allowed = None
    assert not check(s, clip, acct).ok
    camp.ai_allowed = True
    assert check(s, clip, acct).ok
    assert "AI label" in check(s, clip, acct, publisher_supports_ai_label=False).reason


def test_tiktok_needs_consent_and_draft(world, session):
    s, camp, acct, clip = world
    tt = make_active_account(s, "tiktok", "metok")
    assert "consent" in check(s, clip, tt).reason
    assert check(s, clip, tt, consent_recorded=True).ok


def test_duplicate_fingerprint_on_platform(world):
    s, camp, acct, clip = world
    clip.fingerprint = "ab" * 32
    other = make_clip(s, camp, state="PUBLISHED", fingerprint="ab" * 32)
    s.add(Post(clip_id=other.id, account_id=acct.id, platform="youtube", mode="manual", status="PUBLISHED",
               idempotency_key="other", published_at=utcnow()))
    s.flush()
    assert "identical clip" in check(s, clip, acct).reason


def test_ingest_guard(session):
    camp = make_campaign(session)
    camp.state = "ACTIVE"
    assert not policy.check_ingest(session, camp, None, "x").ok
    assert not policy.check_ingest(session, camp, "campaign_provided", "  ").ok
    assert policy.check_ingest(session, camp, "campaign_provided", "clause 4.2 of the brief").ok


def test_join_always_needs_human(session):
    camp = make_campaign(session)
    camp.state = "JOIN_PENDING"
    assert not policy.check_join(session, camp, human_confirmed=False).ok
    assert policy.check_join(session, camp, human_confirmed=True).ok
