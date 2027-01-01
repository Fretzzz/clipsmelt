"""Look at Content Rewards once an hour: which posts were approved or rejected, and did a brand write back?

A rejection can be appealed once, and only for a limited time, so it must not go unnoticed. This only reads:
it opens your own submissions and support pages with the sign-in from `agent cr-login` and listens to the data
those pages load. It never answers, appeals or opens a conversation (that would mark it as read).
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import select

from . import audit, submission, vault
from .analytics import _toast
from .cr_submit import NEEDS_LOGIN, _browser, _guard
from .db import session_scope
from .models import Campaign, Clip, Post, Submission, SystemFlag, utcnow
from .notifier import notify
from .transitions import try_transition

EVERY = timedelta(hours=1)
SITE = "https://contentrewards.com"
SUPPORT = SITE + "/c/support"
ACTOR = "agent:cr-watch"
KIND = "REPLY"
TELL_AFTER = 6                          # failed looks in a row before you hear about it
_LAST, _SEEN, _FAILS = "last_run:cr_watch", "cr_watch:replies", "cr_watch:fails"


def video_key(url: str | None) -> str | None:
    """The same video however its link is written: watch?v=ID, shorts/ID, reel/ID."""
    u = urlsplit(url or "")
    v = parse_qs(u.query).get("v")
    if v:
        return v[0]
    parts = [p for p in u.path.split("/") if p]
    return parts[-1] if parts else None


def fetch(state: dict) -> dict:
    """{'approved': [...], 'rejected': [...], 'cases': [...], 'threads': [...]} as the site's own pages load them."""
    from playwright.sync_api import sync_playwright
    wanted = {"approved": ("/api/submission/submissions", "status", "approved"), "rejected": ("/api/submission/submissions", "status", "rejected"),
              "cases": ("/api/submission/appeals/cases", "tab", "inbox"), "threads": ("/api/platform/support-threads", "scope", "creator")}

    def is_(name):
        path, key, value = wanted[name]
        return lambda r: urlsplit(r.url).path == path and parse_qs(urlsplit(r.url).query).get(key) == [value] and r.ok
    out = {}
    with sync_playwright() as p:
        b = _browser(p, headless=True)
        try:
            page = b.new_context(storage_state=state, viewport={"width": 1280, "height": 900}).new_page()
            page.set_default_timeout(20000)
            page.route(re.compile(r"/api/platform/support-threads/[0-9a-f-]{36}"), lambda r: r.abort())     # leave conversations unread
            page.goto(SITE + "/c/submissions", wait_until="domcontentloaded", timeout=60000)
            _guard(page)
            for name in ("approved", "rejected"):
                tab = page.get_by_text(name.capitalize(), exact=True).locator("visible=true").first
                try:
                    tab.wait_for()
                except Exception:
                    _guard(page)                             # sent to the sign-in page after loading
                    raise
                with page.expect_response(is_(name)) as r:
                    tab.click()
                out[name] = r.value.json()["data"]
            with page.expect_response(is_("cases")) as cases, page.expect_response(is_("threads")) as threads:
                page.goto(SUPPORT, wait_until="domcontentloaded", timeout=60000)
            out["cases"], out["threads"] = cases.value.json()["data"], threads.value.json()["data"]
        finally:
            b.close()
    return out


