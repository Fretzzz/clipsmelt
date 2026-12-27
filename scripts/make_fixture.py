"""Build a self-made test source video (16:9, ~80 s, synthesized speech) for tests and demos.

The footage is generated locally (ffmpeg test pattern + Windows SAPI or espeak speech), so its
permission basis is honestly `open_license` (we made it). Usage:
    python scripts/make_fixture.py examples/fixture/source.mp4
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT = [
    "Why do most people quit their side project after just two weeks?",
    "It is not because they are lazy. It is because they never planned the boring middle.",
    "Here is the secret nobody tells you. The first week feels amazing.",
    "You buy the domain, you design the logo, you tell all your friends.",
    "Then week two arrives, and the real work starts. Nobody claps for that part.",
    "So here is what actually works. Pick one tiny task every single day.",
    "Fifteen minutes, no more. Write it down the night before.",
    "After thirty days, you will have thirty finished pieces instead of one perfect plan.",
    "I tried this with a newsletter. Ninety days later it had two thousand readers.",
    "The biggest mistake is waiting for motivation. Motivation shows up after you start, not before.",
    "If you remember one thing today, remember this. Small steps beat big plans.",
    "What would you build if you only had fifteen minutes a day?",
]


def speak(text: str, wav: Path) -> None:
    if sys.platform == "win32":
        ps = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            "$s.Rate = 0; "
            f"$s.SetOutputToWaveFile('{wav}'); "
            f"$s.Speak([IO.File]::ReadAllText('{wav.with_suffix('.txt')}')); $s.Dispose()"
        )
        wav.with_suffix(".txt").write_text(text, encoding="utf-8")
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True)
    elif shutil.which("espeak-ng") or shutil.which("espeak"):
        exe = shutil.which("espeak-ng") or shutil.which("espeak")
        subprocess.run([exe, "-w", str(wav), text], check=True)
    else:
        raise SystemExit("needs Windows SAPI or espeak to synthesize speech")


def build(out: Path) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        wav = Path(td) / "speech.wav"
        # pauses between sentences so the analyzer sees sentence boundaries
        speak("  ...  ".join(SCRIPT), wav)
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                    "-of", "csv=p=0", str(wav)], capture_output=True, text=True).stdout)
        subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc2=size=1920x1080:rate=30:duration={dur:.2f}",
            "-i", str(wav),
            "-filter_complex", "[0:v]drawbox=x=760:y=300:w=400:h=480:color=orange@0.8:t=fill[v]",
            "-map", "[v]", "-map", "1:a", "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-shortest", str(out)], check=True)
    return out


if __name__ == "__main__":
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "examples/fixture/source.mp4")
    print(build(target))
