"""Candidate windows and highlight scoring (plan §6.2 steps 3-7).

Cheap heuristics pick the top ~20 windows; an optional LLM pass re-ranks those.
Every rejected window keeps its reason so the scorer can be re-tuned later.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

HOOK_WORDS = {
    "why", "how", "what", "secret", "never", "always", "nobody", "everyone", "truth", "reason",
    "mistake", "wrong", "best", "worst", "crazy", "insane", "actually", "stop", "imagine",
    "biggest", "first", "last", "only", "million", "billion", "money", "you", "your",
}
SENTENCE_END = re.compile(r"[.?!…]+[\"')\]]*$")


@dataclass
class Sentence:
    text: str
    s: float
    e: float
    words: list[dict]


@dataclass
class Window:
    start: float
    end: float
    text: str
    first3: str
    scores: dict = field(default_factory=dict)
    title: str = ""
    status: str = "NEW"
    reason: str = ""

    @property
    def duration(self) -> float:
        return self.end - self.start


def sentences_from_words(words: list[dict], pause: float = 0.8, max_len: float = 14.0) -> list[Sentence]:
    out: list[Sentence] = []
    cur: list[dict] = []
    for i, w in enumerate(words):
        cur.append(w)
        nxt = words[i + 1] if i + 1 < len(words) else None
        gap = (nxt["s"] - w["e"]) if nxt else 99
        ends = bool(SENTENCE_END.search(w["w"])) or gap >= pause or (w["e"] - cur[0]["s"]) >= max_len
        if ends:
            out.append(Sentence(" ".join(x["w"] for x in cur), cur[0]["s"], cur[-1]["e"], cur))
            cur = []
    return out


def generate_windows(sents: list[Sentence], min_len: float, max_len: float,
                     targets: tuple[float, ...] = (20, 30, 45, 58)) -> list[Window]:
    """Windows that start and end on sentence boundaries, never mid-word."""
    wins: list[Window] = []
    seen: set[tuple[float, float]] = set()
    for i, first in enumerate(sents):
        for target in targets:
            if target < min_len or target > max_len + 0.01:
                continue
            j = i
            while j + 1 < len(sents) and sents[j + 1].e - first.s <= target:
                j += 1
            start = max(0.0, first.s - 0.15)
            end = sents[j].e + 0.25
            dur = end - start
            if dur < min_len or dur > max_len:
                continue
            key = (round(start, 1), round(end, 1))
            if key in seen:
                continue
            seen.add(key)
            ws = [w for st in sents[i:j + 1] for w in st.words]
            text = " ".join(w["w"] for w in ws)
            first3 = " ".join(w["w"] for w in ws if w["s"] < first.s + 3.0)
            wins.append(Window(start, end, text, first3))
    return wins


# Words that mark how a moment ends: the sale, the win, the reveal. Campaigns can add "ending_words".
ENDING = {"sold", "congrats", "congratulations", "winner", "won", "gg"}
BREAK_S = 5.0            # this long without speech separates one moment from the next
REACTION_S = 6.0         # keep what is said right after the ending
LEAD_IN_S = 12.0


def _is_ending(st: Sentence, extra: set[str]) -> bool:
    return bool(set(re.findall(r"[a-z']+", st.text.lower())) & (ENDING | extra))


def _window(sents: list[Sentence], i: int, j: int) -> Window:
    ws = [w for st in sents[i:j + 1] for w in st.words]
    return Window(max(0.0, sents[i].s - 0.15), sents[j].e + 0.25, " ".join(w["w"] for w in ws),
                  " ".join(w["w"] for w in ws if w["s"] < sents[i].s + 3.0))


def whole_moments(wins: list[Window], sents: list[Sentence], duration: float, min_len: float, max_len: float,
                  rules: dict | None = None) -> list[Window]:
    """Turn scored highlights into complete moments. Length follows the content, up to max_len.

    A video that fits is one clip, start to finish: cutting it up loses the build-up or the ending.
    In a longer one each highlight grows to its lead-in and its ending (the sale, the reveal, the reaction).
    The scores of the highlight carry over; the caller drops moments that overlap."""
    if not wins or not sents:
        return wins
    best = max(wins, key=lambda w: w.scores.get("total", 0))
    if min_len <= duration <= max_len:
        w = _window(sents, 0, len(sents) - 1)
        w.start, w.end, w.scores, w.title = 0.0, duration, {**best.scores, "whole_video": True}, best.title
        w.scores["risk_flags"] = risk_flags(w.text, rules or {})
        return [w]
    if max_len < duration <= 1.5 * max_len and best.start >= duration - max_len:
        # a little too long: still one moment. Lose some of the start, never the ending.
        i = next(k for k, st in enumerate(sents) if st.s >= duration - max_len)
        w = _window(sents, i, len(sents) - 1)
        if duration - w.start >= min_len:
            w.end, w.scores, w.title = duration, {**best.scores, "whole_video": True}, best.title
            w.start = max(duration - max_len, min(w.start, best.start))
            w.scores["risk_flags"] = risk_flags(w.text, rules or {})
            return [w]
    extra = {x.lower() for x in (rules or {}).get("ending_words", [])}
    out = []
    for w in wins:
        i = next(k for k, st in enumerate(sents) if st.e > w.start + 0.2)
        j = max(k for k, st in enumerate(sents) if st.s < w.end - 0.3)
        fits = lambda a, b: sents[b].e + 0.25 - max(0.0, sents[a].s - 0.15) <= max_len
        first = sents[i].s
        ending = next((k for k in range(i, len(sents)) if fits(i, k) and k >= j and _is_ending(sents[k], extra)), None)
        if ending is None:                              # the ending may already be inside the highlight
            ending = next((k for k in range(j, i - 1, -1) if _is_ending(sents[k], extra)), None)
        if ending is not None:
            j = max(j, ending)
            stop = sents[ending].e + REACTION_S
            while j + 1 < len(sents) and sents[j + 1].e <= stop and fits(i, j + 1):
                j += 1
        else:                                           # no clear ending: run on to the next real pause
            while j + 1 < len(sents) and sents[j + 1].s - sents[j].e < BREAK_S and fits(i, j + 1):
                j += 1
        while i > 0 and sents[i].s - sents[i - 1].e < BREAK_S and first - sents[i - 1].s <= LEAD_IN_S and fits(i - 1, j):
            i -= 1
        m = _window(sents, i, j)
        if not min_len <= m.duration <= max_len + 0.01:
            m = Window(w.start, w.end, w.text, w.first3)
        m.scores, m.title = {**w.scores, "ends": ending is not None}, w.title
        m.scores["total"] = round(w.scores.get("total", 0) + (0.1 if ending is not None else 0), 4)
        m.scores["risk_flags"] = risk_flags(m.text, rules or {})
        out.append(m)
    return out


def _norm(values: list[float]) -> tuple[float, float]:
    if not values:
        return 0.0, 1.0
    lo, hi = min(values), max(values)
    return lo, (hi - lo) or 1.0


def hook_score(first3: str) -> float:
    toks = re.findall(r"[a-z0-9$%']+", first3.lower())
    if not toks:
        return 0.0
    score = 0.0
    if "?" in first3:
        score += 0.4
    if re.search(r"\d|\$", first3):
        score += 0.25
    score += min(0.5, 0.15 * sum(1 for t in toks if t in HOOK_WORDS))
    return min(1.0, score)


def risk_flags(text: str, rules: dict) -> list[str]:
    t = text.lower()
    flags = []
    for topic in rules.get("banned_topics", []) + rules.get("banned_words", []):
        if topic and re.search(r"\b" + re.escape(topic.lower()) + r"\b", t):
            flags.append(f"banned:{topic}")
    return flags


def score_windows(wins: list[Window], energy: list[float], cuts: list[float], rules: dict) -> None:
    lo, span = _norm(energy)
    for w in wins:
        secs = energy[int(w.start): max(int(w.start) + 1, int(w.end))] or [lo]
        e_norm = [(x - lo) / span for x in secs]
        top = sorted(e_norm, reverse=True)[: max(1, len(e_norm) // 4)]
        silence = sum(1 for x in secs if x < -45) / len(secs)
        n_cuts = sum(1 for c in cuts if w.start <= c <= w.end)
        words = len(w.text.split())
        density = words / max(w.duration, 1)
        sc = {
            "hook": round(hook_score(w.first3), 3),
            "energy": round(sum(top) / len(top), 3),
            "scene_density": round(min(1.0, n_cuts / max(w.duration / 6, 1)), 3),
            "speech_density": round(min(1.0, density / 3.0), 3),
            "silence_ratio": round(silence, 3),
            "risk_flags": risk_flags(w.text, rules),
        }
        sc["heuristic"] = round(
            0.35 * sc["hook"] + 0.25 * sc["energy"] + 0.15 * sc["scene_density"]
            + 0.25 * sc["speech_density"] - 0.5 * sc["silence_ratio"], 4)
        sc["total"] = sc["heuristic"]
        w.scores = sc
        if not w.title:
            w.title = " ".join(w.text.split()[:12]).rstrip(",.;:")


def _jaccard(a: str, b: str) -> float:
    sa, sb = set(a.lower().split()), set(b.lower().split())
    return len(sa & sb) / max(1, len(sa | sb))


def _overlap(a: Window, b: Window) -> float:
    inter = max(0.0, min(a.end, b.end) - max(a.start, b.start))
    return inter / min(a.duration, b.duration)


def dedupe(wins: list[Window], overlap: float = 0.5, sim: float = 0.6) -> list[Window]:
    """Keep the best window per cluster of overlapping or near-identical moments."""
    kept: list[Window] = []
    for w in sorted(wins, key=lambda x: x.scores.get("total", 0), reverse=True):
        dup = next((k for k in kept if _overlap(w, k) > overlap or _jaccard(w.text, k.text) > sim), None)
        if dup:
            w.status, w.reason = "REJECTED", "duplicate of a better window"
        else:
            kept.append(w)
    return kept


def merge_llm(wins: list[Window], llm: dict[int, dict]) -> None:
    for i, w in enumerate(wins):
        r = llm.get(i)
        if not r:
            continue
        parts = [r.get(k, 0) for k in ("hook_strength", "self_contained", "emotional_peak", "quotability")]
        llm_score = sum(parts) / (10 * len(parts))
        w.scores["llm"] = r
        w.scores["risk_flags"] = sorted(set(w.scores.get("risk_flags", [])) | set(r.get("risk_flags", [])))
        w.scores["total"] = round(0.4 * w.scores["heuristic"] + 0.6 * llm_score, 4)
        if r.get("title"):
            w.title = r["title"]


def select(wins: list[Window], top_n: int, threshold: float) -> list[Window]:
    chosen = []
    for w in sorted(wins, key=lambda x: x.scores.get("total", 0), reverse=True):
        if w.status == "REJECTED":
            continue
        if w.scores.get("risk_flags"):
            w.status, w.reason = "REJECTED", "risk flags: " + ", ".join(w.scores["risk_flags"])
        elif w.scores.get("total", 0) < threshold:
            w.status, w.reason = "REJECTED", f"score {w.scores.get('total', 0):.2f} below {threshold}"
        elif len(chosen) >= top_n:
            w.status, w.reason = "REJECTED", f"outside top {top_n}"
        else:
            w.status = "SELECTED"
            chosen.append(w)
    return chosen
