"""Move the agent from this PC to your own always-on server.

    python deploy/move.py check    root@SERVER     is this server suitable? changes nothing
    python deploy/move.py prepare  root@SERVER     install Docker, upload and build (the PC keeps working)
    python deploy/move.py switch   root@SERVER     stop here, copy the database, start there
    python deploy/move.py cr-login root@SERVER     sign in to Content Rewards in a window here, use it there

Run it with the project's Python (.venv). It connects with your normal ssh key, and asks before `switch`.
Uploads continue where they stopped if you run the same command again.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import shlex
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
REMOTE = "/opt/clip-agent"
ENV_FILE = ROOT / "deploy" / "server.env"
CARRY = ("CLIPAGENT_KEK", "CLIPAGENT_KEK_ID", "ANTHROPIC_API_KEY", "LLM_MODEL", "AUTONOMY_LEVEL", "DRY_RUN", "LIVE_PLATFORMS",
         "WHISPER_MODEL", "WHISPER_COMPUTE", "YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")
SKILL_SKIP = {".venv", ".git", ".platform.json", "__pycache__", "node_modules"}
MEDIA = ("assets", "clips")
BATCH = 150 * 2**20


def ssh(host: str, cmd: str, stdin=None, capture=True, check=True) -> str:
    r = subprocess.run(["ssh", "-o", "ServerAliveInterval=20", "-o", "ConnectTimeout=15", host, cmd], input=stdin,
                       stdout=subprocess.PIPE if capture else None)
    if check and r.returncode:
        raise SystemExit(f"The server command failed ({r.returncode}): {cmd.split()[0]} ...")
    return (r.stdout or b"").decode("utf-8", "replace").strip()


def read_env(path: Path) -> dict:
    out = {}
    for ln in path.read_text(encoding="utf-8").splitlines():
        if "=" in ln and not ln.lstrip().startswith("#"):
            k, v = ln.split("=", 1)
            out[k.strip()] = v.strip().strip('"')
    return out


def make_env(local: dict, old: dict, tz: str) -> str:
    """Settings for the server. Keeps an existing dashboard password so a second run doesn't lock you out."""
    vals = {k: local[k] for k in CARRY if local.get(k)}
    if not vals.get("CLIPAGENT_KEK"):
        raise SystemExit("CLIPAGENT_KEK is missing in .env; without it the server can't open your saved sign-ins")
    vals.update(DATA_DIR="/data", TZ=tz, CLIPAGENT_FINISH_INLINE="0",
                DASHBOARD_TOKEN=old.get("DASHBOARD_TOKEN") or secrets.token_urlsafe(24))
    return "".join(f"{k}={v}\n" for k, v in vals.items())


def facts(host: str) -> dict:
    raw = ssh(host, "uname -m; id -u; nproc; awk '/MemTotal/{print $2}' /proc/meminfo; df -Pk /opt | awk 'NR==2{print $4}'; "
                    ". /etc/os-release; echo $ID $VERSION_ID; curl -4fsS https://api.ipify.org || true").splitlines()
    return dict(arch=raw[0], uid=int(raw[1]), cpus=int(raw[2]), ram=int(raw[3]) / 2**20, disk=int(raw[4]) / 2**20,
                os=raw[5], ip=raw[6] if len(raw) > 6 else "")


def problems(f: dict) -> list[str]:
    return [m for bad, m in (
        (f["arch"] != "x86_64", f"it has an {f['arch']} processor; the video renderer needs x86-64 (Intel/AMD)"),
        (f["uid"] != 0, "sign in as root (root@...)"),
        (f["ram"] < 3.6, f"only {f['ram']:.1f} GB memory; take 8 GB"),
        (f["disk"] < 25, f"only {f['disk']:.0f} GB free disk; 40 GB or more is better"),
        (not f["os"].startswith(("ubuntu", "debian")), f"it runs {f['os']}; choose Ubuntu 24.04"),
    ) if bad]


