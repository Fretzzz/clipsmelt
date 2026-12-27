"""Submit a published post in Content Rewards the way you would: open the campaign, press Submit clip,
paste the link, tick "I've read the requirements", press Submit clip.

There is no Content Rewards API for this (checked Dec 2026) and their terms neither allow nor forbid a
tool doing it, so it only runs after you switch it on. It uses the sign-in you made yourself with
`agent cr-login`; it never types a password. If the site shows a human check, or asks to sign in, it
stops and tells you instead of trying to get past it.
"""
from __future__ import annotations

import re
import time
from datetime import timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import audit, vault
from .db import session_scope
from .models import Campaign, PlatformAccount, Post, Submission, SystemFlag, utcnow
from .notifier import notify
from .policy import is_halted

HOME = "https://contentrewards.com/c/home"
WINDOW = timedelta(minutes=30)          # their rule: submit within 30 minutes of posting
MAX_TRIES = 4
NEEDS_LOGIN = "cr_login_needed"


class NeedsYou(RuntimeError):
    """Signed out, or a human check: only you can continue."""


class SubmitRefused(RuntimeError):
    """Content Rewards said no to this link; trying again won't change it."""


# ------------------------------------------------------------------ the page

def _guard(page) -> None:
    title = (page.title() or "").lower()
    if "just a moment" in title or page.locator("iframe[src*='challenges.cloudflare.com'], iframe[src*='captcha']").count():
        raise NeedsYou("Content Rewards is asking to prove you're human")
    if re.search(r"/(login|sign-?in|auth)\b", page.url):
        raise NeedsYou("signed out of Content Rewards")


def submit_on_page(page, campaign_url: str, post_url: str, wait_ms: int = 30000) -> str:
    """Drive the form. Returns what the site said. Raises NeedsYou / SubmitRefused / anything else = temporary."""
    page.goto(campaign_url, wait_until="domcontentloaded", timeout=60000)
    _guard(page)
    opener = page.get_by_role("button", name="Submit clip", exact=True).first
    try:
        opener.wait_for(state="visible", timeout=wait_ms)
    except Exception:
        _guard(page)
        if page.get_by_role("link", name=re.compile(r"^(log|sign) ?in$", re.I)).count() \
                or page.get_by_role("button", name=re.compile(r"^((log|sign) ?in|join.*)$", re.I)).count():
            raise NeedsYou("signed out of Content Rewards, or this campaign isn't joined")
        raise
    form = page.get_by_role("dialog", name="Submit clip")
    for _ in range(4):                       # the button does nothing until the page has finished loading
        opener.click()
        try:
            form.wait_for(state="visible", timeout=4000)
            break
        except Exception:
            continue
    else:
        raise RuntimeError("the Submit clip form did not open")
    form.get_by_label("Clip link").fill(post_url)
    form.get_by_role("checkbox").check(force=True)
    page.wait_for_timeout(1500)              # the site checks the link as you paste it
    before = form.inner_text()
    form.get_by_role("button", name="Submit clip", exact=True).click(timeout=wait_ms)
    end = time.monotonic() + wait_ms / 1000
    while time.monotonic() < end:
        _guard(page)
        if not form.is_visible():
            return "submitted"
        # only what appeared after the click: the form's own help text also says "already submitted"
        fresh = [ln.strip() for ln in form.inner_text().splitlines() if ln.strip() and ln.strip() not in before]
        said = "\n".join(fresh)
        if re.search(r"already (been )?submitted\b", said, re.I):
            return "already submitted"
        if re.search(r"\b(clip submitted|submission received|submitted!)", said, re.I):
            return "submitted"
        bad = next((ln for ln in fresh if re.search(
            r"can't|cannot|couldn't|not (linked|found|eligible|public)|too old|expired|invalid|must|failed|error|only", ln, re.I)), None)
        if bad:
            raise SubmitRefused(bad[:300])
        page.wait_for_timeout(500)
    raise RuntimeError("no answer from the Submit clip form")


def _browser(p, headless: bool):
    try:
        return p.chromium.launch(headless=headless)
    except Exception:
        return p.chromium.launch(headless=headless, channel="chrome")       # your installed Chrome


