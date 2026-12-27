"""Instagram: connect by token, caption + hashtags, and the dashboard's Post button (Instagram faked)."""
import pytest

from clipagent import config
from clipagent import instagram_connect as igc
from clipagent.models import Approval, Clip, Post, utcnow
from clipagent.publishers.base import PostRef, load_tokens

from .conftest import activate, make_active_account, make_campaign, make_clip

ACME_RULES = {"required_phrases": ["Acme Rips"], "platform_mentions": {"instagram": ["@acmerips"]},
              "caption_template": "{title} on Acme Rips", "hashtags": ["#acmerips", "packopening"]}


class FakeResp:
    def __init__(self, body, status=200):
        self._b, self.status_code, self.text = body, status, str(body)

    def json(self):
        return self._b


def fake_me(monkeypatch, body):
    monkeypatch.setattr(igc.httpx, "get", lambda url, params=None, timeout=None: FakeResp(body))


def test_connect_with_token_stores_it_sealed(session, monkeypatch):
    fake_me(monkeypatch, {"user_id": "1789", "username": "cardclipsdemo", "account_type": "MEDIA_CREATOR"})
    a = igc.connect_with_token(session, " IGAAtoken123 ")
    assert a.handle == "cardclipsdemo" and a.external_id == "1789" and a.platform == "instagram"
    assert load_tokens(session, a)[0] == "IGAAtoken123"
    assert igc.connected(session)[0] | {"id": 0, "expires": 0} == {"id": 0, "handle": "@cardclipsdemo", "connected": True, "expires": 0}
    again = igc.connect_with_token(session, "IGAAnewer")          # same account: updated, not duplicated
    assert again.id == a.id and load_tokens(session, a)[0] == "IGAAnewer"
    igc.disconnect(session, a)
    assert igc.connected(session)[0]["connected"] is False


def test_connect_rejects_wrong_tokens(session, monkeypatch):
    with pytest.raises(ValueError, match="start with IG or EAA"):
        igc.connect_with_token(session, "xyz")
    fake_me(monkeypatch, {"user_id": "1", "username": "me", "account_type": "PERSONAL"})
    with pytest.raises(ValueError, match="Professional"):
        igc.connect_with_token(session, "IGAAx")
    fake_me(monkeypatch, {"error": {"message": "Invalid OAuth access token"}})
    with pytest.raises(ValueError, match="Invalid OAuth"):
        igc.connect_with_token(session, "IGAAbad")


def test_default_caption_has_brief_text_and_hashtags(session):
    camp = make_campaign(session, rules=ACME_RULES, platforms=["instagram"])
    clip = make_clip(session, camp, caption="x")
    cap = igc.default_caption(clip, camp)
    assert cap == "Title on Acme Rips\n\n@acmerips\n\n#acmerips #packopening"
    assert igc.caption_problems(cap, camp) == []
    probs = igc.caption_problems("Title on Acme Rips #a", camp)
    assert probs and "@acmerips" in probs[0]
    assert "30" in igc.caption_problems("Acme Rips @acmerips " + " ".join(f"#t{i}" for i in range(31)), camp)[0]


def _ready(session, monkeypatch, live=True):
    if live:
        monkeypatch.setenv("LIVE_PLATFORMS", "instagram")
        config.reset_settings_cache()
    acct = make_active_account(session, "instagram", "cardclipsdemo")
    camp = make_campaign(session, rules=ACME_RULES, platforms=["instagram"])
    activate(session, camp)
    acct.external_id = "1789"
    from clipagent.publishers.base import store_tokens
    store_tokens(session, acct, "IGAAtok", None, igc.SCOPES, igc.LONG_LIVED_S)
    clip = make_clip(session, camp, state="READY_MANUAL", caption="")
    session.add(Approval(entity_type="clip", entity_id=clip.id, kind="CLIP", decision="approved", decided_at=utcnow()))
    session.flush()
    return camp, acct, clip


