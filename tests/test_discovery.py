"""Look for campaigns: suggestions wait for the operator's yes or no."""
import pytest

from clipagent import discovery, orchestrator
from clipagent.models import Approval, Campaign

from .conftest import make_active_account

RAW = {"external_id": "abc-1", "url": "https://contentrewards.com/c/campaigns/abc-1", "title": "Game Trailer Clips",
       "brand": "Studio", "niche": "gaming", "cpm_usd": 1.5, "budget_total_usd": 10000, "budget_remaining_usd": 8000,
       "creators_count": 50, "platforms": ["youtube"],
       "discovery": {"category": "Gaming", "paid_countries": "all", "footage": "provided"}}


@pytest.fixture
def found(session):
    make_active_account(session, "youtube", "me")
    (c, what), = discovery.import_suggestions(session, [RAW], "test")
    session.commit()
    return c


def test_suggestions_are_ranked_with_reasons(session, found):
    (x,) = discovery.suggestions(session)
    assert x["score"] >= 75 and not x["blockers"]
    assert any("every country" in p for p in x["pros"])


def test_tick_does_not_auto_qualify_suggestions(session, found):
    orchestrator.tick(log=lambda *_: None)
    session.expire_all()
    assert session.get(Campaign, found.id).state == "DISCOVERED"


def test_go_asks_to_join_in_cr(session, found):
    assert discovery.go(session, found) == "JOIN_PENDING"
    assert session.query(Approval).filter(Approval.entity_id == found.id, Approval.kind == "TERMS").count() == 1
    assert discovery.suggestions(session) == []


def test_skip_is_remembered_across_reimport(session, found):
    discovery.skip(session, found, "too crowded")
    discovery.import_suggestions(session, [RAW], "test again")
    assert discovery.suggestions(session) == []


def test_country_limited_campaign_is_capped(session):
    make_active_account(session, "youtube", "me")
    raw = {**RAW, "external_id": "us-only", "discovery": {**RAW["discovery"], "paid_countries": "the US only"}}
    (c, _), = discovery.import_suggestions(session, [raw], "test")
    x = next(s for s in discovery.suggestions(session) if s["id"] == str(c.id))
    assert x["score"] <= 65 and any("$0" in m for m in x["cons"])


def test_no_account_on_platform_blocks(session):
    make_active_account(session, "youtube", "me")
    raw = {**RAW, "external_id": "tt-only", "platforms": ["tiktok"]}
    discovery.import_suggestions(session, [raw], "test")
    x = next(s for s in discovery.suggestions(session) if s["title"] == RAW["title"])
    assert x["score"] == 0 and x["blockers"]


def test_pasted_link_must_be_https(session):
    with pytest.raises(ValueError):
        discovery.add_link(session, "contentrewards.com/c/campaigns/x")
    c = discovery.add_link(session, "https://contentrewards.com/c/campaigns/0b1c2d3e-1111-2222-3333-444455556666")
    assert c.external_id == "0b1c2d3e-1111-2222-3333-444455556666" and c.state == "DISCOVERED"