def check(host: str) -> dict:
    f = facts(host)
    print(f"{f['os']}, {f['cpus']} CPUs, {f['ram']:.1f} GB memory, {f['disk']:.0f} GB free, address {f['ip'] or 'unknown'}")
    bad = problems(f)
    if bad:
        raise SystemExit("Not suitable: " + "; ".join(bad))
    if f["ram"] < 7.5 or f["cpus"] < 4:
        print("It will work, but final edits will be slow. 4 CPUs and 8 GB is better.")
    return f


def send_tar(host: str, files: list[tuple[Path, str]], dest: str) -> None:
    """Stream files into a folder on the server. Each one appears only once complete."""
    p = subprocess.Popen(["ssh", host, f"mkdir -p {dest} && tar -xf - -C {dest}"], stdin=subprocess.PIPE)
    with tarfile.open(fileobj=p.stdin, mode="w|", format=tarfile.PAX_FORMAT) as t:
        for src, name in files:
            t.add(src, name, recursive=False)
    p.stdin.close()
    if p.wait():
        raise SystemExit("The upload stopped. Run the same command again; it continues where it was.")


def code_files() -> list[tuple[Path, str]]:
    from clipagent.media.bold_edit import SKILL_DIR
    out = [(ROOT / n, n) for n in ("pyproject.toml", "README.md", ".dockerignore", "deploy/Dockerfile", "deploy/docker-compose.yml")]
    out += [(p, p.relative_to(ROOT).as_posix()) for p in sorted((ROOT / "clipagent").rglob("*"))
            if p.is_file() and "__pycache__" not in p.parts]
    out += [(p, "vendor/video-edit/" + p.relative_to(SKILL_DIR).as_posix()) for p in sorted(SKILL_DIR.rglob("*"))
            if p.is_file() and not SKILL_SKIP & set(p.relative_to(SKILL_DIR).parts)]
    return out


def missing_media(local: dict[str, int], listing: str) -> list[str]:
    there = {}
    for ln in listing.splitlines():
        size, _, name = ln.partition(" ")
        there[name] = int(size)
    return [n for n, size in sorted(local.items()) if there.get(n) != size]


def sync_media(host: str) -> None:
    from clipagent.config import get_settings
    media = get_settings().media_dir
    local = {p.relative_to(media).as_posix(): p.stat().st_size for d in MEDIA for p in (media / d).rglob("*") if p.is_file()}
    todo = missing_media(local, ssh(host, f"mkdir -p {REMOTE}/data/media && cd {REMOTE}/data/media && find . -type f -printf '%s %P\\n'"))
    total, sent = sum(local[n] for n in todo), 0
    print(f"Footage and clips: {len(todo)} files to send ({total / 2**30:.1f} GB)")
    batch, size = [], 0
    for i, n in enumerate(todo):
        batch.append((media / n, n))
        size += local[n]
        if size >= BATCH or i == len(todo) - 1:
            send_tar(host, batch, f"{REMOTE}/data/media")
            sent += size
            print(f"  {sent / max(total, 1):.0%}", flush=True)
            batch, size = [], 0


def prepare(host: str, domain: str | None, tz: str) -> None:
    f = check(host)
    name = domain or (f["ip"].replace(".", "-") + ".sslip.io" if f["ip"] else None)
    if not name:
        raise SystemExit("Couldn't find the server's public address; pass --domain")
    env = make_env(read_env(ROOT / ".env"), read_env(ENV_FILE) if ENV_FILE.exists() else {}, tz)
    ENV_FILE.write_text(env, encoding="utf-8", newline="\n")
    print("Installing Docker if needed ...")
    ssh(host, "command -v docker >/dev/null || (curl -fsSL https://get.docker.com | sh)", capture=False)
    print("Uploading the program ...")
    ssh(host, f"mkdir -p {REMOTE}/data && rm -rf {REMOTE}/clipagent {REMOTE}/vendor")
    send_tar(host, code_files(), REMOTE)
    ssh(host, f"umask 077; cat > {REMOTE}/deploy/server.env", stdin=env.encode())
    ssh(host, f"echo DASHBOARD_HOST={shlex.quote(name)} > {REMOTE}/deploy/.env")
    print("Building it there (several minutes the first time) ...")
    ssh(host, f"cd {REMOTE}/deploy && docker compose build", capture=False)
    sync_media(host)
    print(f"\nReady. Your dashboard will be https://{name}\nNow run: python deploy/move.py switch {host}")


