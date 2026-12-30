"""The PC only turns off after the night's last post is up and submitted, and never right after it was switched on."""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from clipagent import posting, poweroff
from clipagent.models import Clip, Post, Submission, utcnow

from .test_posting_queue import _run, q  # noqa: F401


@pytest.fixture
def off(monkeypatch):
    calls = []
    monkeypatch.setattr(poweroff, "_ask", lambda: calls.append("ask") or True)
    monkeypatch.setattr(poweroff, "_shutdown", lambda: calls.append("off"))
    monkeypatch.setattr(poweroff, "_night", lambda now: True)
    return calls


def _posted(session, status="SUBMITTED"):
    assert _run() == 1
    session.expire_all()
    p = session.scalars(select(Post).where(Post.status == "PUBLISHED")).one()
    sub = session.scalars(select(Submission).where(Submission.post_id == p.id)).first()
    if sub is None:
        sub = Submission(post_id=p.id, campaign_id=session.get(Clip, p.clip_id).campaign_id)
        session.add(sub)
    sub.status = status
    session.commit()
    return p, sub


def test_off_once_after_the_last_post_is_submitted(q, session, off):  # noqa: F811
    w = poweroff.PowerOff(utcnow() - timedelta(minutes=1))
    assert not w.step(log=lambda *_: None) and off == []                      # still in the queue
    _, sub = _posted(session, "PENDING")
    assert not w.step(log=lambda *_: None) and off == []                      # posted, not submitted
    sub.status = "SUBMITTED"; session.commit()
    assert w.step(log=lambda *_: None) and off == ["ask", "off"]
    assert not w.step(log=lambda *_: None) and off == ["ask", "off"]          # only once


def test_switching_on_later_does_not_turn_it_off_again(q, session, off):  # noqa: F811
    _posted(session)
    assert not poweroff.PowerOff(utcnow() + timedelta(minutes=1)).step(log=lambda *_: None) and off == []


def test_cancel_keeps_it_on(q, session, off, monkeypatch):  # noqa: F811
    w = poweroff.PowerOff(utcnow() - timedelta(minutes=1))
    _posted(session)
    monkeypatch.setattr(poweroff, "_ask", lambda: False)
    assert not w.step(log=lambda *_: None) and not w.step(log=lambda *_: None) and off == []


@pytest.mark.parametrize("hours, turns_off", [(1.5, False), (21, True)])
def test_waits_for_the_next_post_of_the_same_night(q, session, off, monkeypatch, hours, turns_off):  # noqa: F811
    w = poweroff.PowerOff(utcnow() - timedelta(minutes=1))
    _posted(session)
    monkeypatch.setattr(posting, "view", lambda s, now=None: [{"eta": None}, {"eta": (utcnow() + timedelta(hours=hours)).isoformat()}])
    assert w.step(log=lambda *_: None) is turns_off


@pytest.mark.parametrize("what", ["busy", "failed", "editing"])
def test_unfinished_or_failed_keeps_it_on(q, session, off, what):  # noqa: F811
    w = poweroff.PowerOff(utcnow() - timedelta(minutes=1))
    w.step(log=lambda *_: None)
    p, _ = _posted(session)
    if what == "editing":
        session.get(Clip, p.clip_id).state = "FINISHING"
    else:
        session.add(Post(clip_id=p.clip_id, account_id=p.account_id, platform="youtube", mode="direct", idempotency_key="x",
                         status="CHECKING" if what == "busy" else "FAILED"))
    session.commit()
    assert not w.step(log=lambda *_: None) and off == []


def test_stays_on_in_the_daytime(q, session, off, monkeypatch):  # noqa: F811
    w = poweroff.PowerOff(utcnow() - timedelta(minutes=1))
    _posted(session)
    monkeypatch.setattr(poweroff, "_night", lambda now: False)
    assert not w.step(log=lambda *_: None) and off == []
    monkeypatch.setattr(poweroff, "_night", lambda now: True)
    assert w.step(log=lambda *_: None) and off == ["ask", "off"]              # the same posts still count at night


@pytest.mark.parametrize("hour, night", [(6, True), (7, False), (14, False), (22, False), (23, True)])
def test_night_is_local_time(hour, night):
    assert poweroff._night(datetime(2026, 12, 30, hour, 30).astimezone()) is night
