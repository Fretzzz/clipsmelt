"""Pausing one account must stop only that account, and keep its queue."""
from clipagent import autopilot, posting
from clipagent.db import session_scope
from clipagent.models import Post
from clipagent.policy import on_hold, set_hold

from .test_autopilot import world  # noqa: F401  (fixture)
from .test_posting_queue import q  # noqa: F401  (fixture)


def test_held_account_posts_nothing_and_keeps_its_queue(session, q):
    set_hold(session, q.acct.id, True)
    session.commit()
    assert posting.run_once(log=lambda *_: None) == 0 and not q.sent
    with session_scope() as s:
        assert s.get(Post, q.post.id).status == "QUEUED"
        row = posting.view(s)[0]
        assert row["held"] and row["eta"] is None
        set_hold(s, q.acct.id, False)
    assert posting.run_once(log=lambda *_: None) == 1 and len(q.sent) == 1


def test_the_other_account_goes_on(session, world):
    set_hold(session, world["ig"].id, True)
    session.commit()
    assert on_hold(session, world["ig"].id) and not on_hold(session, world["yt"].id)
    assert [a.platform for a in autopilot.accounts_for(session, world["camp"])] == ["youtube"]
