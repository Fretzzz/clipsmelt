"""Final edit after approval (video-edit skill, bold look), without HyperFrames."""
import json
from types import SimpleNamespace

import pytest

from clipagent import finish, publish
from clipagent.media import bold_edit as be
from clipagent.models import Clip, Incident

from .conftest import activate, make_active_account, make_campaign, make_clip, set_level


@pytest.fixture
def skill(tmp_path, monkeypatch):
    d = tmp_path / "skill"
    d.mkdir()
    (d / ".platform.json").write_text(json.dumps({"ready": True, "python": str(d / ".platform.json")}))
    monkeypatch.setattr(be, "SKILL_DIR", d)
    monkeypatch.setattr("clipagent.pipeline.load_transcript", lambda s, a, log: {"words": []})
    monkeypatch.setattr(finish.ff, "probe", lambda p: SimpleNamespace(duration=29.5))
    return d


def _fake_render(tmp_path):
    def run(job, log=print):
        out = job["out_dir"] / "final.mp4"
        out.write_bytes(b"\0")
        return {"path": out, "secs": 1, "punches": [1.0]}
    return run


def _approve(session):
    make_active_account(session, "youtube", "me")
    camp = make_campaign(session)
    activate(session, camp)
    clip = make_clip(session, camp)
    r = publish.approve_clip(session, clip)
    session.commit()
    return clip, r


def test_without_skill_approval_goes_straight_to_ready(session):
    clip, r = _approve(session)
    assert r == "READY_MANUAL"


def test_l1_approval_finishes_then_ready(session, skill, tmp_path, monkeypatch):
    monkeypatch.setattr(finish, "render_job", _fake_render(tmp_path))
    clip, r = _approve(session)
    assert r == "FINISHING"
    assert finish.pending() == [clip.id]
    assert finish.finish_clip(clip.id) == "READY_MANUAL"
    session.expire_all()
    c = session.get(Clip, clip.id)
    assert c.state == "READY_MANUAL"
    assert c.render_key.endswith("final.mp4")
    assert c.qa_report["finish"]["status"] == "done"
    assert c.qa_report["finish"]["preview_key"] == "clips/x/clip.mp4"
    assert finish.finish_clip(clip.id) is None          # nothing left to claim


def test_failed_finish_keeps_preview_and_logs_incident(session, skill, monkeypatch):
    def boom(job, log=print):
        raise RuntimeError("hyperframes render failed")
    monkeypatch.setattr(finish, "render_job", boom)
    clip, _ = _approve(session)
    assert finish.finish_clip(clip.id) == "READY_MANUAL"
    session.expire_all()
    c = session.get(Clip, clip.id)
    assert c.render_key == "clips/x/clip.mp4"
    assert c.qa_report["finish"]["status"] == "failed"
    assert session.query(Incident).filter(Incident.entity_id == clip.id).count() == 1


def test_l2_finished_file_needs_its_own_preview(session, skill, tmp_path, monkeypatch):
    set_level(monkeypatch, "L2")
    monkeypatch.setattr(finish, "render_job", _fake_render(tmp_path))
    clip, r = _approve(session)
    assert r == "FINISHING"
    assert finish.finish_clip(clip.id) == "AWAITING_APPROVAL"
    session.expire_all()
    c = session.get(Clip, clip.id)
    assert publish.approve_clip(session, c) != "FINISHING"   # second approval schedules


def test_running_claim_is_not_taken_twice(session, skill, monkeypatch):
    clip, _ = _approve(session)
    assert finish.claim(clip.id) is not None
    assert finish.claim(clip.id) is None


def test_look_none_skips_finishing(session, skill):
    make_active_account(session, "youtube", "me")
    camp = make_campaign(session)
    camp.rules_json = {**(camp.rules_json or {}), "look": "none"}
    activate(session, camp)
    clip = make_clip(session, camp)
    assert publish.approve_clip(session, clip) == "READY_MANUAL"


def test_bold_layout_stays_in_safe_zone_and_brand_is_punch():
    words = [{"t": w, "s": i * .4, "e": i * .4 + .3} for i, w in enumerate(
        "so we are driving the van to austin with brandco santa and it is honestly amazing".split())]
    page, punches = be.compose(words, 8.0, {"required_hashtags": ["brandco"],
                                            "required_on_screen_text": ["LIVE 24/7 on YouTube: @official.brandco"]})
    assert words[9]["s"] in punches                       # "brandco"
    tops = [int(x) for x in __import__("re").findall(r"top:(\d+)px", page)]
    assert tops and all(220 <= t <= 1470 - 140 for t in tops)
    assert "LIVE 24/7 on YouTube: @official.brandco" in page
    assert "rgba(255,0,0,.28)" not in page               # no safe-zone guide in renders


def _box_frame(top, tmp_path, name, light=False):
    import cv2
    import numpy as np
    f = np.full((1920, 1080, 3), 40, np.uint8)
    if top is not None:
        cv2.rectangle(f, (90, top), (820, top + 380), (40, 225, 50), 6)       # BGR neon green border
    if light:
        cv2.line(f, (0, 900), (1080, 900), (40, 225, 50), 8)                  # one green stream light, no box
    p = tmp_path / name
    w = cv2.VideoWriter(str(p), cv2.VideoWriter_fourcc(*"mp4v"), 10, (1080, 1920))
    for _ in range(20):
        w.write(f)
    w.release()
    return p


def test_price_box_found_top_or_bottom_but_not_a_light(tmp_path):
    from clipagent.media import bold_edit as be
    for top in (70, 1330):
        (x0, y0, x1, y1), = be.price_box_rects(_box_frame(top, tmp_path, f"{top}.mp4"))
        assert abs(y0 + 24 - top) < 15 and abs(y1 - 24 - top - 380) < 15 and x0 < 90 and x1 > 820
    assert be.price_box_rects(_box_frame(None, tmp_path, "l.mp4", light=True)) == []


def test_box_style_title_and_no_grade():
    from clipagent.media import bold_edit as be
    page, _ = be.compose([{"t": "hi", "s": 0.1, "e": 0.4}], 2.0, {"caption_style": "box", "_hook": "A <b> title"},
                         hook_top=1246)
    assert 'id="hook" style="top:1246px"' in page and "A &lt;b&gt; title" in page and 'id="dtone"' not in page