def clean_copy(db: Path) -> None:
    """The server's copy must not carry this PC's "moved away" mark."""
    c = sqlite3.connect(db)
    c.execute("DELETE FROM system_flags WHERE key='moved_to_server'")
    c.commit()
    c.close()


def switch(host: str, yes: bool) -> None:
    from sqlalchemy import select
    from clipagent.backup import backup
    from clipagent.db import session_scope
    from clipagent.models import Post, SystemFlag, utcnow
    name = ssh(host, f"sed -n 's/^DASHBOARD_HOST=//p' {REMOTE}/deploy/.env")
    if ssh(host, f"test -e {REMOTE}/data/clipagent.db && echo yes || true"):
        raise SystemExit("The server already has a database. Replacing it could lose posts it made, so this stops here.")
    if not yes and input("Stop the agent on this PC for good and continue on the server? Type yes: ").strip().lower() != "yes":
        raise SystemExit("Nothing changed.")
    with session_scope() as s:
        s.merge(SystemFlag(key="moved_to_server", value={"to": name, "at": utcnow().isoformat()}))
    started = False
    try:
        for _ in range(40):                                # let a post that is being sent right now finish
            with session_scope() as s:
                busy = s.scalars(select(Post.id).where(Post.status.in_(("CLAIMED", "PUBLISHING")))).all()
            if not busy:
                break
            time.sleep(15)
        else:
            raise SystemExit("A post is still being sent. Try again in a few minutes.")
        sync_media(host)
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "clipagent.db"
            copy.write_bytes(Path(backup()).read_bytes())
            clean_copy(copy)
            send_tar(host, [(copy, "clipagent.db")], f"{REMOTE}/data/incoming-db")
        ssh(host, f"cd {REMOTE}/data && mv incoming-db/clipagent.db . && rmdir incoming-db && chown -R 1000:1000 {REMOTE}/data")
        started = True
        ssh(host, f"cd {REMOTE}/deploy && docker compose up -d", capture=False)
    except BaseException:
        if not started:                                    # the server never ran: this PC carries on as before
            with session_scope() as s:
                s.delete(s.get(SystemFlag, "moved_to_server"))
            print("Stopped before the server started, so this PC keeps working as before.")
        raise
    for _ in range(30):
        try:
            with urllib.request.urlopen(f"https://{name}/healthz", timeout=10) as r:
                if r.status == 200:
                    print(f"\nRunning at https://{name}\nThe dashboard password is DASHBOARD_TOKEN in {ENV_FILE}")
                    return
        except OSError:
            time.sleep(10)
    raise SystemExit(f"Started, but https://{name} isn't answering yet. See why with:\n"
                     f"  ssh {host} \"cd {REMOTE}/deploy && docker compose ps && docker compose logs --tail 50\"")


def cr_login(host: str) -> None:
    from clipagent.cr_submit import sign_in
    sign_in(keep=lambda state: print(ssh(
        host, f"cd {REMOTE}/deploy && docker compose exec -T poster agent cr-session-import", stdin=json.dumps(state).encode())))


def main() -> None:
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("step", choices=("check", "prepare", "switch", "cr-login"))
    a.add_argument("host", help="for example root@203.0.113.5")
    a.add_argument("--domain", help="your own domain pointing at the server (default: a free sslip.io address)")
    a.add_argument("--tz", default="Asia/Kolkata", help="your time zone, for posting hours")
    a.add_argument("--yes", action="store_true")
    o = a.parse_args()
    if o.host.startswith("-") or "@" not in o.host:
        a.error("give the server as user@address")
    os.chdir(ROOT)
    {"check": lambda: check(o.host), "prepare": lambda: prepare(o.host, o.domain, o.tz),
     "switch": lambda: switch(o.host, o.yes), "cr-login": lambda: cr_login(o.host)}[o.step]()


if __name__ == "__main__":
    main()