def apply(s, seen: dict) -> list[tuple[str, str]]:
    """Record what's new. Returns (title, text) for each thing you should hear about."""
    subs = {}
    for x in s.scalars(select(Submission)).all():
        subs.setdefault(video_key(s.get(Post, x.post_id).url), x)
    case = {video_key(c["subject"]["clip"]["postUrl"]): c for c in seen["cases"] if c.get("grounds") == "rejection" and (c["subject"].get("clip"))}
    news = []
    for item, outcome in [(i, "REJECTED") for i in seen["rejected"]] + [(i, "APPROVED") for i in seen["approved"]]:
        post = item["socialMediaPost"]
        key = video_key(post["postUrl"])
        sub = subs.get(key)
        # an appeal of yours stays an appeal until it is approved; results you recorded yourself stay as they are
        if not sub or sub.status not in {"REJECTED": ("SUBMITTED", "APPROVED"), "APPROVED": ("SUBMITTED", "REJECTED", "APPEALED", "CLOSED")}[outcome]:
            continue
        clip = s.get(Clip, s.get(Post, sub.post_id).clip_id)
        views = int(post.get("views") or 0)
        if outcome == "REJECTED":
            c = case.get(key) or {}
            reason = ((c.get("decision") or {}).get("reason") or "no reason given").strip()
            if c.get("appealableUntil") and (c.get("capabilities") or {}).get("canAppeal"):
                until = datetime.fromisoformat(c["appealableUntil"].replace("Z", "+00:00")).astimezone()
                reason += f" (you can appeal until {until:%d %b})"
            submission.record_review(s, sub, outcome, " ".join(reason.split()), views, actor=ACTOR)
            news.append(("ClipSmelt: a clip was rejected", f"'{clip.title}' ({item['campaignName']}): {' '.join(reason.split())}"))
        else:
            if clip.state == "REJECTED":                     # they changed their mind
                try_transition(s, clip, "APPEALED", ACTOR)
            submission.record_review(s, sub, outcome, views=views, actor=ACTOR)
            a = audit.open_approval(s, "submission", sub.id, "APPEAL")
            if a:
                audit.decide_approval(s, a, "approved", ACTOR, "approved after all")
            news.append(("ClipSmelt: a clip was approved", f"'{clip.title}' ({item['campaignName']})"))

    flag = s.get(SystemFlag, _SEEN)
    before = dict(flag.value) if flag else {}
    now = dict(before)
    for t in seen["threads"]:
        camp = s.scalars(select(Campaign).where(Campaign.external_id == t["campaignId"])).first()
        if t.get("lastMessageRole") == "creator":            # you answered
            if camp:
                read(s, camp, ACTOR)
        elif t.get("lastMessageRole") == "org" and before.get(t["id"]) != t["lastMessageAt"]:      # a chat can be empty
            text = " ".join((t.get("lastMessagePreview") or "").split())
            name = (t.get("subject") or {}).get("campaignName") or "Content Rewards"
            news.append((f"ClipSmelt: {name} wrote to you", text))
            if camp:
                read(s, camp, ACTOR)                         # a newer message replaces the card of an older one
                s.flush()
                audit.request_approval(s, "campaign", camp.id, KIND, f"{name}: {text}")
        now[t["id"]] = t["lastMessageAt"]
    s.merge(SystemFlag(key=_SEEN, value=now))
    return news


def read(s, campaign: Campaign, actor: str = "operator") -> None:
    a = audit.open_approval(s, "campaign", campaign.id, KIND)
    if a:
        audit.decide_approval(s, a, "approved", actor, "seen")


def run_once(now: datetime | None = None, log=print, fetch=fetch, force: bool = False) -> int:
    """Look, at most hourly. Returns how many new things there were."""
    now = now or utcnow()
    with session_scope() as s:
        last = s.get(SystemFlag, _LAST)
        if not force and last and now - datetime.fromisoformat(last.value["at"]) < EVERY:
            return 0
        if not vault.has(s, "cr_session") or s.get(SystemFlag, NEEDS_LOGIN):
            return 0                                         # the dashboard already asks you to sign in
        s.merge(SystemFlag(key=_LAST, value={"at": now.isoformat()}))
        state = vault.get(s, "cr_session")
    try:
        seen = fetch(state)                                  # slow: must not hold the database
        with session_scope() as s:
            news = apply(s, seen)
            s.merge(SystemFlag(key=_FAILS, value={"n": 0}))
    except Exception as e:  # noqa: BLE001
        why = f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"[:200]
        with session_scope() as s:
            f = s.get(SystemFlag, _FAILS)
            n = (f.value["n"] if f else 0) + 1
            s.merge(SystemFlag(key=_FAILS, value={"n": n}))
        log(f"  couldn't check Content Rewards for results ({n} in a row): {why}")
        if n == TELL_AFTER:
            notify("warn", f"Can't check Content Rewards for rejections and replies: {why}", SUPPORT)
            _toast("ClipSmelt can't check your results", "Look at Content Rewards yourself: a rejection or reply may be waiting.")
        return 0
    for title, text in news:
        log(f"  {title.removeprefix('ClipSmelt: ')}: {text}")
        notify("warn", f"{title.removeprefix('ClipSmelt: ')}: {text}", SUPPORT)
    if len(news) == 1:
        _toast(*news[0])
    elif news:
        _toast(f"ClipSmelt: {len(news)} updates from Content Rewards", " | ".join(x for _, x in news)[:250])
    return len(news)
