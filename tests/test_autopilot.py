from datetime import timedelta

import pytest
from clipagent import autopilot, cr_submit, posting, reviewer, vault, youtube_connect
from clipagent import instagram_connect as igc
from clipagent.db import session_scope
from clipagent.models import Clip, PlatformAccount, Post, Submission, SystemFlag, utcnow
from clipagent.publishers.base import Preflight, PostRef, store_tokens
from clipagent.publishers.instagram import InstagramPublisher
from clipagent.publishers.youtube import YouTubePublisher

from .conftest import make_active_account, make_clip
from .test_instagram import FakeResp, _ready

GOOD = {"post": True, "problems": [], "title": "The rarest pull of the night", "quality": 8}


@pytest.fixture
def world(session, monkeypatch):
    camp, ig, done = _ready(session, monkeypatch)
    monkeypatch.setenv("LIVE_PLATFORMS", "instagram,youtube")
    from clipagent import config
    config.reset_settings_cache()
    camp.platforms = ["instagram", "youtube"]
    yt = make_active_account(session, "youtube", "cardclips")
    yt.external_id = "UCabc"
    store_tokens(session, yt, "ya29.x", "1//r", ["s"], 3600)
    done.state = "DISCARDED"
    clip = make_clip(session, camp, state="AWAITING_APPROVAL", caption="")
    clip.render_key = "clips/x/clip.mp4"
    vault.put(session, "anthropic", {"key": "sk-ant-test"})
    session.commit()
    asked, alerts = [], []
    monkeypatch.setattr(reviewer, "review", lambda key, video, text, rules, name, final: asked.append(final) or dict(world_reply))
    for m in (autopilot, posting, cr_submit):
        monkeypatch.setattr(m, "notify", lambda lvl, msg, link=None: alerts.append(msg))
    monkeypatch.setattr("clipagent.pipeline.load_transcript", lambda *a, **k: None)
    monkeypatch.setattr("clipagent.pipeline.clip_words", lambda *a, **k: [{"w": "hello"}])
    monkeypatch.setattr(posting, "awake", lambda t: t)
    for cls, url in ((InstagramPublisher, "https://www.instagram.com/reel/a/"), (YouTubePublisher, "https://www.youtube.com/shorts/b")):
        monkeypatch.setattr(cls, "preflight", lambda self, s, req: Preflight(True))
        monkeypatch.setattr(cls, "publish", lambda self, s, req, url=url: PostRef(self.platform, url[-9:], url, "live"))
    world_reply = dict(GOOD)
    return dict(camp=camp, ig=ig, yt=yt, clip=clip, asked=asked, alerts=alerts, reply=world_reply)


def _state(clip):
    with session_scope() as s:
        c = s.get(Clip, clip.id)
        return c.state, c.title


def test_off_does_nothing_and_needs_a_campaign(session, world):
    assert autopilot.step(log=lambda *_: None) == {} and not world["asked"]
    with pytest.raises(ValueError, match="campaign"):
        autopilot.save(session, True, [], False)


def test_without_a_key_only_your_approved_clips_go_out(session, world):
    from clipagent import publish
    vault.drop(session, "anthropic")
    autopilot.save(session, True, [str(world["camp"].id)], False); session.commit()
    assert autopilot.step(log=lambda *_: None)["queued"] == 0
    assert _state(world["clip"])[0] == "AWAITING_APPROVAL" and not world["asked"]
    with session_scope() as s:
        publish.approve_clip(s, s.get(Clip, world["clip"].id), "operator:dashboard", "")
    assert autopilot.step(log=lambda *_: None)["queued"] == 2 and not world["asked"]


def test_preview_to_posted_on_both_platforms_and_submitted(session, world):
    autopilot.save(session, True, [str(world["camp"].id)], True)
    vault.put(session, "cr_session", {"cookies": [], "origins": []})
    session.commit()
    r = autopilot.step(log=lambda *_: None)
    assert r["approved"] == 1 and r["queued"] == 2 and world["asked"] == [False, True]
    assert _state(world["clip"]) == ("READY_MANUAL", GOOD["title"])
    assert posting.run_once(log=lambda *_: None) == 2
    with session_scope() as s:
        posts = s.query(Post).all()
        assert {p.platform for p in posts if p.status == "PUBLISHED"} == {"instagram", "youtube"}
        assert s.query(Submission).count() == 2
    sent = []
    assert cr_submit.run_due(log=lambda *_: None, send=lambda st, camp, link: sent.append(link) or ("submitted", st)) == 2
    assert len(sent) == 2 and _state(world["clip"])[0] == "UNDER_REVIEW"
    with session_scope() as s:
        assert {(x.status, x.method) for x in s.query(Submission)} == {("SUBMITTED", "assisted")}
    assert cr_submit.run_due(log=lambda *_: None, send=lambda *a: 1 / 0) == 0     # nothing left to send
    autopilot.step(log=lambda *_: None)
    with session_scope() as s:
        assert s.query(Post).count() == 2                                          # never queued again


