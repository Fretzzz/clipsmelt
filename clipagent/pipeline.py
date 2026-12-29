"""S4 Analyze, S5 Edit, S6 QA, S7 Approve for clips (plan §3.1, §3.3)."""
from __future__ import annotations

import math
import re

from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import audit, llm
from .media import analyze as an
from .media import ffmpeg as ff
from .media import qa as qa_mod
from .media import render as rd
from .media import reframe as rf_mod
from .media import tighten
from .media import transcribe as tr
from .models import Campaign, Clip, ClipCandidate, SourceAsset, utcnow
from .policy import missing_required_text
from .retry import MAX_ATTEMPTS
from .storage import storage
from .transitions import transition

TOP_N_PER_ASSET = 5
SCORE_THRESHOLD = 0.25
LLM_TOP_K = 20


# ------------------------------------------------------------------ analyze

def load_transcript(s: Session, asset: SourceAsset, log=print) -> dict:
    st = storage()
    if asset.transcript_key and st.exists(asset.transcript_key):
        return tr.load(st.path(asset.transcript_key))
    camp = s.get(Campaign, asset.campaign_id)
    lang = (camp.language or "").split("-")[0].lower() or None if camp else None
    vad = (camp.rules_json or {}).get("speech_filter", True) if camp else True
    t = tr.transcribe(st.path(asset.storage_key), log=log, language=lang, vad=bool(vad))
    key = f"assets/{asset.id}/transcript.json"
    tr.save(t, st.path(key))
    asset.transcript_key, asset.language = key, t.get("language")
    return t


def analyze_asset(s: Session, asset: SourceAsset, log=print, top_n: int = TOP_N_PER_ASSET,
                  threshold: float = SCORE_THRESHOLD) -> list[Clip]:
    camp = s.get(Campaign, asset.campaign_id)
    rules = camp.rules_json or {}
    src = storage().path(asset.storage_key)
    t = load_transcript(s, asset, log)
    if not t.get("words"):
        audit.log(s, "worker:analyze", "asset", asset.id, "analyze.no_speech")
        log("  no speech found in this asset")
        asset.analyzed_at = utcnow()
        return []
    log("  measuring audio energy and scene cuts")
    energy = ff.audio_energy_per_second(src)
    cuts = ff.scene_cuts(src)
    sents = an.sentences_from_words(t["words"])
    wins = an.generate_windows(sents, float(camp.min_len_s or 15), float(camp.max_len_s or 60))
    an.score_windows(wins, energy, cuts, rules)
    lo, hi = float(camp.min_len_s or 15), float(camp.max_len_s or 60)
    length = asset.duration_s or ff.probe(src).duration
    wins = an.whole_moments(wins, sents, length, lo, hi, rules)      # the whole moment, not a short piece of it
    kept = an.dedupe(wins, overlap=0.3)
    top = sorted(kept, key=lambda w: w.scores["total"], reverse=True)[:LLM_TOP_K]
    if llm.enabled() and top:
        log(f"  LLM ranking {len(top)} windows")
        an.merge_llm(top, llm.rank_windows([w.text for w in top], rules))
    top_n = min(top_n, max(1, math.ceil(length / hi)))               # no more clips than the video holds
    chosen = an.select(kept, top_n, threshold)
    for w in wins:
        if w.status == "NEW":
            w.status, w.reason = "REJECTED", "not in the kept set"

    clips = []
    for rank, w in enumerate(sorted(wins, key=lambda x: x.scores.get("total", 0), reverse=True), 1):
        cand = ClipCandidate(asset_id=asset.id, start_s=w.start, end_s=w.end, transcript=w.text,
                             title=w.title, scores=w.scores, rank=rank, status=w.status, reason=w.reason)
        s.add(cand)
        if w in chosen:
            s.flush()
            clip = Clip(campaign_id=camp.id, candidate_id=cand.id, title=w.title,
                        duration_s=w.duration, caption_text=build_caption(w.title, camp))
            s.add(clip)
            s.flush()
            audit.log(s, "worker:analyze", "clip", clip.id, "clip.created", score=w.scores["total"])
            transition(s, clip, "SELECTED", "worker:analyze", score=w.scores["total"])
            clips.append(clip)
    asset.analyzed_at = utcnow()
    audit.log(s, "worker:analyze", "asset", asset.id, "asset.analyzed", windows=len(wins),
              selected=len(chosen), llm=llm.enabled())
    log(f"  {len(wins)} windows, {len(kept)} after dedupe, {len(chosen)} selected")
    return clips


