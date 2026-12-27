from datetime import datetime, timedelta, timezone

from clipagent import campaigns, ranking
from clipagent.models import Approval

from .conftest import activate, make_active_account, make_campaign


def test_filtered_without_linked_account(session):
    c = make_campaign(session)
    reason = campaigns.qualify(session, c)
    assert c.state == "FILTERED_OUT" and "linked" in reason


def test_qualify_then_join_pending_then_active(session):
    make_active_account(session, "youtube")
    c = make_campaign(session)
    campaigns.qualify(session, c)
    assert c.state == "JOIN_PENDING" and c.score and c.score > 0
    assert session.query(Approval).filter_by(kind="TERMS", entity_id=c.id).count() == 1
    campaigns.accept_terms(session, c)
    assert c.state == "ACTIVE" and c.approved_rules_hash == c.rules_hash


def test_rule_change_pauses_and_asks(session):
    make_active_account(session, "youtube")
    c = make_campaign(session)
    activate(session, c)
    _, what = campaigns.upsert(session, {
        "external_id": "c-1", "title": "Test campaign", "platforms": ["youtube", "tiktok"], "cpm_usd": 1.5,
        "budget_remaining_usd": 3000, "burn_usd_per_day": 200, "language": "en",
        "rules": {"required_hashtags": ["brand", "newtag"], "banned_topics": ["crypto"]},
        "sources": c.rules_json["sources"]})
    assert what == "rules_changed" and c.state == "PAUSED"
    assert "rules" in campaigns.rule_diff(session, c)
    assert session.query(Approval).filter_by(kind="RULES_CHANGED").count() == 1
    campaigns.reapprove_rules(session, c)
    assert c.state == "ACTIVE"


def test_unchanged_refresh_is_noop(session):
    c = make_campaign(session)
    raw = {"external_id": "c-1", "url": "https://example.test/c1", "title": "Test campaign", "brand": "B",
           "niche": "productivity", "cpm_usd": 1.5, "budget_remaining_usd": 3000, "burn_usd_per_day": 200,
           "creators_count": 100, "platforms": ["youtube", "tiktok"], "min_len_s": 15, "max_len_s": 60,
           "language": "en", "rules": {"required_hashtags": ["brand"], "banned_topics": ["crypto"]},
           "sources": c.rules_json["sources"]}
    assert campaigns.upsert(session, raw)[1] == "unchanged"


def test_hard_filters(session):
    c = make_campaign(session)
    ctx = ranking.Ctx(linked_verified_platforms={"youtube"})
    assert ranking.score(c, ctx)[0] is not None
    c.budget_remaining_cents, c.burn_cents_per_day = 100, 100        # 1 day of runway
    assert "budget" in ranking.score(c, ctx)[1]
    c.budget_remaining_cents = 100_000
    c.deadline_at = datetime.now(timezone.utc) + timedelta(hours=3)
    assert "deadline" in ranking.score(c, ctx)[1]
    c.deadline_at = None
    c.rules_json = {**c.rules_json, "sources": [{"location": "x", "permission_basis": "open_license",
                                                 "permission_evidence": ""}]}
    assert "permission" in ranking.score(c, ctx)[1]


def test_crowding_and_runway_lower_the_score(session):
    c = make_campaign(session)
    ctx = ranking.Ctx(linked_verified_platforms={"youtube"})
    base = ranking.score(c, ctx)[0]
    c.creators_count = 3000
    assert ranking.score(c, ctx)[0] < base
