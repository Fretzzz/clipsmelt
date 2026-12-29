from datetime import datetime, timedelta, timezone

import pytest
from clipagent import instagram_connect as igc
from clipagent import posting
from clipagent.db import session_scope
from clipagent.models import Clip, Post, utcnow
from clipagent.publishers.base import Preflight, PostRef
from clipagent.publishers.instagram import InstagramPublisher
from clipagent.retry import PermanentInput, Transient

from .conftest import make_clip
from .test_instagram import _ready


@pytest.fixture
def q(session, monkeypatch):
    """One approved clip in the queue, Instagram faked, alerts captured."""
    camp, acct, clip = _ready(session, monkeypatch)
    monkeypatch.setattr(InstagramPublisher, "preflight", lambda self, s, req: Preflight(True))
    sent, alerts, live = [], [], []

    def publish(self, s, req):
        sent.append(str(req.clip.id))
        return PostRef("instagram", f"m{len(sent)}", f"https://www.instagram.com/reel/{len(sent)}/", "live")
    monkeypatch.setattr(InstagramPublisher, "publish", publish)
    monkeypatch.setattr(posting, "notify", lambda lvl, msg, link=None: alerts.append((lvl, msg)))
    monkeypatch.setattr(igc, "_get", lambda url, **kw: {"data": live})
    cap = igc.default_caption(clip, camp)
    post = posting.enqueue(session, clip, acct, cap)
    session.commit()

    class Q:
        pass
    o = Q()
    o.camp, o.acct, o.clip, o.post, o.cap, o.sent, o.alerts, o.live = camp, acct, clip, post, cap, sent, alerts, live

    def state():
        with session_scope() as s:
            p = s.get(Post, post.id)
            return p.status, s.get(Clip, clip.id).state
    o.state = state
    return o


def _run(minutes=0):
    return posting.run_once(utcnow() + timedelta(minutes=minutes), log=lambda *_: None)


def _fail(monkeypatch, exc, sent):
    def f(self, s, req):
        sent.append(str(req.clip.id))
        raise exc
    monkeypatch.setattr(InstagramPublisher, "publish", f)


def test_queued_clip_posts_by_itself_once(q):
    assert _run() == 1 and q.state() == ("PUBLISHED", "PUBLISHED")
    assert _run(500) == 0 and len(q.sent) == 1
    assert "Submit it in Content Rewards" in q.alerts[0][1]


def test_a_clip_that_cannot_be_submitted_is_not_posted(session, q):
    q.camp.url = "https://contentrewards.com/c/campaigns/x"
    session.commit()
    go = lambda why: posting.run_once(utcnow(), log=lambda *_: None, blocked=lambda url: why)
    assert go("a new notice") == 0 and q.state()[0] == "QUEUED" and not q.sent
    assert go(None) == 1 and q.state()[0] == "PUBLISHED"


def test_queue_waits_for_gap_and_daily_limit(session, q):
    other = make_clip(session, q.camp, state="PUBLISHED", caption="x")
    session.add(Post(clip_id=other.id, account_id=q.acct.id, platform="instagram", mode="direct", status="PUBLISHED",
                     idempotency_key="k1", published_at=utcnow() - timedelta(minutes=30)))
    session.commit()
    assert _run() == 0 and q.state()[0] == "QUEUED"
    assert _run(61) == 1
    now = utcnow()
    assert posting.next_time([now - timedelta(hours=h) for h in (20, 10, 5)], 3, now) == now + timedelta(hours=4)
    assert posting.next_time([], 0, now) is None


def test_two_clips_keep_order_and_spacing(session, q):
    b = make_clip(session, q.camp, state="READY_MANUAL", caption="")
    from clipagent.models import Approval
    session.add(Approval(entity_type="clip", entity_id=b.id, kind="CLIP", decision="approved", decided_at=utcnow()))
    b.fingerprint = "ffff0000ffff0000"
    session.flush()
    posting.enqueue(session, b, q.acct, q.cap)
    session.commit()
    v = posting.view(session)
    assert [x["clip_id"] for x in v] == [str(q.clip.id), str(b.id)] and v[0]["eta"] < v[1]["eta"]
    assert _run() == 1 and q.sent == [str(q.clip.id)]


def test_queue_is_in_time_order_across_time_zones(session, q, monkeypatch):
    """Peak hours come back on New York's clock, other times in UTC: the earlier moment still comes first."""
    from clipagent.models import Approval
    b = make_clip(session, q.camp, state="READY_MANUAL", caption="")
    session.add(Approval(entity_type="clip", entity_id=b.id, kind="CLIP", decision="approved", decided_at=utcnow()))
    b.fingerprint = "ffff0000ffff0000"
    session.flush()
    posting.enqueue(session, b, q.acct, q.cap)
    session.commit()
    ny = timezone(timedelta(hours=-5))
    moments = iter([datetime(2026, 12, 28, 17, 0, tzinfo=ny), datetime(2026, 12, 28, 21, 0, tzinfo=timezone.utc)])
    monkeypatch.setattr(posting, "good_time", lambda *a: next(moments))
    assert [v["eta"] for v in posting.view(session)] == ["2026-12-28T21:00:00+00:00", "2026-12-28T22:00:00+00:00"]


