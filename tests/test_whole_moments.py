from clipagent.media import analyze as an


def talk(*parts):
    """(start, text) sentences, 0.4 s a word."""
    return [an.Sentence(t, s, s + .4 * len(t.split()), [{"w": w, "s": s + .4 * k, "e": s + .4 * k + .35} for k, w in enumerate(t.split())])
            for s, t in parts]


def scored(start, end, total=.4):
    w = an.Window(start, end, "x", "x"); w.scores = {"total": total, "risk_flags": []}; w.title = "T"
    return w


def test_video_that_fits_stays_whole():
    sents = talk((2, "look at this card"), (20, "bids are climbing"), (44, "sold to Ian congratulations"))
    out = an.whole_moments([scored(19, 31), scored(1.8, 13, .5)], sents, 48.0, 10, 60)
    assert [(w.start, w.end) for w in out] == [(0.0, 48.0)] and out[0].scores["total"] == .5


def test_slightly_too_long_video_keeps_its_ending():
    sents = talk((1, "welcome in"), (14, "look at this one"), (50, "going once"), (70, "sold congrats"))
    w, = an.whole_moments([scored(49, 60)], sents, 74.0, 10, 60)
    assert w.end == 74.0 and 14 <= w.start + .01 and w.duration <= 60


def test_long_video_runs_to_the_sale_and_reaction():
    sents = talk((0, "earlier card talk"), (20, "next up a Gengar"), (24, "bids at nine hundred"), (30, "a thousand"),
                 (45, "going once"), (52, "sold congrats Ian"), (55, "what a monster"), (75, "next card now"))
    w, = an.whole_moments([scored(23.8, 32)], sents, 200.0, 10, 60)
    assert w.start < 20 and 56 < w.end < 58 and w.duration <= 60 and w.scores["ends"]


def test_never_longer_than_the_campaign_allows_and_stops_at_a_pause():
    sents = talk(*[(k * 3, "we keep talking here now") for k in range(40)])
    w, = an.whole_moments([scored(29, 45)], sents, 200.0, 10, 45)
    assert w.duration <= 45.01
    sents = talk((0, "one two three four"), (2, "five six seven eight"), (4, "nine ten"), (90, "another moment"))
    w, = an.whole_moments([scored(0, 5)], sents, 200.0, 3, 60)
    assert w.end < 6


def test_risky_words_in_the_added_part_are_still_caught():
    sents = talk((0, "nice card"), (3, "this one is a gambling problem"))
    w, = an.whole_moments([scored(0, 2)], sents, 20.0, 10, 60, {"banned_topics": ["gambling"]})
    assert w.scores["risk_flags"] == ["banned:gambling"]