def test_bad_clip_is_rejected_with_reason(session, world, monkeypatch):
    monkeypatch.setattr(reviewer, "review", lambda *a: {"post": False, "problems": ["shows a graded card"], "title": "x", "quality": 9})
    autopilot.save(session, True, [str(world["camp"].id)], False); session.commit()
    assert autopilot.step(log=lambda *_: None)["rejected"] == 1
    assert _state(world["clip"])[0] == "DISCARDED"


def test_no_ai_answer_means_wait_not_post(session, world, monkeypatch):
    calls = []

    def down(*a):
        calls.append(1)
        raise reviewer.ReviewUnavailable("overloaded")
    monkeypatch.setattr(reviewer, "review", down)
    autopilot.save(session, True, [str(world["camp"].id)], False); session.commit()
    for _ in range(3):
        autopilot.step(log=lambda *_: None)
    assert _state(world["clip"])[0] == "AWAITING_APPROVAL" and len(calls) == 1 and len(world["alerts"]) == 1


def _published(session, world, minutes_ago):
    autopilot.save(session, True, [str(world["camp"].id)], True)
    vault.put(session, "cr_session", {"cookies": [], "origins": []}); session.commit()
    autopilot.step(log=lambda *_: None); posting.run_once(log=lambda *_: None)
    with session_scope() as s:
        for p in s.query(Post):
            p.published_at = utcnow() - timedelta(minutes=minutes_ago)


def test_too_late_posts_are_not_submitted(session, world):
    _published(session, world, 31)
    assert cr_submit.run_due(log=lambda *_: None, send=lambda *a: 1 / 0) == 0


def test_signed_out_stops_and_tells_you(session, world):
    _published(session, world, 2)
    n = []

    def out(*a):
        n.append(1)
        raise cr_submit.NeedsYou("signed out of Content Rewards")
    cr_submit.run_due(log=lambda *_: None, send=out); cr_submit.run_due(log=lambda *_: None, send=out)
    assert len(n) == 1 and any("within 30 minutes" in a for a in world["alerts"])
    with session_scope() as s:
        assert not cr_submit.ready(s)
        cr_submit.save_session(s, {"cookies": [{"domain": ".google.com", "name": "a"}, {"domain": ".contentrewards.com", "name": "b"},
                                               {"domain": "evilcontentrewards.com", "name": "c"}]})
        s.flush()
        assert cr_submit.ready(s) and [c["name"] for c in vault.get(s, "cr_session")["cookies"]] == ["b"]


def test_temporary_submit_errors_stop_after_four_tries(session, world):
    _published(session, world, 2)
    n = []

    def boom(*a):
        n.append(1)
        raise RuntimeError("page did not load")
    for _ in range(7):
        cr_submit.run_due(log=lambda *_: None, send=boom)
    assert len(n) == 2 * cr_submit.MAX_TRIES


def test_waking_hours(monkeypatch):
    from dataclasses import replace
    from datetime import datetime
    monkeypatch.setattr(posting, "get_settings", lambda s=posting.get_settings(): replace(s, waking_hours=(9, 23)))
    tz = datetime.now().astimezone().tzinfo
    at = lambda d, h: datetime(2026, 12, d, h, 30, tzinfo=tz)
    assert posting.awake(at(27, 12)) == at(27, 12)
    assert posting.awake(at(27, 3)).hour == 9 and posting.awake(at(27, 3)).day == 27
    assert posting.awake(at(27, 23)).day == 28