def test_preview_blocks_in_test_mode_and_clears_when_live(session, monkeypatch):
    camp, acct, clip = _ready(session, monkeypatch, live=False)
    pv = igc.preview(session, clip, acct)
    assert any("DRY_RUN" in b for b in pv["blockers"])
    monkeypatch.setenv("LIVE_PLATFORMS", "instagram")
    config.reset_settings_cache()
    pv = igc.preview(session, clip, acct)
    assert pv["blockers"] == [] and pv["live"] is True and pv["hashtags"] == 2
    acct.cr_linked_verified = False
    assert any("verified inside CR" in b for b in igc.preview(session, clip, acct)["blockers"])


class SyncThread:
    def __init__(self, target, daemon=None):
        self.t = target

    def start(self):
        self.t()


def test_post_now_publishes_and_failure_returns_to_ready(session, monkeypatch):
    from clipagent.publishers.instagram import InstagramPublisher
    from clipagent.retry import PermanentInput
    camp, acct, clip = _ready(session, monkeypatch)
    monkeypatch.setattr(igc.threading, "Thread", SyncThread)
    monkeypatch.setattr(InstagramPublisher, "preflight", lambda self, s, req: __import__(
        "clipagent.publishers.base", fromlist=["Preflight"]).Preflight(True))
    calls = []

    def fail(self, s, req):
        calls.append(req.caption)
        raise PermanentInput("instagram: 400: video too short")
    monkeypatch.setattr(InstagramPublisher, "publish", fail)
    cap = igc.default_caption(clip, camp)
    post = igc.post_now(session, clip, acct, cap)
    session.expire_all()
    c, p = session.get(Clip, clip.id), session.get(Post, post.id)
    assert calls == [cap] and c.state == "READY_MANUAL" and p.status == "FAILED" and "too short" in c.last_error

    monkeypatch.setattr(igc, "_get", lambda url, **kw: {"data": []})      # second try first looks: not on Instagram yet
    monkeypatch.setattr(InstagramPublisher, "publish",
                        lambda self, s, req: PostRef("instagram", "m1", "https://www.instagram.com/reel/abc/", "live"))
    post = igc.post_now(session, c, acct, cap)
    session.expire_all()
    c, p = session.get(Clip, clip.id), session.get(Post, post.id)
    assert c.state == "PUBLISHED" and p.status == "PUBLISHED" and p.url.endswith("/reel/abc/")
    with pytest.raises(ValueError):
        igc.post_now(session, c, acct, cap)                    # never twice


def test_connect_reuses_the_existing_account(session, monkeypatch):
    existing = make_active_account(session, "instagram", "CardClipsDemo")
    fake_me(monkeypatch, {"user_id": "9", "username": "cardclipsdemo", "account_type": "BUSINESS"})
    assert igc.connect_with_token(session, "IGAAx").id == existing.id


def test_connect_with_a_unified_login_token(session, monkeypatch):
    def get(url, params=None, timeout=None):
        if url.endswith("/55") and "graph.facebook.com" in url:
            return FakeResp({"id": "55", "username": "cardrips"})
        return FakeResp({"error": {"message": "nope"}}, 400)
    monkeypatch.setattr(igc.httpx, "get", get)
    a = igc.connect_with_token(session, "EAAsystemtoken", "55")
    assert a.handle == "cardrips" and a.external_id == "55" and load_tokens(session, a)[0] == "EAAsystemtoken"


def test_unified_token_without_id_asks_for_it(session, monkeypatch):
    monkeypatch.setattr(igc.httpx, "get", lambda url, params=None, timeout=None: FakeResp({"data": []}))
    with pytest.raises(ValueError, match="Instagram account ID"):
        igc.connect_with_token(session, "EAAx")


def test_post_button_keeps_daily_limit_and_gap(session, monkeypatch):
    from datetime import timedelta
    camp, acct, clip = _ready(session, monkeypatch)
    other = make_clip(session, camp, state="PUBLISHED", caption="x")
    session.add(Post(clip_id=other.id, account_id=acct.id, platform="instagram", mode="direct", status="PUBLISHED",
                     idempotency_key="k1", published_at=utcnow() - timedelta(minutes=30)))
    session.flush()
    probs = igc.pacing_problems(session, acct)
    assert any("minutes between posts" in p for p in probs)
    acct.daily_cap = 1
    assert any("daily limit" in p for p in igc.pacing_problems(session, acct))
    assert any("daily limit" in b for b in igc.preview(session, clip, acct)["blockers"])
