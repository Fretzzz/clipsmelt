"""Hand-picked moments (footage with no speech) and required caption phrases."""
from click.testing import CliRunner

from clipagent import policy
from clipagent.cli import main
from clipagent.models import Clip, SourceAsset, utcnow

from .conftest import FIXTURE, activate, make_active_account, make_campaign


def test_clip_cut_makes_a_selected_clip_with_the_phrase(session):
    make_active_account(session, "youtube", "me")
    camp = make_campaign(session, rules={"required_phrases": ["Acme Rips"], "caption_template": "{title} on Acme Rips"})
    activate(session, camp)
    asset = SourceAsset(campaign_id=camp.id, origin_url=f"file://{FIXTURE}", permission_basis="open_license",
                        permission_evidence="self-made", ingested_at=utcnow(), storage_key="x.mp4")
    session.add(asset)
    session.commit()
    r = CliRunner().invoke(main, ["clip", "cut", str(asset.id)[:8], "5", "25", "Big pull"])
    assert r.exit_code == 0, r.output
    session.expire_all()
    (clip,) = session.query(Clip).all()
    assert clip.state == "SELECTED" and clip.caption_text == "Big pull on Acme Rips"
    assert policy.missing_required_text(clip.caption_text, camp.rules_json) == []
    assert policy.missing_required_text("Big pull", camp.rules_json) == ['"Acme Rips"']
    r = CliRunner().invoke(main, ["clip", "cut", str(asset.id)[:8], "0", "5", "Too short"])
    assert r.exit_code != 0 and "outside" in r.output


def test_stack_filter_switches_between_layouts():
    from clipagent.media import reframe, render
    rf = reframe.Reframe("stack", segments=((1.0, 4.5), (8.0, 9.0)))
    vf = render.video_filter(rf, 3840, 2160, None)
    assert "vstack" in vf and "between(t,1.000,4.500)+between(t,8.000,9.000)" in vf and vf.endswith("[v]")
    plain = render.video_filter(reframe.Reframe("stack"), 3840, 2160, None)
    assert "vstack" not in plain


def test_clip_words_override_and_money_pops():
    from clipagent.media import bold_edit as be
    from clipagent.pipeline import clip_words
    from clipagent.models import ClipCandidate
    hype = [{"w": "RIP", "s": 10.0, "e": 10.5}, {"w": "$2,337", "s": 12.0, "e": 13.0}]
    cand = ClipCandidate(start_s=9, end_s=20, scores={"hype_words": hype})
    got = clip_words(cand, {"words": [{"w": "x", "s": 1, "e": 2}]})       # speech outside the window
    assert [w["w"] for w in got] == ["RIP", "$2,337"]
    ws = be._clean(hype, 9, 20, True)
    groups = be.layout(ws, {"rip"})
    assert [g[0].punch for g in groups] == [True, True]


def test_words_command_stores_source_times(session):
    make_active_account(session, "youtube", "me")
    camp = make_campaign(session)
    activate(session, camp)
    asset = SourceAsset(campaign_id=camp.id, origin_url=f"file://{FIXTURE}", permission_basis="open_license",
                        permission_evidence="self-made", ingested_at=utcnow(), storage_key="x.mp4")
    session.add(asset)
    session.commit()
    CliRunner().invoke(main, ["clip", "cut", str(asset.id)[:8], "20", "40", "Pull"])
    clip = session.query(Clip).one()
    r = CliRunner().invoke(main, ["clip", "words", str(clip.id)[:8], "1:RIP 3.5:$900"])
    assert r.exit_code == 0, r.output
    session.expire_all()
    from clipagent.models import ClipCandidate
    w = session.get(ClipCandidate, session.query(Clip).one().candidate_id).scores["hype_words"]
    assert w[0] == {"w": "RIP", "s": 21.0, "e": 22.2} and w[1]["w"] == "$900" and w[1]["s"] == 23.5


def test_speech_wins_over_hype_words():
    from clipagent.pipeline import clip_words
    from clipagent.models import ClipCandidate
    hype = [{"w": "WAIT", "s": 10.0, "e": 10.8}, {"w": "$900", "s": 14.0, "e": 15.0}]
    speech = [{"w": "no", "s": 10.5, "e": 10.7, "p": 0.9}, {"w": "way", "s": 10.7, "e": 11.0, "p": 0.9},
              {"w": "uh", "s": 12.0, "e": 12.2, "p": 0.1}, {"w": "look", "s": 13.0, "e": 13.4, "p": 0.8}]
    cand = ClipCandidate(start_s=9, end_s=20, scores={"hype_words": hype})
    got = clip_words(cand, {"words": speech})
    assert [w["w"] for w in got] == ["no", "way", "look", "$900"]      # WAIT overlaps speech, "uh" is unsure


def test_spoken_words_deduped_and_capped():
    from clipagent.pipeline import clip_words
    from clipagent.models import ClipCandidate
    speech = [{"w": "spin", "s": 3.1, "e": 3.3, "p": 0.9}, {"w": "spin", "s": 3.1, "e": 3.3, "p": 0.95},
              {"w": "on", "s": 4.0, "e": 7.0, "p": 0.99}]
    got = clip_words(ClipCandidate(start_s=0, end_s=10, scores={}), {"words": speech})
    assert len(got) == 2 and got[1]["e"] == 4.9


def test_caption_gets_every_required_tag_the_template_leaves_out(session):
    from clipagent.pipeline import build_caption
    rules = {"required_hashtags": ["#ad", "#acme"], "required_mentions": ["@acme"], "required_phrases": ["Acme Cup"],
             "caption_template": "#ad {title}"}
    camp = make_campaign(session, rules=rules)
    text = build_caption("Last throw wins", camp)
    assert text == "#ad Last throw wins | Acme Cup\n\n#acme @acme"
    assert policy.missing_required_text(text, rules) == []
    assert build_caption("The Acme Cup final", camp).startswith("#ad The Acme Cup final\n")      # nothing said twice
