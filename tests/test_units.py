from datetime import date, datetime, timedelta, timezone

import pytest

from clipagent import accounts, crypto, retry, scheduler
from clipagent.media import analyze as an
from clipagent.media import captions
from clipagent.models import AccountHealthSnapshot, Incident, Post

from .conftest import make_active_account, make_campaign, make_clip


# ---- crypto
def test_envelope_roundtrip_and_tamper():
    sealed = crypto.encrypt_tokens("acct-1", "ACCESS", "REFRESH")
    assert b"ACCESS" not in sealed["access_token_enc"]
    a, r = crypto.decrypt_tokens("acct-1", sealed["access_token_enc"], sealed["refresh_token_enc"],
                                 sealed["data_key_enc"], sealed["key_id"])
    assert (a, r) == ("ACCESS", "REFRESH")
    with pytest.raises(Exception):   # bound to the account id (AAD)
        crypto.decrypt_tokens("acct-2", sealed["access_token_enc"], None, sealed["data_key_enc"], sealed["key_id"])


# ---- retry
def test_backoff_schedule():
    assert [retry.backoff_seconds(i, jitter=False) for i in range(1, 6)] == [30, 120, 600, 3600, 3600]
    for _ in range(50):
        assert 24 <= retry.backoff_seconds(1) <= 36


def test_breaker_opens_after_five(session):
    b = retry.Breaker("youtube")
    for _ in range(5):
        b.record(session, False)
    assert b.is_open(session)
    b.record(session, True)
    assert not b.is_open(session)


# ---- ramp and health
def test_ramp_phases_and_caps(session):
    a = accounts.add_account(session, "tiktok", "fresh", ["x"], has_posting_history=False)
    a.onboarding_started_on = date.today()
    assert accounts.ramp_phase(a)[0] == 0 and accounts.effective_cap(a) == 0
    a.onboarding_started_on = date.today() - timedelta(days=10)
    assert accounts.effective_cap(a) == 1
    a.onboarding_started_on = date.today() - timedelta(days=20)
    assert accounts.effective_cap(a) == 2
    a.onboarding_started_on = date.today() - timedelta(days=40)
    assert accounts.effective_cap(a) == 3
    a.has_posting_history = True
    a.onboarding_started_on = date.today()
    assert accounts.ramp_phase(a)[0] == 2           # skips A and B


def test_onboarding_gate_needs_cr_verification(session):
    a = accounts.add_account(session, "youtube", "x", has_posting_history=True)
    a.onboarding_started_on = date.today() - timedelta(days=30)
    assert "ONBOARDING" in accounts.advance_onboarding(session, a)
    assert a.state == "ONBOARDING"


def test_strike_pauses_and_caps_health(session):
    a = make_active_account(session)
    session.add(Incident(entity_type="account", entity_id=a.id, error_class="platform_safety", message="strike"))
    session.flush()
    h = accounts.record_health(session, a)
    assert h.score <= 40 and a.state == "PAUSED"


def test_reach_drop_throttles_not_rotates(session):
    a = make_active_account(session)
    camp = make_campaign(session)
    now = datetime.now(timezone.utc)
    views = [100, 100, 100, 100, 100, 100, 100, 5000, 5000, 5000, 5000, 5000]
    for i, v in enumerate(views):
        clip = make_clip(session, camp, state="PUBLISHED")
        session.add(Post(clip_id=clip.id, account_id=a.id, platform="youtube", mode="direct",
                         status="PUBLISHED", idempotency_key=f"k{i}",
                         published_at=now - timedelta(hours=i * 20), metrics={"views": v}))
    session.flush()
    h = accounts.compute_health(session, a, now)
    assert "reach_drop" in h.flags and h.components["reach"] < 25


def test_pick_account_one_per_platform(session):
    camp = make_campaign(session)
    a1 = make_active_account(session, "youtube", "one")
    a2 = make_active_account(session, "youtube", "two")
    clip = make_clip(session, camp)
    chosen = accounts.pick_account(session, clip, camp)
    assert chosen in (a1, a2)
    session.add(Post(clip_id=clip.id, account_id=chosen.id, platform="youtube", mode="manual",
                     status="PUBLISHED", idempotency_key="p1", published_at=datetime.now(timezone.utc)))
    session.flush()
    assert accounts.pick_account(session, clip, camp) is None   # same clip never goes to a 2nd youtube account