def test_lost_connection_is_checked_before_retrying(q, monkeypatch):
    _fail(monkeypatch, Transient("Server disconnected"), q.sent)
    _run()
    assert q.state() == ("CHECKING", "READY_MANUAL")
    assert _run(5) == 0 and len(q.sent) == 1                      # too early to know
    q.live.append({"id": "m9", "caption": q.cap + "\n", "permalink": "https://www.instagram.com/reel/x/",
                   "timestamp": utcnow().strftime("%Y-%m-%dT%H:%M:%S+0000")})
    _run(11)
    assert q.state() == ("PUBLISHED", "PUBLISHED") and len(q.sent) == 1   # it had gone out: never sent twice


def test_temporary_failure_retries_then_gives_up(q, monkeypatch):
    _fail(monkeypatch, Transient("server error 503"), q.sent)
    for i in range(12):
        _run(11 * i)
    assert q.state() == ("FAILED", "READY_MANUAL") and len(q.sent) == posting.MAX_TRIES
    assert q.alerts[-1][0] == "error"


def test_permanent_failure_and_unreachable_check(q, monkeypatch):
    _fail(monkeypatch, PermanentInput("video too short"), q.sent)
    _run()
    assert q.state() == ("FAILED", "READY_MANUAL")
    assert _run(60) == 0 and len(q.sent) == 1


def test_unknown_outcome_sends_nothing_while_instagram_is_unreachable(q, monkeypatch):
    _fail(monkeypatch, Transient("timeout"), q.sent)
    _run()

    def down(url, **kw):
        raise ValueError("no answer")
    monkeypatch.setattr(igc, "_get", down)
    for i in (11, 30, 60):
        _run(i)
    assert q.state()[0] == "CHECKING" and len(q.sent) == 1
    assert sum("Can't check" in m for _, m in q.alerts) == 1      # one alert, not one per pass


def test_crash_mid_post_is_recovered(session, q):
    from clipagent.transitions import transition
    q.post.status, q.post.attempts, q.post.scheduled_for = "PUBLISHING", 1, utcnow()
    transition(session, q.clip, "PUBLISHING", "test")
    session.commit()
    assert _run(5) == 0 and q.state()[0] == "PUBLISHING"           # may still be running
    assert _run(25) == 1 and len(q.sent) == 1                      # looked, not there, sent


def test_pause_and_rule_changes_hold_the_queue(session, q):
    from clipagent.policy import set_halt
    set_halt(session, True); session.commit()
    assert _run() == 0
    set_halt(session, False)
    q.camp.state = "PAUSED"; session.commit()
    assert _run() == 0 and q.state() == ("BLOCKED", "READY_MANUAL")
    assert "Took" in q.alerts[-1][1]


def test_remove_from_queue(session, q):
    posting.remove(session, q.post); session.commit()
    assert _run() == 0
    with pytest.raises(ValueError):
        posting.remove(session, q.post)


def test_backup_is_a_readable_copy(session, q):
    import sqlite3
    from clipagent import backup
    out = backup.backup_if_due(log=lambda *_: None)
    con = sqlite3.connect(out)
    assert con.execute("select count(*) from posts").fetchone()[0] == 1
    con.close()
    assert backup.backup_if_due(log=lambda *_: None) is None


def test_dashboard_sign_in(monkeypatch):
    from clipagent.api import app as web
    from fastapi.testclient import TestClient
    monkeypatch.setattr(web, "TOKEN", "a-long-test-only-password")
    web._misses.clear()
    c = TestClient(web.app, follow_redirects=False)
    h = {"X-Requested-With": "clipagent"}
    assert c.get("/healthz").json() == {"ok": True}
    assert c.get("/api/overview").status_code == 401
    assert c.get("/?token=a-long-test-only-password").status_code == 401   # never through the address bar
    assert c.get("/", headers={"accept": "text/html"}).headers["location"] == "/login"
    assert c.post("/login", json={"password": "wrong"}, headers=h).status_code == 401
    assert c.post("/login", json={"password": "a-long-test-only-password"}, headers=h).status_code == 200
    assert c.get("/api/queue").json()["items"] == []
    for _ in range(12):
        r = c.post("/login", json={"password": "wrong"}, headers=h)
    assert r.status_code == 429
    web._misses.clear()