def test_audience_hours_when_submitting_is_automatic(monkeypatch):
    from dataclasses import replace
    from datetime import datetime, timezone
    monkeypatch.setattr(posting, "get_settings", lambda s=posting.get_settings(): replace(s, audience_hours_utc=(17, 3)))
    at = lambda d, h: datetime(2026, 12, d, h, 30, tzinfo=timezone.utc)
    assert posting.good_time(at(27, 20), True) == at(27, 20) and posting.good_time(at(27, 1), True) == at(27, 1)
    t = posting.good_time(at(27, 9), True)
    assert (t.day, t.hour, t.minute) == (27, 17, 0)
    assert posting.good_time(at(27, 9), False) == posting.awake(at(27, 9))      # you submit by hand: your daytime


def test_peak_hours_follow_new_york(monkeypatch):
    from dataclasses import replace
    from datetime import datetime, timezone
    monkeypatch.setattr(posting, "get_settings", lambda s=posting.get_settings(): replace(s, peak_hours={"youtube": (16, 20)}, audience_hours_utc=(17, 3)))
    at = lambda mo, d, h: datetime(2026, mo, d, h, 30, tzinfo=timezone.utc)
    t = posting.good_time(at(12, 27, 17), True, "youtube")                      # noon in New York: wait for 4 PM
    assert (t.astimezone(timezone.utc).day, t.astimezone(timezone.utc).hour) == (27, 21)
    assert posting.good_time(at(12, 27, 22), True, "youtube") == at(12, 27, 22)
    t = posting.good_time(at(12, 28, 1), True, "youtube").astimezone(timezone.utc)          # 8:30 PM: tomorrow
    assert (t.day, t.hour) == (28, 21)
    assert posting.good_time(at(7, 1, 12), True, "youtube").astimezone(timezone.utc).hour == 20                # summer time
    assert posting.good_time(at(10, 31, 23), True, "youtube").astimezone(timezone.utc) == at(10, 31, 23)
    t = posting.good_time(datetime(2026, 11, 1, 1, tzinfo=timezone.utc), True, "youtube").astimezone(timezone.utc)
    assert (t.day, t.hour) == (1, 21)                                            # the night the clocks go back
    assert posting.good_time(at(12, 27, 17), True, "instagram") == at(12, 27, 17)            # no peak set: viewers are up


def test_peak_hours_can_start_on_the_half_hour(monkeypatch):
    from dataclasses import replace
    from datetime import datetime, timezone
    from clipagent.config import get_settings
    get_settings.cache_clear() if hasattr(get_settings, "cache_clear") else None
    monkeypatch.setenv("PEAK_HOURS", "youtube:16:30-20,instagram:17-21")
    hours = get_settings().peak_hours
    if hasattr(get_settings, "cache_clear"):
        get_settings.cache_clear()
    assert hours == {"youtube": (16.5, 20), "instagram": (17, 21)}
    monkeypatch.setattr(posting, "get_settings", lambda s=posting.get_settings(): replace(s, peak_hours=hours))
    at = lambda h, m, d=2: datetime(2027, 1, d, h, m, tzinfo=timezone.utc)
    utc = lambda t: posting.good_time(t, True, "youtube").astimezone(timezone.utc)
    assert utc(at(21, 29)) == at(21, 30) and utc(at(21, 31)) == at(21, 31)       # 4:29 and 4:31 PM in New York
    assert utc(at(0, 59)) == at(0, 59) and utc(at(1, 0)) == at(21, 30)           # open until 8 PM


def test_vault_is_sealed(session):
    vault.put(session, "x", {"key": "sk-secret"}); session.flush()
    assert "sk-secret" not in str(session.get(SystemFlag, "vault:x").value) and vault.get(session, "x") == {"key": "sk-secret"}


def test_youtube_connect_and_one_time_state(session, monkeypatch):
    from urllib.parse import parse_qs, urlparse
    youtube_connect.save_client(session, "1-a.apps.googleusercontent.com", "s")
    url = youtube_connect.start(session, "http://localhost:8020/oauth/youtube/callback")
    q = parse_qs(urlparse(url).query)
    assert q["access_type"] == ["offline"] and q["code_challenge_method"] == ["S256"]
    monkeypatch.setattr(youtube_connect.httpx, "post", lambda *a, **k: FakeResp(
        {"access_token": "ya29", "refresh_token": "1//r", "expires_in": 3599, "scope": " ".join(youtube_connect.SCOPES)}))
    monkeypatch.setattr(youtube_connect.httpx, "get", lambda *a, **k: FakeResp({"items": [
        {"id": "UC9", "snippet": {"title": "Cards", "customUrl": "@cards"}, "statistics": {"videoCount": "0"}}]}))
    session.flush()
    with pytest.raises(ValueError, match="not started here"):
        youtube_connect.finish(session, "forged", "c")
    a = youtube_connect.finish(session, q["state"][0], "c")
    assert (a.platform, a.handle, a.external_id) == ("youtube", "cards", "UC9")
    session.flush()
    with pytest.raises(ValueError):
        youtube_connect.finish(session, q["state"][0], "c")


