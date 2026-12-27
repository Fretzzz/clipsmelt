"""S3 Ingest: fetch campaign-provided footage with a recorded permission basis (plan §6, §13 #8).

No platform ripping: URLs on YouTube/TikTok/Instagram/Twitch/X/Kick are refused outright.
Allowed: local files the campaign gave you, direct HTTPS file links, Dropbox and Google
Drive share links provided by the campaign.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import audit
from .media import ffmpeg as ff
from .media import transcribe as tr
from .models import Campaign, SourceAsset, utcnow
from .policy import check_ingest
from .storage import LocalStorage, storage

BLOCKED_HOSTS = ("youtube.com", "youtu.be", "tiktok.com", "instagram.com", "twitch.tv",
                 "twitter.com", "x.com", "kick.com", "facebook.com", "fb.watch")


class IngestRefused(Exception):
    pass


def _is_blocked(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in BLOCKED_HOSTS)


def direct_download_url(url: str) -> str:
    u = urlparse(url)
    host = (u.hostname or "").lower()
    if host.endswith("dropbox.com"):
        return re.sub(r"([?&])dl=0", r"\1dl=1", url) if "dl=0" in url else (
            url + ("&" if "?" in url else "?") + "dl=1")
    if host == "drive.google.com":
        m = re.search(r"/file/d/([^/]+)", u.path)
        fid = m.group(1) if m else (parse_qs(u.query).get("id") or [None])[0]
        if fid:
            return f"https://drive.usercontent.google.com/download?id={fid}&export=download&confirm=t"
    return url


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _download(url: str, dst: Path) -> None:
    import httpx
    with httpx.stream("GET", direct_download_url(url), follow_redirects=True, timeout=120,
                      headers={"User-Agent": "clipagent/0.1 (operator tool)"}) as r:
        r.raise_for_status()
        ctype = r.headers.get("content-type", "")
        if ctype.startswith("text/html"):
            head = next(r.iter_text(), "")[:4000]
            if "Quota exceeded" in head or "Too many users" in head:
                raise IngestRefused(f"{url}: Google Drive's download quota for this shared file "
                                    f"is used up (too many downloads). Retrying on the next tick; "
                                    f"or download it in a browser signed in to Google and put "
                                    f"the local path in the campaign file.")
            raise IngestRefused(f"{url} returned a web page, not a video file. Ask the campaign "
                                f"for a direct file link.")
        with dst.open("wb") as f:
            for chunk in r.iter_bytes(1 << 20):
                f.write(chunk)


def ingest_source(s: Session, c: Campaign, src: dict, st: LocalStorage | None = None,
                  log=print) -> SourceAsset | None:
    st = st or storage()
    loc = src.get("location")
    basis, evidence = src.get("permission_basis"), src.get("permission_evidence")
    if not loc:
        raise IngestRefused("source has no location")
    d = check_ingest(s, c, basis, evidence)
    if not d.ok:
        audit.request_approval(s, "campaign", c.id, "PERMISSION",
                               f"Source {loc}: {d.reason}")
        raise IngestRefused(d.reason)
    if "://" in loc and _is_blocked(loc):
        raise IngestRefused(f"{loc}: downloading from social platforms is not allowed. Ask the "
                            f"campaign for the raw file (Drive/Dropbox/direct link).")
    existing = s.scalars(select(SourceAsset).where(SourceAsset.campaign_id == c.id,
                                                   SourceAsset.origin_url == loc)).first()
    if existing and existing.ingested_at:
        return existing

    staged = None
    if "://" in loc:
        # Download before touching the database: a long download inside an open write
        # transaction locks SQLite for everyone else (dashboard, posting).
        import hashlib
        suffix = Path(urlparse(loc).path).suffix or ".mp4"
        if suffix.lower() not in (".mp4", ".mov", ".mkv", ".webm", ".m4v"):
            suffix = ".mp4"
        staged = st.dir("incoming") / (hashlib.sha1(loc.encode()).hexdigest()[:16] + suffix)
        if not staged.exists():
            log(f"downloading {loc}")
            part = staged.with_suffix(staged.suffix + ".part")
            _download(loc, part)
            part.replace(staged)

    asset = existing or SourceAsset(campaign_id=c.id, origin_url=loc, permission_basis=basis,
                                    permission_evidence=evidence)
    s.add(asset)
    s.flush()
    folder = st.dir(f"assets/{asset.id}")
    if staged is not None:
        dst = folder / f"source{staged.suffix}"
        staged.replace(dst)
    else:
        p = Path(loc)
        if not p.exists():
            raise IngestRefused(f"file not found: {loc}")
        dst = folder / f"source{p.suffix.lower() or '.mp4'}"
        st.put_file(p, st.key_for(dst))
    digest = sha256_file(dst)
    dup = s.scalars(select(SourceAsset).where(SourceAsset.campaign_id == c.id,
                                              SourceAsset.sha256 == digest,
                                              SourceAsset.id != asset.id)).first()
    if dup:
        st.delete_prefix(f"assets/{asset.id}")
        s.delete(asset)
        log(f"  same file already ingested as asset {dup.id}")
        return dup
    pr = ff.probe(dst)
    asset.sha256, asset.storage_key = digest, st.key_for(dst)
    asset.duration_s, asset.width, asset.height = pr.duration, pr.width, pr.height
    asset.ingested_at = utcnow()
    if src.get("transcript"):
        t = tr.load_subtitles(Path(src["transcript"]), c.language)
        tkey = f"assets/{asset.id}/transcript.json"
        tr.save(t, st.path(tkey))
        asset.transcript_key, asset.language = tkey, t.get("language")
    audit.log(s, "worker:ingest", "asset", asset.id, "asset.ingested", campaign=str(c.id),
              basis=basis, sha256=digest, duration=pr.duration)
    log(f"  ingested {dst.name}: {pr.duration:.0f}s {pr.width}x{pr.height}")
    return asset


def ingest_campaign(s: Session, c: Campaign, log=print) -> list[SourceAsset]:
    out = []
    for src in (c.rules_json or {}).get("sources", []):
        try:
            a = ingest_source(s, c, src, log=log)
            if a:
                out.append(a)
        except IngestRefused as e:
            log(f"  refused: {e}")
            audit.log(s, "worker:ingest", "campaign", c.id, "ingest.refused",
                      location=src.get("location"), reason=str(e))
    return out
