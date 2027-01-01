"""Approvals, rejections and replies from Content Rewards: recorded once, told once, never answered."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from clipagent import cr_watch
from clipagent.models import Approval, Post, Submission, SystemFlag, utcnow

from .conftest import make_active_account, make_campaign, make_clip


def item(vid, views="1079"):
    return {"campaignName": "Cards", "socialMediaPost": {"postUrl": f"https://www.youtube.com/watch?v={vid}", "views": views}}


def case(vid, reason):
    return {"grounds": "rejection", "appealableUntil": "2027-01-29T15:22:58.000Z", "capabilities": {"canAppeal": True},
            "decision": {"reason": reason}, "subject": {"clip": {"postUrl": f"https://www.youtube.com/watch?v={vid}"}}}


def thread(at, text, role="org"):
    return {"id": "t1", "campaignId": "c-1", "lastMessageAt": at, "lastMessageRole": role, "lastMessagePreview": text,
            "subject": {"campaignName": "Cards"}}


@pytest.fixture
def world(session, monkeypatch):
    camp = make_campaign(session, platforms=["youtube"])
    camp.state = "ACTIVE"
    acct = make_active_account(session, platform="youtube", handle="yt")
    clip = make_clip(session, camp, state="UNDER_REVIEW")
    post = Post(clip_id=clip.id, account_id=acct.id, platform="youtube", mode="direct", status="PUBLISHED", external_post_id="abc",
                url="https://www.youtube.com/shorts/abc", idempotency_key="abc", published_at=utcnow())
    session.add(post)
    session.flush()
    sub = Submission(post_id=post.id, campaign_id=camp.id, status="SUBMITTED", pack={})
    session.add(sub)
    session.commit()
    told, page = [], {"approved": [], "rejected": [], "cases": [], "threads": []}
    monkeypatch.setattr(cr_watch, "_toast", lambda *a: told.append(a))
    monkeypatch.setattr(cr_watch.vault, "has", lambda *a: True)
    monkeypatch.setattr(cr_watch.vault, "get", lambda *a: {})

    def look(hours=0, fetch=lambda state: page):
        n = cr_watch.run_once(utcnow() + timedelta(hours=hours), log=lambda *_: None, fetch=fetch)
        session.expire_all()
        return n
    return camp, clip, sub, page, told, look


def open_cards(session, kind):
    return session.scalars(select(Approval).where(Approval.kind == kind, Approval.decided_at.is_(None))).all()


def test_same_video_whatever_the_link():
    assert {cr_watch.video_key(u) for u in ("https://www.youtube.com/watch?v=abc", "https://youtube.com/shorts/abc?x=1",
                                            "https://www.instagram.com/reel/abc/")} == {"abc"}


def test_rejection_is_recorded_and_told_once_then_approved_after_all(session, world):
    _, clip, sub, page, told, look = world
    page["rejected"], page["cases"] = [item("abc"), item("not-ours")], [case("abc", "We need\ndemographics")]
    assert look() == 1
    assert sub.status == "REJECTED" and clip.state == "REJECTED" and sub.views_verified == 1079
    assert "We need demographics (you can appeal until 29 Jan)" in sub.rejection_reason and "We need demographics" in told[0][1]
    assert len(open_cards(session, "APPEAL")) == 1
    assert look() == 0                                       # once an hour at most
    assert look(2) == 0 and len(told) == 1                   # and never the same thing twice
    page["rejected"], page["cases"], page["approved"] = [], [], [item("abc", "2000")]
    assert look(4) == 1
    assert sub.status == "APPROVED" and clip.state == "EARNING" and not open_cards(session, "APPEAL")


def test_an_appeal_under_way_is_left_alone(session, world):
    _, _, sub, page, told, look = world
    sub.status = "APPEALED"
    session.commit()
    page["rejected"] = [item("abc")]
    assert look() == 0 and sub.status == "APPEALED" and not told


def test_reply_makes_one_card_that_goes_when_you_answer(session, world):
    _, _, _, page, told, look = world
    page["threads"] = [thread(None, None, role=None)]        # opened, nothing written yet
    assert look(-2) == 0 and not told
    page["threads"] = [thread("2027-01-01T04:00:00Z", "Send a recording")]
    assert look() == 1 and look(2) == 0
    assert "Send a recording" in open_cards(session, "REPLY")[0].summary
    page["threads"] = [thread("2027-01-01T05:00:00Z", "Still waiting")]
    assert look(4) == 1 and "Still waiting" in open_cards(session, "REPLY")[0].summary
    page["threads"] = [thread("2027-01-01T06:00:00Z", "here it is", role="creator")]
    assert look(6) == 0 and not open_cards(session, "REPLY") and len(told) == 2


def test_site_trouble_changes_nothing_and_is_told_once(session, world):
    _, _, sub, _, told, look = world

    def broken(state):
        raise RuntimeError("page changed")
    for i in range(cr_watch.TELL_AFTER + 2):
        assert look(i * 2, fetch=broken) == 0
    assert sub.status == "SUBMITTED" and len(told) == 1 and not session.get(SystemFlag, cr_watch.NEEDS_LOGIN)


def test_dashboard_buttons(session, world):
    from fastapi.testclient import TestClient
    from clipagent.api.app import app
    camp, clip, sub, page, _, look = world
    page["rejected"], page["threads"] = [item("abc")], [thread("2027-01-01T04:00:00Z", "Hi")]
    assert look() == 2
    with TestClient(app, headers={"X-Requested-With": "clipagent"}) as c:
        assert {a["kind"] for a in c.get("/api/overview").json()["needs_you"]} == {"APPEAL", "REPLY"}
        assert c.post(f"/api/campaigns/{camp.id}/reply-read").status_code == 200
        assert c.post(f"/api/submissions/{sub.id}/close").status_code == 200
        assert c.get("/api/overview").json()["needs_you"] == []
    session.expire_all()
    assert sub.status == "CLOSED" and clip.state == "CLOSED"
