import subprocess

import pytest
from clipagent import finish
from clipagent.media import ffmpeg as ff
from clipagent.media import render as rd
from clipagent.media import tighten as t

TALK = [{"w": w, "s": s, "e": s + .3} for w, s in [("we", .2), ("open", .6), ("it", 1.0), ("look", 6.0), ("at", 6.4), ("that", 6.8)]]


def _video(p, loud, dur=12):
    """A tone at speech level while `loud` holds, near silence otherwise."""
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s=216x384:r=30:d={dur}", "-f", "lavfi", "-i", f"sine=f=300:d={dur}",
                    "-af", f"volume='if({loud},0.8,0.004)':eval=frame", "-pix_fmt", "yuv420p", "-c:a", "aac", str(p)], check=True)
    return p


def test_silence_goes_and_words_stay_in_time(tmp_path, monkeypatch):
    monkeypatch.setattr(t, "voices", lambda s: [])
    v = _video(tmp_path / "base.mp4", "between(t,0.2,1.3)+between(t,6,7.1)")
    out, words, end, stacked, teaser, gone = t.apply(v, [{**w, "s": w["s"] + 100, "e": w["e"] + 100} for w in TALK], 100.0, 112.0,
                                                     stacked=[(5.0, 12.0)], teaser=6.0)
    assert gone > 6 and abs(ff.probe(out).duration - (end - 100)) < .1 and abs(12 - gone - (end - 100)) < .01
    assert [w["w"] for w in words] == [w["w"] for w in TALK] and words[3]["s"] - words[2]["e"] < .6
    assert abs(words[3]["s"] - 100 - teaser) < .01                     # the best moment moved with its word
    assert abs(stacked[-1][1] - (end - 100)) < .01


def test_a_loud_reaction_without_words_stays(tmp_path, monkeypatch):
    monkeypatch.setattr(t, "voices", lambda s: [])
    v = _video(tmp_path / "base.mp4", "between(t,0.2,1.3)+between(t,3,5)+between(t,6,7.1)")
    parts = t.plan(v, TALK, 12.0)
    assert any(a <= 3.1 and b >= 4.9 for a, b in parts)
    assert not any(a < 8.5 and b > 10.5 for a, b in parts)
    assert parts[-1][1] == 12.0                                        # the ending is always there


def test_short_pauses_and_the_campaign_minimum_are_respected(tmp_path, monkeypatch):
    monkeypatch.setattr(t, "voices", lambda s: [])
    v = _video(tmp_path / "base.mp4", "between(t,0.2,1.3)+between(t,6,7.1)")
    assert abs(sum(b - a for a, b in t.plan(v, TALK, 12.0, min_len=8.0)) - 8.0) < .2
    assert t.plan(v, TALK, 12.0, min_len=12.0) == [(0.0, 12.0)]
    talk = [{"w": "x", "s": i * .7, "e": i * .7 + .4} for i in range(17)]
    assert len(t.plan(v, talk, 12.0)) == 1


def test_footage_without_talking_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(t, "voices", lambda s: [])
    v = _video(tmp_path / "base.mp4", "between(t,3,5)")
    hype = [{"w": "WAIT", "s": 2, "e": 6, "hype": True}]
    assert t.plan(v, hype, 12.0) == [(0.0, 12.0)]


def test_final_edit_can_be_redone_until_it_is_queued(session, monkeypatch):
    from clipagent.models import Post
    from .test_instagram import _ready
    camp, acct, clip = _ready(session, monkeypatch)
    finish.again(session, clip)
    assert clip.state == "FINISHING" and not finish.is_finished(clip)
    finish.again(session, clip)                                        # cut off by a restart: may start over
    session.add(Post(clip_id=clip.id, account_id=acct.id, platform="instagram", mode="direct", status="QUEUED", idempotency_key="k"))
    session.flush()
    with pytest.raises(ValueError, match="queue"):
        finish.again(session, clip)


def test_faint_voices_are_cut_and_early_words_move_to_their_sound(tmp_path, monkeypatch):
    monkeypatch.setattr(t, "voices", lambda s: [(3.0, 3.8), (6.0, 7.1), (9.0, 9.6)])                 # someone far away at 3
    v = _video(tmp_path / "base.mp4", "between(t,0.2,1.3)+between(t,6,7.1)+between(t,9,9.6)")
    talk = [*TALK, {"w": "wow", "s": 8.2, "e": 8.9}]
    _, words, end, *_ = t.apply(v, talk, 0.0, 12.0)
    parts = t.plan(v, talk, 12.0)
    assert not any(a < 3.4 < b for a, b in parts) and end < 6.5
    wow = words[-1]
    assert wow["w"] == "wow" and abs(wow["s"] - t.moved(9.0, parts)) < .2


def test_words_the_transcript_times_badly_keep_their_caption():
    parts = [(0.0, 2.0), (6.0, 8.0)]
    words = [{"w": "zero", "s": 1.0, "e": 1.02}, {"w": "tail", "s": 1.6, "e": 5.0}, {"w": "gone", "s": 4.0, "e": 4.4}, {"w": "back", "s": 6.5, "e": 7.0}]
    assert [w["w"] for w in t.move_words(words, parts)] == ["zero", "tail", "back"]


def test_a_final_edit_that_came_out_too_loud_is_brought_back(tmp_path):
    v = _video(tmp_path / "final.mp4", "gte(t,0)", 5)
    before = ff.loudness(v)["integrated"]
    gain = rd.level(v)
    assert abs(before + 14) > 1 and abs(ff.loudness(v)["integrated"] + 14) < 1 and abs(gain - (-14 - before)) < .1
    assert ff.probe(v).width == 216 and rd.level(v) == 0


def test_a_preview_without_its_quiet_parts_is_not_too_loud(tmp_path, monkeypatch):
    monkeypatch.setattr(t, "voices", lambda s: [])
    v = _video(tmp_path / "clip.mp4", "between(t,0.2,1.3)+between(t,6,7.1)")
    out, *_, gone = t.apply(v, TALK, 0.0, 12.0)
    assert gone > 6
    rd.level(out)
    assert abs(ff.loudness(out)["integrated"] - rd.TARGET_LUFS) <= 1