def build_caption(title: str, camp: Campaign) -> str:
    rules = camp.rules_json or {}
    tags = [t if t.startswith("#") else f"#{t}" for t in rules.get("required_hashtags", [])]
    ments = [m if m.startswith("@") else f"@{m}" for m in rules.get("required_mentions", [])]
    template = rules.get("caption_template") or "{title}\n\n{mentions} {hashtags}"
    text = template.format(title=title, hashtags=" ".join(tags), mentions=" ".join(ments))
    text = "\n".join(" ".join(line.split()) for line in text.split("\n")).strip()
    # a campaign's own template may leave out something its brief requires: add it instead of failing QA
    missing = missing_required_text(text, rules)
    for phrase in (m.strip('"') for m in missing if m.startswith('"')):
        first, nl, rest = text.partition("\n")
        text = f"{first} | {phrase}{nl}{rest}"
    extra = " ".join(m for m in missing if not m.startswith('"'))
    return f"{text}\n\n{extra}" if extra else text


# ------------------------------------------------------------------ edit + QA

MIN_WORD_P = 0.35
MAX_SPOKEN_S = 0.9        # a spoken word stays up at most this long


def clip_words(cand: ClipCandidate, transcript: dict, rules: dict | None = None) -> list[dict]:
    """Every spoken word in the window, plus the clip's hand-written hype words where nobody is
    talking (a hype word that would sit within 0.25 s of speech is left out)."""
    a, b = cand.start_s, cand.end_s
    skip = {s.lower() for s in (rules or {}).get("caption_skip_words", [])}
    speech = [w for w in transcript.get("words", [])
              if w["e"] > a and w["s"] < b and w.get("p", 1.0) >= MIN_WORD_P
              and re.sub(r"[^a-z]", "", w["w"].lower()) not in skip]
    dedup: list[dict] = []
    for w in sorted(speech, key=lambda w: w["s"]):          # ASR sometimes repeats a word on one timestamp
        if dedup and abs(w["s"] - dedup[-1]["s"]) < 0.05:
            if w.get("p", 1) > dedup[-1].get("p", 1):
                dedup[-1] = w
            continue
        dedup.append(w)
    speech = [{**w, "w": re.sub(r"^(\s*)-+(?=\w)", r"\1", w["w"]),              # "birth" "-control" is one word cut in two
               "e": min(w["e"], w["s"] + MAX_SPOKEN_S)} for w in dedup]        # stretched timings linger
    hype = (cand.scores or {}).get("hype_words") or []
    free = [h for h in hype
            if not any(h["s"] < w["e"] + 0.25 and w["s"] - 0.25 < h["e"] for w in speech)]
    merged = sorted(speech + [{**h, "hype": True} for h in free], key=lambda w: w["s"])
    for i in range(len(merged) - 1):          # a hype word gives way when speech starts
        if merged[i].get("hype"):
            merged[i]["e"] = min(merged[i]["e"], merged[i + 1]["s"] - 0.05)
    return merged


