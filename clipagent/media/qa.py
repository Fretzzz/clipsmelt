"""Automatic QA gate (plan §6.4). Any hard failure fails the clip."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from . import ffmpeg as ff
from .render import OUT_H, OUT_W, TARGET_LUFS

LOUDNESS_TOLERANCE_LU = 2.0
DHASH_MAX_DISTANCE = 6


@dataclass
class QAReport:
    passed: bool = True
    failures: list[str] = field(default_factory=list)
    measurements: dict = field(default_factory=dict)

    def fail(self, msg: str) -> None:
        self.passed = False
        self.failures.append(msg)

    def as_dict(self) -> dict:
        return {"passed": self.passed, "failures": self.failures, "measurements": self.measurements}


def check(path: Path, *, min_len: float, max_len: float, caption: str, rules: dict,
          ass_path: Path | None, transcript_language: str | None, campaign_language: str | None,
          risk_flags: list[str], uses_synthetic_media: bool, ai_allowed: bool | None,
          fingerprint: str | None, other_fingerprints: list[str]) -> QAReport:
    from ..policy import missing_required_text

    r = QAReport()
    if not path.exists():
        r.fail("render output missing")
        return r
    p = ff.probe(path)
    r.measurements.update(width=p.width, height=p.height, duration=round(p.duration, 2),
                          fps=p.fps, vcodec=p.vcodec, acodec=p.acodec)
    if (p.width, p.height) != (OUT_W, OUT_H):
        r.fail(f"resolution {p.width}x{p.height}, expected {OUT_W}x{OUT_H}")
    if not (min_len - 0.5 <= p.duration <= max_len + 0.5):
        r.fail(f"duration {p.duration:.1f}s outside {min_len}-{max_len}s")
    if not p.has_audio:
        r.fail("no audio")
    else:
        ln = ff.loudness(path)
        r.measurements["loudness"] = ln
        li = ln.get("integrated")
        if li is None or abs(li - TARGET_LUFS) > LOUDNESS_TOLERANCE_LU:
            r.fail(f"loudness {li} LUFS outside {TARGET_LUFS}±{LOUDNESS_TOLERANCE_LU}")
    bf = ff.black_and_freeze(path, 1.0)
    r.measurements["black_freeze"] = bf
    if bf["black"]:
        r.fail(f"black frames for >1s at {bf['black'][0][0]:.1f}s")
    if any(d > 1.0 for d in bf["freeze_durations"]):
        r.fail("frozen frames for >1s")
    dark = ff.dark_fraction(path)
    r.measurements["dark_fraction"] = dark
    if dark > 0.25:
        r.fail(f"picture is dark for {dark:.0%} of the clip")

    missing = missing_required_text(caption, rules)
    if missing:
        r.fail("caption missing required: " + ", ".join(missing))
    required_screen = rules.get("required_on_screen_text") or []
    if required_screen:
        ass_text = ass_path.read_text(encoding="utf-8") if ass_path and ass_path.exists() else ""
        absent = [t for t in required_screen if t not in ass_text]
        if absent:
            r.fail("required on-screen text missing: " + ", ".join(absent))
    if campaign_language and transcript_language and \
            campaign_language.split("-")[0].lower() != transcript_language.split("-")[0].lower():
        r.fail(f"caption language {transcript_language} does not match campaign {campaign_language}")
    if risk_flags:
        r.fail("risk flags: " + ", ".join(risk_flags))
    if uses_synthetic_media and ai_allowed is not True:
        r.fail("synthetic media on a campaign that does not allow AI")
    if fingerprint:
        r.measurements["fingerprint"] = fingerprint
        near = [f for f in other_fingerprints if f and ff.hamming_hex(fingerprint, f) <= DHASH_MAX_DISTANCE]
        if near:
            r.fail("near-duplicate of an existing clip (perceptual hash)")
    return r