def test_pick_account_skips_unhealthy(session):
    camp = make_campaign(session)
    a = make_active_account(session, "youtube", "sick", health=75)
    assert accounts.pick_account(session, make_clip(session, camp), camp) is None


# ---- scheduler
def test_slots_are_deterministic_and_spaced(session):
    a = make_active_account(session)
    camp = make_campaign(session)
    now = datetime(2027, 1, 5, 6, 0, tzinfo=timezone.utc)
    s1 = scheduler.next_slot(session, a, now)
    assert s1 == scheduler.next_slot(session, a, now)            # no jitter
    clip = make_clip(session, camp)
    session.add(Post(clip_id=clip.id, account_id=a.id, platform="youtube", mode="direct",
                     status="SCHEDULED", scheduled_for=s1, idempotency_key="s1"))
    session.flush()
    s2 = scheduler.next_slot(session, a, now)
    assert s2 and abs(s2 - s1) >= timedelta(minutes=90)


# ---- analyze + captions
def _words(text, start=0.0, step=0.4, pause_every=8):
    out, t = [], start
    for i, w in enumerate(text.split()):
        out.append({"w": w, "s": round(t, 2), "e": round(t + step - 0.05, 2)})
        t += step + (0.9 if (i + 1) % pause_every == 0 else 0)
    return out


def test_windows_snap_to_sentences_and_respect_bounds():
    text = " ".join(f"Why is sentence number {i} so important to you today." for i in range(40))
    words = _words(text, pause_every=9)
    sents = an.sentences_from_words(words)
    wins = an.generate_windows(sents, 15, 60)
    assert wins
    starts = {round(s.s - 0.15, 2) for s in sents} | {0.0}
    for w in wins:
        assert 15 <= w.duration <= 60
        assert round(w.start, 2) in starts or w.start == 0.0


def test_dedupe_and_risk_flags():
    text = " ".join(f"How do you stop wasting crypto money number {i} today." for i in range(30))
    sents = an.sentences_from_words(_words(text, pause_every=10))
    wins = an.generate_windows(sents, 15, 60)
    an.score_windows(wins, [-20.0] * 400, [], {"banned_topics": ["crypto"]})
    kept = an.dedupe(wins)
    assert len(kept) < len(wins)
    chosen = an.select(kept, 3, 0.0)
    assert chosen == []                               # every window mentions a banned topic
    assert all("banned:crypto" in w.reason for w in kept)


def test_hook_score():
    assert an.hook_score("Why does nobody tell you this?") > an.hook_score("so um yeah okay")


def test_captions_chunking_and_masking(tmp_path):
    words = _words("this is a fucking great idea that you should try right now please")
    p = captions.build(words, 0.0, 10.0, tmp_path / "c.ass", overlays=["Follow @brand"])
    text = p.read_text(encoding="utf-8")
    assert "F*****G" in text and "FUCKING" not in text
    assert "Follow @brand" in text and "PlayResY: 1920" in text
    for chunk in captions.chunk_words(words):
        assert 1 <= len(chunk) <= 4


def test_captions_never_overlap(tmp_path):
    import re
    from clipagent.media import captions
    words = [{"w": w, "s": i * 0.3, "e": i * 0.3 + 0.28} for i, w in enumerate(
        "one two three four five six seven eight nine ten".split())]
    path = captions.build(words, 0.0, 5.0, tmp_path / "c.ass")
    spans = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("Dialogue: 0,"):
            a, b = re.match(r"Dialogue: 0,([\d:.]+),([\d:.]+)", line).groups()
            sec = lambda x: sum(float(p) * m for p, m in zip(x.split(":"), (3600, 60, 1)))
            spans.append((sec(a), sec(b)))
    spans.sort()
    assert all(b1 <= a2 + 1e-6 for (_, b1), (a2, _) in zip(spans, spans[1:]))