def render_clip(s: Session, clip: Clip, log=print, force_reframe: str | None = None) -> None:
    cand = s.get(ClipCandidate, clip.candidate_id)
    asset = s.get(SourceAsset, cand.asset_id)
    camp = s.get(Campaign, clip.campaign_id)
    st = storage()
    src = st.path(asset.storage_key)
    t = load_transcript(s, asset, log)
    transition(s, clip, "RENDERING", "worker:edit")
    clip.render_attempts += 1
    s.commit()          # release the SQLite write lock before the long ffmpeg render
    try:
        pr = ff.probe(src)
        if force_reframe:
            rf = rf_mod.Reframe(force_reframe, reason="fallback re-edit")
        else:
            rf = rf_mod.for_rules(src, cand.start_s, cand.end_s, pr.width, pr.height, camp.rules_json or {})
        out_dir = st.dir(f"clips/{clip.id}")
        words = clip_words(cand, t, camp.rules_json)
        res = rd.render(src, cand.start_s, cand.end_s, words, out_dir, rf,
                        pr.width or 1920, pr.height or 1080, camp.rules_json or {}, pr.has_audio)
        if (camp.rules_json or {}).get("cut_silence", True) and pr.has_audio:      # the final edit makes the same cuts
            res.path, *_, gone = tighten.apply(res.path, words, cand.start_s, cand.end_s, float(camp.min_len_s or 0) + .5,
                                               teaser=(cand.scores or {}).get("teaser"))
            if gone:
                res.duration = ff.probe(res.path).duration
                rd.level(res.path)          # without its quiet parts it is louder on average
                log(f"  cut {gone:.1f}s of silence")
        rd.thumbnail(res.path, out_dir / "thumb.jpg", at=min(1.5, res.duration / 2))
        clip.render_key = st.key_for(res.path)
        clip.duration_s = res.duration
        clip.fingerprint = ff.dhash(res.path)
        clip.last_error = None
        transition(s, clip, "RENDERED", "worker:edit", reframe=res.reframe, reason=rf.reason)
        log(f"  rendered {clip.id} ({res.duration:.1f}s, {res.reframe})")
    except Exception as e:  # noqa: BLE001
        clip.last_error = str(e)[:2000]
        transition(s, clip, "RENDER_FAILED", "worker:edit", error=str(e)[:300])
        if clip.render_attempts >= MAX_ATTEMPTS:
            transition(s, clip, "NEEDS_HUMAN", "worker:edit", reason="render retries exhausted")
            audit.open_incident(s, "clip", clip.id, "transient", f"render failed: {e}",
                                severity="error", job={"step": "render", "clip_id": str(clip.id)})
        log(f"  render failed for {clip.id}: {e}")


def qa_clip(s: Session, clip: Clip, log=print) -> bool:
    cand = s.get(ClipCandidate, clip.candidate_id)
    asset = s.get(SourceAsset, cand.asset_id)
    camp = s.get(Campaign, clip.campaign_id)
    st = storage()
    path = st.path(clip.render_key)
    others = [f for (f,) in s.execute(select(Clip.fingerprint).where(
        Clip.id != clip.id, Clip.fingerprint.is_not(None),
        Clip.state.notin_(("DISCARDED",)))).all()]
    rep = qa_mod.check(
        path, min_len=float(camp.min_len_s or 15), max_len=float(camp.max_len_s or 60),
        caption=clip.caption_text or "", rules=camp.rules_json or {},
        ass_path=path.parent / "captions.ass", transcript_language=asset.language,
        campaign_language=camp.language, risk_flags=list((cand.scores or {}).get("risk_flags", [])),
        uses_synthetic_media=clip.uses_synthetic_media, ai_allowed=camp.ai_allowed,
        fingerprint=clip.fingerprint, other_fingerprints=others)
    clip.qa_report = rep.as_dict()
    if rep.passed:
        transition(s, clip, "QA_PASSED", "worker:qa")
        transition(s, clip, "AWAITING_APPROVAL", "worker:qa")
        audit.request_approval(s, "clip", clip.id, "CLIP", f"{camp.title}: {clip.title}")
        log(f"  QA passed: {clip.title}")
        return True
    transition(s, clip, "QA_FAILED", "worker:qa", failures=rep.failures)
    log(f"  QA failed: {'; '.join(rep.failures)}")
    if clip.reedits < 1 and _fixable(rep.failures):
        clip.reedits += 1
        transition(s, clip, "SELECTED", "worker:qa", reason="automatic re-edit")
    else:
        transition(s, clip, "DISCARDED", "worker:qa", reason="QA failed twice or unfixable")
    return False


def _fixable(failures: list[str]) -> bool:
    """Only render-side problems are worth an automatic re-edit."""
    unfixable = ("risk flags", "synthetic media", "near-duplicate", "language", "caption missing",
                 "no audio")
    return not any(any(u in f for u in unfixable) for f in failures)


def process_selected(s: Session, clip: Clip, log=print) -> None:
    """SELECTED -> RENDERING -> RENDERED -> QA. Re-edits use the blurred-fit fallback."""
    render_clip(s, clip, log, force_reframe="blurfit" if clip.reedits else None)
    if clip.state == "RENDERED":
        s.commit()      # QA transcribes the render: don't hold the write lock meanwhile
        qa_clip(s, clip, log)
