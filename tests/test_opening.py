import subprocess

from clipagent.media import bold_edit as be, cold_open, ffmpeg as ff

WORDS = [{"w": "spin", "t": "spin", "s": 101.0, "e": 101.3}, {"w": "wow", "t": "wow", "s": 108.9, "e": 109.2}]


def _video(p):
    """12 s: dark and quiet, except seconds 8 to 10."""
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=0x101010:s=216x384:r=30:d=12", "-f", "lavfi",
                    "-i", "sine=f=440:d=12", "-filter_complex",
                    "[0:v]drawbox=c=white:t=fill:enable='between(t,8,10)'[v];[1:a]volume='if(between(t,8,10),1,0.02)':eval=frame[a]",
                    "-map", "[v]", "-map", "[a]", "-pix_fmt", "yuv420p", str(p)], check=True)


def test_cold_open_shows_the_peak_first_and_keeps_words_in_time(tmp_path):
    v = tmp_path / "base.mp4"; _video(v)
    out, words, end, added = cold_open.apply(v, WORDS, 100.0, 112.0, 45)
    assert added == 1.5 and end == 113.5 and abs(ff.probe(out).duration - 13.5) < .15
    assert 7.9 <= cold_open.pick(v, 12) <= 8.6
    assert [w["w"] for w in words][-2:] == ["spin", "wow"] and abs(words[-2]["s"] - 102.5) < .001
    assert words[0]["w"] == "wow" and 100 <= words[0]["s"] < 101.5


def test_no_cold_open_past_the_campaign_maximum(tmp_path):
    v = tmp_path / "x.mp4"
    assert cold_open.apply(v, WORDS, 100.0, 144.5, 45) == (v, WORDS, 144.5, 0.0)


def test_opening_title_only_when_asked_and_leaves_after_a_few_seconds():
    page = be.compose([], 15, {"_hook": "A $2,337 card"})[0]
    assert 'id="hook"' not in page
    page = be.compose([], 15, {"_hook": "A $2,337 card", "open_title": True, "_cold_open_s": 1.5})[0]
    assert "A $2,337 card" in page and f"{be.OPEN_TITLE_S:.3f}" in page and 'id="flash"' in page


def test_title_avoids_the_detailed_part_of_the_picture(tmp_path):
    from clipagent.media import placement
    v = tmp_path / "busy.mp4"                    # fine detail in the top half, plain below
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=0x202020:s=540x960:r=10:d=4", "-f", "lavfi",
                    "-i", "testsrc2=s=540x480:r=10:d=4", "-filter_complex", "[1:v]noise=alls=80:allf=t[n];[0:v][n]overlay=0:0", "-pix_fmt", "yuv420p", str(v)], check=True)
    w, h = be.title_size("He pulled a $2,337 card in a packed movie theater")
    assert (w, h) == (835, 154) and placement.plan_title(v, 3.2, w, h) - h // 2 >= 940


def test_a_word_cut_by_the_start_does_not_leak_into_the_opening(tmp_path):
    v = tmp_path / "base.mp4"; _video(v)
    cut = [{"w": "spin", "t": "spin", "s": 99.6, "e": 100.4}, {"w": "old", "t": "old", "s": 99.2, "e": 100.0}]
    _, words, _, added = cold_open.apply(v, cut + WORDS, 100.0, 112.0, 45, teaser=8.0)
    assert added == 1.5 and [w["w"] for w in words] == ["wow", "spin", "spin", "wow"]
    assert words[1]["s"] == 101.5


def test_original_audio_campaigns_get_no_added_sounds():
    rules = {"_hook": "One axe decides it", "open_title": True, "_cold_open_s": 1.5}
    words = [{"t": "dodge", "s": 2.0, "e": 2.4}]
    assert 'src="assets/sfx/' in be.compose(words, 15, rules)[0]
    assert 'src="assets/sfx/' not in be.compose(words, 15, {**rules, "original_audio": True})[0]
