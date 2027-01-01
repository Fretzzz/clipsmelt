"""Card auctions: reading the bids, cutting around them, honest titles, the counter."""
import json
from types import SimpleNamespace

import pytest

from clipagent import finish
from clipagent.media import auction as au
from clipagent.media import bold_edit as be


def rows(bids, dur, left=None, sold=None):
    """Readings twice a second from {time: bid}."""
    out, cur = [], None
    for i in range(int(dur * 2)):
        t = i / 2
        cur = bids.get(t, cur)
        out.append({"t": t, "bid": cur, "left": left(t) if left else None, "sold": sold is not None and t >= sold})
    return out


def test_misread_numbers_are_dropped():
    r = rows({0: 610, 4: 630, 8: 650}, 14, sold=12)
    r[3]["bid"], r[10]["bid"], r[18]["bid"] = 61, 6300, None       # a lost digit, an extra digit, a missed one
    a, = au.clean(r)
    assert a["bids"] == [(0.0, 610), (4.0, 630), (8.0, 650)] and a["sold"] == 12.0


def test_one_odd_number_at_the_very_end_is_not_a_bid():
    r = rows({0: 34}, 10)
    r[-1]["bid"] = 295
    assert au.clean(r)[0]["bids"] == [(0.0, 34)]


def test_the_next_card_starts_a_new_auction_even_when_it_costs_more():
    r = rows({0: 1, 4: 2, 6: 5, 9: 11}, 14)
    for x in r:
        x["sold"] = 1 <= x["t"] < 3
    one, two = au.clean(r)
    assert one["bids"] == [(0.0, 1)] and two["bids"][0] == (4.0, 2) and au.main_auction([one, two], 3, 14) is two


def test_countdown_survives_missed_and_wrong_readings():
    r = rows({0: 100, 6: 120}, 12, left=lambda t: 9 - int(t) if t < 6 else 9 - int(t - 6))
    r[4]["left"], r[5]["left"], r[8]["left"] = None, 3967, 77
    a, = au.clean(r)
    shown = dict(a["timer"])
    assert max(shown.values()) == 9 and shown[6.0] == 9 and [n for t, n in a["timer"] if t < 6] == [9, 8, 7, 6, 5, 4]


def test_an_eight_read_as_a_three_does_not_jump_the_countdown():
    left = lambda t: 3 if 6 <= t < 7 else max(0, 14 - int(t))
    (a,) = au.clean(rows({0: 650}, 17, left=left, sold=16))
    assert [n for _, n in a["timer"]] == list(range(14, -1, -1))


def test_awaiting_the_next_item_means_sold():
    assert au.over("Shop $15 est. xt Item") and au.over("$15 est. ttem")
    assert not au.over("Shop $15 est. Bid $17") and not au.over("Item $15 Bid $17 Item") and not au.over("")


A = {"bids": [(0, 5), (8, 900), (20, 920), (40, 1100)], "timer": [(t, 9 - t % 10) for t in range(48)], "sold": 50.0}


def test_titles_are_facts_and_hide_the_final_price():
    parts = [(0.0, 12.0), (18.0, 24.0), (36.0, 53.0)]
    says = au.titles(A, 725, parts)
    text = [x for _, x in says]
    assert text[0] == "Worth $725. How high will it go?" and "Someone jumped from $5 to $900!" in text
    assert text[-1] == "$375 over! Would you pay that?" and says[-1][0] == 50.0
    assert not any("1,100" in x for x in text) and all(len(x) <= au.TITLE_CHARS for x in text)
    under = au.titles({"bids": [(0, 940)], "timer": [], "sold": 10.0}, 4954, [(0.0, 13.0)])
    assert under[-1][1] == "$4,014 under! Good deal?"
    assert "$0.48" in au.titles({"bids": [(0, 4)], "timer": [], "sold": None}, .48, [(0.0, 13.0)])[0][1]


def test_parts_keep_the_jump_and_the_sale_and_reach_the_minimum():
    talk = [(1.0, 4.0), (12.0, 19.0), (25.0, 33.0)]
    parts = au.pick_parts(A, 725, talk, 0.0, 54.0, 10.0)
    inside = lambda t: any(a <= t <= b for a, b in parts)
    assert inside(8) and inside(40) and inside(50) and inside(2) and sum(b - a for a, b in parts) <= au.TARGET_S + .1
    short = au.pick_parts({"bids": [(0, 5)], "timer": [], "sold": None}, 7, [], 0.0, 20.0, 10.0)
    assert sum(b - a for a, b in short) >= 9.9


def test_counter_follows_the_cuts():
    parts = [(0.0, 2.0), (39.0, 53.0)]
    s = au.steps(A, parts)
    assert s[0]["bid"] == 5 and s[-1]["sold"] and s[-1]["bid"] == 1100
    assert [x["bid"] for x in s if x["new"]] == [920, 1100, 1100]          # what happened in the cut shows at the cut, then the sale
    assert all(b["t"] > a["t"] for a, b in zip(s, s[1:]))


