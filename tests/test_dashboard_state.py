"""The dashboard loads everything in one request, and is told when nothing changed."""
from fastapi.testclient import TestClient


def test_whole_state_in_one_request(session):
    from clipagent.api import app as web
    session.commit()
    c = TestClient(web.app)
    first = c.get("/api/state").json()
    assert {"overview", "clips", "campaigns", "accounts", "posts", "subs", "incidents", "events", "found", "ig", "line", "yt", "auto"} <= set(first)
    assert first["clips"] == c.get("/api/clips").json() and first["subs"] == c.get("/api/submissions").json()
    assert c.get("/api/state", params={"have": first["v"]}).json() == {"v": first["v"]}
    c.post("/api/halt", json={"on": True, "reason": "test"}, headers={"X-Requested-With": "clipagent"})
    assert c.get("/api/state", params={"have": first["v"]}).json()["overview"]["settings"]["halt"] is True