def test_editing_keys_do_not_change_rules_hash():
    from clipagent import campaigns
    base = {"platforms": ["youtube"], "rules_json": {"required_hashtags": ["x"]}}
    styled = {"platforms": ["youtube"], "rules_json": {"required_hashtags": ["x"], "fit": "square",
                                                       "sources": [{"location": "a.mp4"}]}}
    changed = {"platforms": ["youtube"], "rules_json": {"required_hashtags": ["y"]}}
    assert campaigns.rules_hash(base) == campaigns.rules_hash(styled)
    assert campaigns.rules_hash(base) != campaigns.rules_hash(changed)


def test_square_filter_centre_crop():
    from clipagent.media.render import video_filter
    from clipagent.media.reframe import Reframe
    f = video_filter(Reframe("square"), 1920, 1080, "c.ass")
    assert "crop=1080:1080:420:0" in f and "scale=1080:1080" in f


def test_captions_show_one_word_at_a_time(tmp_path):
    words = [{"w": w, "s": i * 0.4, "e": i * 0.4 + 0.3} for i, w in enumerate("this is a really big moment".split())]
    path = captions.build(words, 0.0, 3.0, tmp_path / "c.ass")
    cap_lines = [l for l in path.read_text(encoding="utf-8").splitlines() if l.startswith("Dialogue: 0,")]
    assert len(cap_lines) == 6
    for line in cap_lines:
        text = line.split(",,", 1)[1].split("}", 1)[-1]
        assert " " not in text.strip()


def test_bold_edit_one_word_groups():
    from clipagent.media import bold_edit as be
    ws = [{"t": w, "s": i * .4, "e": i * .4 + .3} for i, w in enumerate("we found the brandco gift today".split())]
    groups = be.layout(ws, {"brandco"})
    assert all(len(g) == 1 and len(g[0].words) == 1 for g in groups)
    assert [g[0].punch for g in groups][3] is True


def test_caption_placement_avoids_the_subject(tmp_path, monkeypatch):
    """A bright skin-tone 'face' fills the lower-middle: the caption must go somewhere else, inside the safe zone."""
    import numpy as np
    from clipagent.media import placement as P
    frames = np.full((6, P.SH, P.SW, 3), 30, np.uint8)
    y0, y1 = int(900 * P.SH / P.H), int(1500 * P.SH / P.H)
    frames[:, y0:y1, 30:105] = (205, 150, 120)                       # skin tone
    frames[:, y0:y1:2, 30:105] = (120, 80, 60)                       # with detail, so it reads as sharp
    monkeypatch.setattr(P, "_frames", lambda *a, **k: frames)
    spots = P.plan(None, 3.0)
    for s in spots:
        assert not (900 - P.BOX_H / 2 < s.y < 1500 + P.BOX_H / 2 and abs(s.x - 540) < 300)
        assert P.SAFE_TOP <= s.y - P.BOX_H / 2 and s.y + P.BOX_H / 2 <= P.SAFE_BOTTOM


def test_caption_placement_uses_blurred_band(tmp_path, monkeypatch):
    import numpy as np
    from clipagent.media import placement as P
    frames = np.random.default_rng(1).integers(0, 255, (6, P.SH, P.SW, 3)).astype(np.uint8)   # busy everywhere
    monkeypatch.setattr(P, "_frames", lambda *a, **k: frames)
    (s,) = P.plan(None, 3.0, content=(0, 420, 1080, 1500))
    assert s.y + P.BOX_H / 2 <= 420 or s.y - P.BOX_H / 2 >= 1500


def test_a_limit_you_choose_replaces_the_warm_up(session):
    a = accounts.add_account(session, "youtube", "chosen", has_posting_history=True)
    assert accounts.effective_cap(a) == 1
    accounts.choose_cap(session, a, 3)
    assert accounts.effective_cap(a) == 3
    a.state = "THROTTLED"
    assert accounts.effective_cap(a) == 2                # still slows down when the account is in trouble
    with pytest.raises(ValueError):
        accounts.choose_cap(session, a, 101)