def test_page_has_the_look_and_only_its_own_sounds():
    extra = au.overlay(au.steps(A, [(0.0, 53.0)]), [(0.0, "Worth <b> $725?"), (8.0, "Jump!")], 900)
    words = [{"t": "Insane", "s": 1.0, "e": 1.4}]
    page, _ = be.compose(words, 53, {"caption_style": "box"}, caption_y=au.CAPTION_Y, extra=extra)
    assert "Worth &lt;b&gt; $725?" in page and "<b>$1,100</b>" in page and "<i>SOLD</i>" in page and 'class="hot"' in page
    assert f"top:{au.CAPTION_Y}px" in page and page.count("impact-bass-1.mp3") == 2 and page.count("/pop.mp3") == 2
    assert f'data-volume="{au.SFX["pop"]:.3f}"' in page
    assert 'class="cnt"' not in be.compose(words, 5, {"caption_style": "box"})[0]


def test_price_box_and_picture_area_are_found(tmp_path):
    import subprocess
    v = tmp_path / "s.mp4"                       # black bars left and right, green price box on top
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=0x606060:s=792x1920:r=10:d=3", "-vf",
                    "pad=1080:1920:144:0:black,drawbox=x=170:y=80:w=740:h=390:color=0x20E030:t=6", "-pix_fmt", "yuv420p", str(v)], check=True)
    lay = au.layout(v)
    assert au.on_top(lay) and all(abs(a - b) <= 10 for a, b in zip(lay["box"], (170, 80, 910, 470)))
    assert abs(lay["pic"][0] - 144) <= 4 and abs(lay["pic"][2] - 936) <= 4
    x0, y0, x1, y1 = au.outer_box(v, lay)
    assert abs(x0 - 170) <= 4 and abs(x1 - 910) <= 4


def _job(tmp_path, **rules):
    return {"src": tmp_path / "a.mp4", "start": 0.0, "end": 30.0, "words": [], "out_dir": tmp_path, "rules": rules, "min_len": 10, "max_len": 60}


def test_no_bids_to_read_means_the_ordinary_look(tmp_path, monkeypatch):
    monkeypatch.setattr(au, "measure", lambda v: None)
    assert finish._auction_look(_job(tmp_path, card_auctions=True), log=lambda *_: None) is None

    def boom(v):
        raise RuntimeError("no text reader")
    monkeypatch.setattr(au, "measure", boom)
    said = []
    assert finish._auction_look(_job(tmp_path, card_auctions=True), log=said.append) is None and "no text reader" in said[0]


def test_hand_plan_is_used(tmp_path, monkeypatch):
    seen = {}
    (tmp_path / "auction_plan.json").write_text(json.dumps({"parts": [[1, 14]]}))
    monkeypatch.setattr(au, "make", lambda *a, **k: seen.update(k) or {"duration": 13.0, "punches": [1.0]})
    monkeypatch.setattr(finish.rd, "thumbnail", lambda *a, **k: None)
    out = finish._auction_look(_job(tmp_path, card_auctions=True))
    assert seen["plan"] == {"parts": [[1, 14]]} and out["cut_s"] == 17.0 and out["path"].name == "final.mp4"


def test_too_short_or_too_long_a_title_stops_the_edit(tmp_path, monkeypatch):
    monkeypatch.setattr(au, "measure", lambda v: {"layout": {}, "worth": 725, "auctions": [A]})
    go = lambda **p: au.make(tmp_path / "a.mp4", 0, 53, [], {}, tmp_path / "p", tmp_path / "f.mp4", plan=p)
    with pytest.raises(ValueError, match="allows 10 to 60"):
        go(parts=[(0, 5)])
    with pytest.raises(ValueError, match="too long"):
        go(parts=[(0, 20)], titles=[(0, "x" * 40)])


def test_open_on_the_jump():
    rows = [{"t": 0.0, "bid": 2, "left": 12, "sold": False, "new": False}, {"t": 0.5, "bid": 310, "left": 11, "sold": False, "new": True},
            {"t": 2.0, "bid": 430, "left": 9, "sold": False, "new": True}]
    o = au.overlay(rows, [(0.0, "Worth only $325!")], 310, 1.5)
    page = "".join(o["body"])
    assert page.count('class="opn"') == 2 and "$2" in page and page.count('class="cnt"') == 2     # the huge bid, then the usual counter
    assert any("'#t0',{autoAlpha:1},1.500" in x for x in o["tweens"])                              # no title before the opening is over
    assert ("impact-bass-1", 0.5, au.SFX["impact-bass-1"]) in o["sfx"] and min(t for _, t, _ in o["sfx"]) < .2
    plain = au.overlay(rows, [(0.0, "x")], 310)
    assert "opn" not in "".join(plain["body"])


def test_only_real_jumps_hit_hard_in_the_opening():
    rows = [{"t": t, "bid": b, "left": None, "sold": False, "new": t > 0} for t, b in ((0.0, 2), (0.5, 32), (1.1, 205), (1.4, 220), (3.0, 500))]
    sfx = au.overlay(rows, [(0.0, "x")], None, 2.0)["sfx"]
    assert [t for n, t, _ in sfx if n == "impact-bass-1"] == [0.5, 1.1]
    assert 1.4 in [t for n, t, _ in sfx if n == "pop"]