def test_youtube_upload_request_and_private_lock(session, world, monkeypatch, tmp_path):
    monkeypatch.undo()
    from clipagent.publishers import youtube
    from clipagent.publishers.base import PublishRequest
    from clipagent.retry import PermanentInput
    v = tmp_path / "v.mp4"; v.write_bytes(b"x")
    seen, privacy = {}, ["public"]

    class R(FakeResp):
        headers = {"Location": "https://up"}
    monkeypatch.setattr(YouTubePublisher, "_token", lambda self, s, a: "t")
    monkeypatch.setattr(youtube.httpx, "post", lambda url, params, headers, json, timeout: seen.update(json, part=params["part"]) or R({}))
    monkeypatch.setattr(youtube.httpx, "put", lambda *a, **k: FakeResp({"id": "V1", "status": {"privacyStatus": privacy[0]}}))
    req = PublishRequest(clip=world["clip"], account=world["yt"], video=v, title="A <big> " + "word " * 30, caption="Hi #tcg", mode="direct",
                         disclosure=False, synthetic_media=False)
    assert YouTubePublisher().publish(session, req).url.endswith("/shorts/V1")
    assert seen["status"]["privacyStatus"] == "public" and len(seen["snippet"]["title"]) <= 95 and "<" not in seen["snippet"]["title"]
    assert seen["paidProductPlacementDetails"] == {"hasPaidProductPlacement": True} and "paidProductPlacementDetails" in seen["part"]
    privacy[0] = "private"
    with pytest.raises(PermanentInput, match="private"):
        YouTubePublisher().publish(session, req)


def test_approve_all_only_takes_the_clips_you_saw(session, monkeypatch):
    from clipagent.api import app as web
    from fastapi.testclient import TestClient
    from .conftest import activate, make_campaign
    monkeypatch.setattr(web, "TOKEN", "")
    make_active_account(session, "youtube", "cards")
    camp = make_campaign(session, rules={"fallback_titles": ["What would you pay?"]}); activate(session, camp)
    a, b, later = (make_clip(session, camp, state="AWAITING_APPROVAL", caption="") for _ in range(3))
    from clipagent.models import ClipCandidate
    for c in (a, later):
        c.title = session.get(ClipCandidate, c.candidate_id).title
    b.title = "My own title"
    held = make_clip(session, camp, state="AWAITING_APPROVAL", caption="")
    held.qa_report = {"hold": "a risky joke"}
    session.commit()
    r = TestClient(web.app).post("/api/clips/approve-all", json={"ids": [str(a.id), str(b.id), str(held.id)]}, headers={"X-Requested-With": "clipagent"})
    assert r.json() == {"approved": 2, "failed": ["left for you to decide: a risky joke"]}
    assert _state(a) == ("READY_MANUAL", "What would you pay?") and _state(b)[1] == "My own title"
    assert _state(later)[0] == _state(held)[0] == "AWAITING_APPROVAL"


def test_moved_copy_never_works_again(session, world):
    from clipagent.policy import is_halted, set_halt
    session.merge(SystemFlag(key="moved_to_server", value={"to": "x"})); set_halt(session, False); session.commit()
    assert is_halted(session) and posting.run_once(log=lambda *_: None) == 0


def test_a_renewed_sign_in_keeps_its_lasting_part(session):
    """Renewing the one-hour token must not lock the refresh token away: posting would stop for good after an hour."""
    from clipagent import accounts
    from clipagent.publishers.base import load_tokens
    yt = accounts.add_account(session, "youtube", "renewed")
    session.flush()
    store_tokens(session, yt, "first", "1//lasting", ["s"], 3600)
    for n in ("second", "third"):
        store_tokens(session, yt, n, None, ["s"], 3600)
        session.flush()
        assert load_tokens(session, yt)[:2] == (n, "1//lasting")
