"""Thin, typed wrappers over ffmpeg/ffprobe. No shell strings: argument lists only."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


class FFmpegError(RuntimeError):
    def __init__(self, msg: str, stderr: str = "", oom: bool = False):
        super().__init__(msg)
        self.stderr = stderr
        self.oom = oom


def _bin(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise FFmpegError(f"{name} not found on PATH")
    return path


def run(args: list[str], cwd: Path | None = None, timeout: float | None = None) -> subprocess.CompletedProcess:
    proc = subprocess.run(args, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout)
    if proc.returncode != 0:
        tail = proc.stderr[-3000:]
        oom = "Cannot allocate memory" in tail or "out of memory" in tail.lower()
        raise FFmpegError(f"{Path(args[0]).name} exited {proc.returncode}", tail, oom=oom)
    return proc


def ffmpeg(*args: str, cwd: Path | None = None, timeout: float | None = None) -> subprocess.CompletedProcess:
    return run([_bin("ffmpeg"), "-hide_banner", "-nostdin", "-y", *args], cwd=cwd, timeout=timeout)


@dataclass
class Probe:
    duration: float
    width: int | None
    height: int | None
    fps: float | None
    has_audio: bool
    vcodec: str | None
    acodec: str | None
    raw: dict


def probe(path: Path) -> Probe:
    proc = run([_bin("ffprobe"), "-v", "error", "-print_format", "json",
                "-show_format", "-show_streams", str(path)])
    data = json.loads(proc.stdout or "{}")
    v = next((st for st in data.get("streams", []) if st.get("codec_type") == "video"), None)
    a = next((st for st in data.get("streams", []) if st.get("codec_type") == "audio"), None)
    fps = None
    if v and v.get("avg_frame_rate", "0/0") not in ("0/0", ""):
        n, d = v["avg_frame_rate"].split("/")
        fps = float(n) / float(d) if float(d) else None
    dur = float(data.get("format", {}).get("duration") or (v or {}).get("duration") or 0)
    return Probe(duration=dur, width=(v or {}).get("width"), height=(v or {}).get("height"), fps=fps,
                 has_audio=a is not None, vcodec=(v or {}).get("codec_name"),
                 acodec=(a or {}).get("codec_name"), raw=data)


def extract_audio_wav(src: Path, dst: Path, rate: int = 16000) -> Path:
    ffmpeg("-i", str(src), "-vn", "-ac", "1", "-ar", str(rate), "-c:a", "pcm_s16le", str(dst))
    return dst


def audio_energy_per_second(src: Path) -> list[float]:
    """Mean RMS level (dBFS) per second, via astats. Silence ~ -90."""
    proc = ffmpeg("-i", str(src), "-vn", "-ac", "1", "-af",
                  "aresample=8000,asetnsamples=n=8000,astats=metadata=1:reset=1,"
                  "ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-",
                  "-f", "null", "-")
    levels: list[float] = []
    for m in re.finditer(r"lavfi\.astats\.Overall\.RMS_level=(-?[\d.]+|-inf)", proc.stdout + proc.stderr):
        val = m.group(1)
        levels.append(-90.0 if val == "-inf" else max(-90.0, float(val)))
    return levels


def scene_cuts(src: Path, threshold: float = 0.35) -> list[float]:
    """Timestamps of shot changes using ffmpeg's scene score on a small proxy."""
    proc = ffmpeg("-i", str(src), "-an", "-vf",
                  f"scale=160:-2,select='gt(scene,{threshold})',showinfo", "-f", "null", "-")
    return [float(m.group(1)) for m in re.finditer(r"pts_time:([\d.]+)", proc.stderr)]


def loudness(src: Path) -> dict:
    """Integrated loudness (LUFS), true peak and LRA via the loudnorm analysis pass."""
    proc = ffmpeg("-i", str(src), "-vn", "-af", "loudnorm=I=-14:TP=-1.5:LRA=11:print_format=json",
                  "-f", "null", "-")
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", proc.stderr, re.S)
    if not m:
        return {}
    d = json.loads(m.group(0))
    def f(k):
        try:
            return float(d[k])
        except (KeyError, ValueError):
            return None
    return {"integrated": f("input_i"), "true_peak": f("input_tp"), "lra": f("input_lra")}


def black_and_freeze(src: Path, min_s: float = 1.0) -> dict:
    proc = ffmpeg("-i", str(src), "-an", "-vf",
                  f"blackdetect=d={min_s}:pic_th=0.98,freezedetect=n=0.003:d={min_s}",
                  "-f", "null", "-")
    blacks = [(float(a), float(b)) for a, b in
              re.findall(r"black_start:([\d.]+) black_end:([\d.]+)", proc.stderr)]
    freezes = [float(x) for x in re.findall(r"freeze_duration: ([\d.]+)", proc.stderr)]
    return {"black": blacks, "freeze_durations": freezes}


def dark_fraction(src: Path, threshold: float = 22.0, fps: float = 2.0) -> float:
    """Share of sampled frames whose centre band (where the picture sits in a 9:16 render)
    is near black. Catches a dark camera feed that stream overlays hide from blackdetect."""
    proc = ffmpeg("-i", str(src), "-an", "-vf",
                  f"fps={fps},crop=iw/2:ih/6:iw/4:ih*5/12,signalstats,"
                  f"metadata=print:key=lavfi.signalstats.YAVG", "-f", "null", "-")
    vals = [float(x) for x in re.findall(r"lavfi\.signalstats\.YAVG=([\d.]+)", proc.stderr)]
    return round(sum(v < threshold for v in vals) / len(vals), 3) if vals else 0.0


def gray_frames(src: Path, times: list[float], w: int, h: int) -> list[bytes]:
    """Tiny grayscale frames as raw bytes (w*h each) at the given timestamps."""
    out = []
    for t in times:
        proc = subprocess.run(
            [_bin("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", "error", "-ss", f"{t:.3f}",
             "-i", str(src), "-frames:v", "1", "-vf", f"scale={w}:{h}:flags=area,format=gray",
             "-f", "rawvideo", "-"], capture_output=True)
        if proc.returncode == 0 and len(proc.stdout) >= w * h:
            out.append(proc.stdout[: w * h])
    return out


def dhash(src: Path, samples: int = 4) -> str | None:
    """Perceptual difference hash over a few frames, hex. Robust to re-encodes and small crops."""
    p = probe(src)
    if p.duration <= 0:
        return None
    times = [p.duration * (i + 1) / (samples + 1) for i in range(samples)]
    bits = []
    for frame in gray_frames(src, times, 9, 8):
        for row in range(8):
            for col in range(8):
                bits.append(1 if frame[row * 9 + col] > frame[row * 9 + col + 1] else 0)
    if not bits:
        return None
    return f"{int(''.join(map(str, bits)), 2):0{len(bits) // 4}x}"


def hamming_hex(a: str, b: str) -> int:
    if len(a) != len(b):
        return 1 << 30
    return bin(int(a, 16) ^ int(b, 16)).count("1")
