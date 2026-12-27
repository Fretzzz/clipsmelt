"""Stop private things from being committed: keys, tokens, campaign briefs, media, databases.

    python scripts/check_public.py          staged files (what the pre-commit hook runs)
    python scripts/check_public.py --all    every tracked file

Words that are private to you (names, handles, emails) go in `.private-words`, one per line. That file is ignored by git.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRETS = {
    "Google client secret": r"GOCSPX-[\w-]{10,}",
    "Google client id": r"\d{8,}-[a-z0-9]{20,}\.apps\.googleusercontent",
    "Google API key": r"AIza[\w-]{30,}",
    "Google token": r"ya29\.[\w-]{20,}",
    "Anthropic key": r"sk-ant-[\w-]{12,}",
    "Meta token": r"\b(?:EAA|IGAA)[A-Za-z0-9]{40,}",
    "GitHub token": r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_\w{30,})",
    "Telegram token": r"\b\d{8,10}:[\w-]{35}\b",
    "private key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "filled-in setting": r"(?m)^(?:CLIPAGENT_KEK|DASHBOARD_TOKEN|[A-Z_]*(?:API_KEY|SECRET|BOT_TOKEN|PASSWORD))[ \t]*=[ \t]*[\w+/=.-]{12,}[ \t]*$",
}
FILES = re.compile(r"(^|/)(\.env(?!\.example$)[^/]*|server\.env|client_secret[^/]*|\.private-words)$|^var/|^campaigns/(?!TEMPLATE\.json$|README\.md$)"
                   r"|\.(db|sqlite\d?|db-wal|db-shm|mp4|mov|wav|mp3|pem|key)$", re.I)


def git(*args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, check=True).stdout


def problems(name: str, data: bytes, private: list[str]) -> list[str]:
    out = [f"{name}: this kind of file stays on your PC"] if FILES.search(name) else []
    text = data.decode("utf-8", "ignore")
    out += [f"{name}: looks like a {what}" for what, pattern in SECRETS.items() if re.search(pattern, text)]
    low = (name + "\n" + text).lower()
    return out + [f"{name}: contains one of your private words" for w in private if w in low][:1]


def main() -> int:
    words = ROOT / ".private-words"
    private = [w.strip().lower() for w in words.read_text(encoding="utf-8").splitlines() if w.strip()] if words.exists() else []
    listing = ["ls-files", "-z"] if "--all" in sys.argv else ["diff", "--cached", "--name-only", "--diff-filter=d", "-z"]
    names = [n for n in git(*listing).decode("utf-8").split("\0") if n]
    found = [p for n in names for p in problems(n, git("show", f":{n}"), private)]
    for p in found:
        print("BLOCKED", p, file=sys.stderr)
    if not found:
        print(f"{len(names)} files checked, nothing private")
    return bool(found)


if __name__ == "__main__":
    raise SystemExit(main())