def submit(state: dict, campaign_url: str, post_url: str) -> tuple[str, dict]:
    """-> (what the site said, refreshed sign-in to keep)."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = _browser(p, headless=True)
        try:
            ctx = b.new_context(storage_state=state, viewport={"width": 1280, "height": 900})
            said = submit_on_page(ctx.new_page(), campaign_url, post_url)
            return said, ctx.storage_state()
        finally:
            b.close()


def _signed_in(page) -> bool:
    try:
        page.wait_for_timeout(500)
        return bool(re.match(r"https://([\w-]+\.)?contentrewards\.com/", page.url) and "/login" not in page.url
                    and page.locator("a[href='/c/earnings']").count())
    except Exception:                        # closing or still loading
        return False


def sign_in(log=print, minutes: int = 10, keep=None) -> None:
    """Open a normal browser window for you to sign in; keep the session once you're in."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = _browser(p, headless=False)
        try:
            ctx = b.new_context()
            page = ctx.new_page()
            page.goto(HOME)
            page.bring_to_front()
            log("Sign in to Content Rewards in the window that just opened. I'll notice when you're in.")
            end = time.monotonic() + minutes * 60
            while time.monotonic() < end:
                time.sleep(1)
                if not ctx.pages:
                    raise RuntimeError("the window was closed before the sign-in finished; nothing was saved")
                if any(_signed_in(pg) for pg in ctx.pages):
                    state = ctx.storage_state()
                    if keep:
                        keep(state)
                    else:
                        with session_scope() as s:
                            save_session(s, state)
                    log("Signed in and saved.")
                    return
            raise RuntimeError("no sign-in within the time limit; run it again when ready")
        finally:
            b.close()


def save_session(s: Session, state: dict) -> None:
    keep = [c for c in state.get("cookies", []) if re.search(r"(^|\.)(contentrewards\.com|whop\.com)$", c.get("domain", "").lstrip("."))]
    origins = [o for o in state.get("origins", []) if re.search(r"//([\w-]+\.)*(contentrewards|whop)\.com", o.get("origin", ""))]
    vault.put(s, "cr_session", {"cookies": keep, "origins": origins})       # nothing from Google, Discord, ...
    f = s.get(SystemFlag, NEEDS_LOGIN)
    if f:
        s.delete(f)
    audit.log(s, "operator", "system", None, "cr.session_saved")


# ------------------------------------------------------------------ what's due

def ready(s: Session) -> bool:
    """Can posts be submitted without you?"""
    from .autopilot import settings
    return bool(settings(s)["submit"] and vault.has(s, "cr_session") and not s.get(SystemFlag, NEEDS_LOGIN))


def due(s: Session, now=None) -> list[Submission]:
    now = now or utcnow()
    out = []
    for sub in s.scalars(select(Submission).where(Submission.status == "PENDING")).all():
        post = s.get(Post, sub.post_id)
        at = post.published_at if post.published_at is None or post.published_at.tzinfo else post.published_at.replace(tzinfo=timezone.utc)
        auto = (sub.pack or {}).get("auto") or {}
        if at and now - at < WINDOW and auto.get("tries", 0) < MAX_TRIES and not auto.get("stopped") and post.url and post.mode != "dry_run":
            out.append(sub)
    return out


def run_due(log=print, now=None, send=submit) -> int:
    """Submit everything published in the last half hour. Returns how many went in."""
    from .submission import confirm_submitted
    with session_scope() as s:
        if is_halted(s) or not ready(s):
            return 0
        ids = [x.id for x in due(s, now)]
    done = 0
    for sid in ids:
        with session_scope() as s:
            sub = s.get(Submission, sid)
            post, camp = s.get(Post, sub.post_id), s.get(Campaign, sub.campaign_id)
            state, where, link, title = vault.get(s, "cr_session"), camp.url, post.url, camp.title
            auto = dict((sub.pack or {}).get("auto") or {})
            auto["tries"] = auto.get("tries", 0) + 1
            sub.pack = {**(sub.pack or {}), "auto": auto}        # counted before trying, so a crash can't loop
        said, err, stop = None, None, False
        try:
            said, state = send(state, where, link)
        except NeedsYou as e:
            err, stop = str(e), True
            with session_scope() as s:
                s.merge(SystemFlag(key=NEEDS_LOGIN, value={"why": err, "at": utcnow().isoformat()}))
        except SubmitRefused as e:
            err, stop = f"Content Rewards refused it: {e}", True
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"[:300]
        with session_scope() as s:
            sub = s.get(Submission, sid)
            if said:
                vault.put(s, "cr_session", state)
                sub.pack = {**sub.pack, "auto": {**sub.pack["auto"], "said": said}}
                confirm_submitted(s, sub, True, "agent:cr-submit", method="assisted")
                done += 1
                log(f"  submitted {link} to '{title}': {said}")
                notify("info", f"Submitted to '{title}' in Content Rewards.", link)
                continue
            last = stop or sub.pack["auto"]["tries"] >= MAX_TRIES
            sub.pack = {**sub.pack, "auto": {**sub.pack["auto"], "error": err, "stopped": last}}
            log(f"  submit failed for {link}: {err}")
            if last:
                notify("error", f"Couldn't submit this post to '{title}': {err}. Submit it yourself within "
                                f"30 minutes of posting: open {where} and paste {link}", link)
        if stop and isinstance(err, str) and "refused" not in err:
            break                                                # signed out: the rest would fail the same way
    return done
