"""One reminder per campaign, only when YouTube can show the countries."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from clipagent import analytics
from clipagent.models import Approval, Post, utcnow

from .conftest import make_active_account, make_campaign, make_clip


@pytest.fixture
def world(session, monkeypatch):
    camp = make_campaign(session, platforms=["youtube"])
    camp.state, camp.rules_json = "ACTIVE", {**camp.rules_json, "analytics_recording": True, "audience_requirement": "30%+ from the US"}
    acct = make_active_account(session, platform="youtube", handle="yt")
    views, said = {}, []

    class Fake:
        def metrics(self, s, a, ref):
            return {"views": views[ref.external_id]}
    monkeypatch.setattr(analytics, "_youtube", Fake)
    monkeypatch.setattr(analytics, "_toast", lambda *a: said.append(a))

    def post(name, n, hours):
        clip = make_clip(session, camp, state="UNDER_REVIEW")
        session.add(Post(clip_id=clip.id, account_id=acct.id, platform="youtube", mode="direct", status="PUBLISHED",
                         external_post_id=name, idempotency_key=name, published_at=utcnow() - timedelta(hours=hours)))
        session.commit()
        views[name] = n
    return camp, post, views, said


def _run(hours=0):
    return analytics.run_once(utcnow() + timedelta(hours=hours), log=lambda *_: None)


def test_waits_for_views_and_a_day_then_says_it_once(session, world):
    camp, post, views, said = world
    post("few", 23, 48)
    post("new", 900, 2)
    assert _run() == 0 and not said
    assert session.scalars(select(Post).where(Post.external_post_id == "few")).one().metrics["views"] == 23
    views["few"] = 328
    assert _run() == 0                                       # asks YouTube once an hour at most
    assert _run(2) == 1 and "328 views" in said[0][1] and "30%+ from the US" in said[0][1]
    assert _run(4) == 0 and len(said) == 1
    session.expire_all()
    analytics.recorded(session, camp)
    session.commit()
    assert session.scalars(select(Approval).where(Approval.kind == "ANALYTICS")).one().decision == "approved"
    assert _run(6) == 0 and len(said) == 1


def test_only_campaigns_that_want_a_recording(session, world):
    camp, post, _, said = world
    camp.rules_json = {**camp.rules_json, "analytics_recording": False}
    post("big", 5000, 48)
    assert _run() == 0 and not said


def test_dashboard_card_can_be_closed(session, world):
    from fastapi.testclient import TestClient
    from clipagent.api.app import app
    camp, post, _, _ = world
    post("big", 5000, 48)
    assert _run() == 1
    with TestClient(app) as c:
        assert [a["kind"] for a in c.get("/api/overview").json()["needs_you"]] == ["ANALYTICS"]
        assert c.post(f"/api/campaigns/{camp.id}/recorded", headers={"X-Requested-With": "clipagent"}).status_code == 200
        assert c.get("/api/overview").json()["needs_you"] == []
