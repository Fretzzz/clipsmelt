"""Look for campaigns: a ranked shortlist the operator says yes or no to.

Where suggestions come from (plan §6, in this order; no automated scraping of CR):
  1. an official feed, if CR ever offers one (DISCOVERY_FEED_URL)
  2. the operator pastes a campaign link on the dashboard
  3. Claude reads the CR directory on the operator's request and imports what it found
     (`agent discover import <file.json>`)

Suggested campaigns stay DISCOVERED until the operator decides:
  "Go with it"   -> QUALIFIED -> JOIN_PENDING (join it in CR, then press "I joined")
  "Not this one" -> FILTERED_OUT, remembered so it is not suggested again
Fit details live in rules_json["discovery"] (not part of the rules hash).
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import audit, campaigns
from .models import Campaign, PlatformAccount
from .transitions import transition

# what the operator's accounts post about -> words that show a campaign fits it
NICHE_WORDS = {
    "gaming": {"gaming", "game", "gameplay", "streamer", "stream", "twitch", "kick", "esports", "roblox", "fortnite",
               "call of duty", "minecraft", "gta", "pokemon", "trailer", "rpg", "shooter", "playstation", "xbox"},
}


def _disc(c: Campaign) -> dict:
    return dict((c.rules_json or {}).get("discovery") or {})


def _set_disc(c: Campaign, **kw) -> None:
    rules = dict(c.rules_json or {})
    rules["discovery"] = {**(rules.get("discovery") or {}), **kw}
    c.rules_json = rules


def is_suggestion(c: Campaign) -> bool:
    return bool((c.rules_json or {}).get("discovery"))


def _accounts(s: Session) -> list[PlatformAccount]:
    return s.scalars(select(PlatformAccount).where(PlatformAccount.state.notin_(("SUSPENDED", "RETIRED")))).all()


def fit(c: Campaign, accounts: list[PlatformAccount], now: datetime | None = None) -> dict:
    """-> {score 0-100, pros, cons, blockers}. Plain-language reasons for the dashboard."""
    now = now or datetime.now(timezone.utc)
    d = _disc(c)
    pros, cons, blockers = [], [], []
    pts = 0.0

    ready = {a.platform for a in accounts if a.state == "ACTIVE" and a.cr_linked_verified}
    setting_up = {a.platform for a in accounts} - ready
    plats = set(c.platforms or [])
    if plats & ready:
        pts += 20
        pros.append(f"Pays on {', '.join(sorted(plats & ready))}, where you have a verified account")
    elif plats & setting_up:
        pts += 8
        cons.append(f"Only {', '.join(sorted(plats & setting_up))}: that account is still being set up")
    else:
        blockers.append(f"Only pays on {', '.join(sorted(plats)) or 'unknown platforms'}; you have no account there")

    cpm = (c.cpm_cents or 0) / 100
    if d.get("pool_usd"):
        pts += 10
        cons.append(f"Prize pool (${d['pool_usd']:,.0f}) split by views: pay depends on how others do")
    elif cpm:
        pts += min(cpm / 2.5, 1) * 25
        (pros if cpm >= 1.5 else cons).append(f"${cpm:.2f} per 1,000 views")

    left = (c.budget_remaining_cents or 0) / 100
    total = (c.budget_total_cents or 0) / 100
    if total:
        pts += min(left / 5000, 1) * 15
        if left < 500:
            cons.append(f"Almost spent: ${left:,.0f} of ${total:,.0f} left")
        else:
            pros.append(f"${left:,.0f} of ${total:,.0f} budget still open")
    creators = c.creators_count or 0
    if total and creators:
        per = left / creators
        pts += min(per / 60, 1) * 10
        if per < 5:
            cons.append(f"Crowded: {creators} clippers sharing what's left")
        elif creators < 150:
            pros.append(f"Only {creators} clippers so far")

    countries = d.get("paid_countries")
    if countries == "all":
        pts += 15
        pros.append("Pays for views from every country")
    elif countries:
        cons.append(f"Only pays for views from {countries}: views from anywhere else earn $0")
    if d.get("unpaid_countries"):
        cons.append(f"No pay for views from {d['unpaid_countries']}")
        pts += 8

    niches = {n for a in accounts for n in (a.niche or [])}
    text = " ".join([c.title or "", c.niche or "", d.get("category", ""), d.get("summary", "")]).lower()
    if any(w in text for n in niches for w in NICHE_WORDS.get(n, {n})):
        pts += 10
        pros.append(f"Matches your {'/'.join(sorted(niches))} channels")
    elif niches:
        cons.append(f"Off-niche for your {'/'.join(sorted(niches))} channels")

    if d.get("footage") == "provided":
        pts += 5
        pros.append("Footage is provided by the campaign")
    if d.get("note"):
        cons.append(d["note"])

    cap = 100
    if countries and countries != "all":
        cap = 65     # small channels rarely have a mostly-US audience: views elsewhere earn nothing here
    score = 0 if blockers else int(round(min(pts, cap)))
    return {"score": score, "pros": pros, "cons": cons, "blockers": blockers}


def suggestions(s: Session) -> list[dict]:
    accts = _accounts(s)
    out = []
    for c in s.scalars(select(Campaign).where(Campaign.state.in_(("DISCOVERED", "FILTERED_OUT")))).all():
        d = _disc(c)
        if not d or d.get("skipped"):
            continue
        f = fit(c, accts)
        out.append({"id": str(c.id), "title": c.title, "brand": c.brand, "url": c.url, "state": c.state,
                    "cpm_usd": (c.cpm_cents or 0) / 100 or None, "platforms": c.platforms,
                    "budget_left_usd": (c.budget_remaining_cents or 0) / 100 or None,
                    "budget_total_usd": (c.budget_total_cents or 0) / 100 or None,
                    "creators": c.creators_count, "discovery": d, **f})
    return sorted(out, key=lambda x: -x["score"])


def import_suggestions(s: Session, items: list[dict], source: str, actor: str = "operator") -> list[tuple[Campaign, str]]:
    found_at = datetime.now(timezone.utc).isoformat(timespec="minutes")
    out = []
    for raw in items:
        raw = dict(raw)
        disc = {**(raw.pop("discovery", None) or {}), "source": source, "found_at": found_at}
        raw.setdefault("rules", {})
        existing = s.scalars(select(Campaign).where(Campaign.external_id == str(raw["external_id"]))).first()
        if existing and existing.rules_json.get("discovery", {}).get("skipped"):
            disc["skipped"] = True
        if existing and not is_suggestion(existing) and existing.state != "DISCOVERED":
            out.append((existing, "already tracked"))
            continue
        raw["rules"] = {**raw["rules"], "discovery": disc}
        c, what = campaigns.upsert(s, raw, actor=actor)
        out.append((c, what))
    return out


def add_link(s: Session, url: str, note: str = "", actor: str = "operator") -> Campaign:
    u = urlparse(url.strip())
    if u.scheme != "https" or not u.netloc:
        raise ValueError("paste the full https:// link to the campaign")
    ext = (re.findall(r"[0-9a-f]{8}-[0-9a-f-]{27}", u.path) or [u.path.rstrip("/").split("/")[-1] or u.netloc])[0]
    raw = {"external_id": ext, "url": url.strip(), "title": f"Pasted campaign ({u.netloc})",
           "discovery": {"summary": note, "note": "Details not filled in yet: ask Claude to read this campaign"}}
    return import_suggestions(s, [raw], "pasted link", actor)[0][0]


def go(s: Session, c: Campaign, actor: str = "operator") -> str:
    if c.state not in ("DISCOVERED", "FILTERED_OUT"):
        raise ValueError(f"campaign is {c.state}")
    transition(s, c, "QUALIFIED", actor, reason="operator picked it from suggestions")
    transition(s, c, "JOIN_PENDING", actor)
    _set_disc(c, decided="go")
    audit.request_approval(s, "campaign", c.id, "TERMS",
                           f"Join '{c.title}' in Content Rewards and accept its terms, then press I joined.")
    return c.state


def skip(s: Session, c: Campaign, reason: str = "", actor: str = "operator") -> str:
    if c.state == "DISCOVERED":
        transition(s, c, "FILTERED_OUT", actor, reason=reason or "operator said not this one")
    _set_disc(c, skipped=True, decided="skip", skip_reason=reason)
    return c.state


def refresh_from_feed(s: Session) -> str:
    url = os.environ.get("DISCOVERY_FEED_URL", "").strip()
    if not url:
        return ("No automatic campaign source is set up (Content Rewards has no official feed). "
                "Ask Claude to look for campaigns, or paste a campaign link.")
    items = list(campaigns.JsonFeedSource(url).list_active())
    res = import_suggestions(s, items, "feed", "worker:discovery")
    return f"{sum(1 for _, w in res if w == 'new')} new campaign(s) from the feed"
