"""Campaign intake, rule snapshots, rule-change detection, qualification (S1, S2)."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import audit, ranking
from .models import Campaign, CampaignRuleSnapshot, utcnow
from .transitions import transition

# Fields that, when changed, mean the operator must re-approve (H6).
RULE_FIELDS = ("platforms", "min_len_s", "max_len_s", "language", "requires_fan_page",
               "ai_allowed", "disclosure_required", "cpm_cents", "deadline_at", "rules")
# Keys inside rules that are our own editing choices, not the campaign's terms: changing them
# must not pause the campaign for a rules re-approval.
NON_RULE_KEYS = ("sources", "fit", "caption_font", "caption_accent", "look", "discovery",
                 "speech_filter", "caption_skip_words", "caption_words", "hashtags",
                 "caption_style", "autopilot_cautions", "fallback_titles", "ending_words",
                 "open_title", "cold_open", "card_auctions", "original_audio")   # edit settings, not brand rules


class CampaignSource(Protocol):
    """Discovery adapter. Order of preference (plan §6): official API/feed, pasted
    campaign files, low-rate polling of public pages (not built until terms are checked)."""
    name: str

    def list_active(self) -> Iterable[dict]: ...


class ManualFileSource:
    """The operator pastes a campaign: a JSON file per campaign (see examples/campaign.example.json)."""
    name = "manual"

    def __init__(self, paths: list[Path]):
        self.paths = paths

    def list_active(self) -> Iterable[dict]:
        for p in self.paths:
            data = json.loads(Path(p).read_text(encoding="utf-8"))
            data.setdefault("_base_dir", str(Path(p).resolve().parent))
            yield data


class JsonFeedSource:
    """An official JSON feed, if CR provides one (Phase 0 question A1). Expects a list of
    campaign dicts in the same shape as the manual files."""
    name = "feed"

    def __init__(self, url: str, user_agent: str = "clipagent/0.1 (+operator tool)"):
        self.url, self.ua = url, user_agent

    def list_active(self) -> Iterable[dict]:
        import httpx
        r = httpx.get(self.url, headers={"User-Agent": self.ua}, timeout=30)
        r.raise_for_status()
        yield from r.json()


def _cents(v) -> int | None:
    return None if v is None else int(round(float(v) * 100))


def _dt(v) -> datetime | None:
    if not v:
        return None
    d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def normalise(raw: dict) -> dict:
    rules = dict(raw.get("rules") or {})
    base = raw.get("_base_dir")
    sources = []
    for src in raw.get("sources") or []:
        src = dict(src)
        loc = src.get("location") or src.get("url") or src.get("path")
        if base and loc and "://" not in loc and not Path(loc).is_absolute():
            loc = str((Path(base) / loc).resolve())
        src["location"] = loc
        if src.get("transcript") and base and "://" not in src["transcript"] \
                and not Path(src["transcript"]).is_absolute():
            src["transcript"] = str((Path(base) / src["transcript"]).resolve())
        sources.append(src)
    rules["sources"] = sources
    return {
        "external_id": str(raw["external_id"]),
        "url": raw.get("url", ""),
        "title": raw.get("title", raw["external_id"]),
        "brand": raw.get("brand"),
        "niche": raw.get("niche"),
        "cpm_cents": _cents(raw.get("cpm_usd")),
        "budget_total_cents": _cents(raw.get("budget_total_usd")),
        "budget_remaining_cents": _cents(raw.get("budget_remaining_usd")),
        "burn_cents_per_day": _cents(raw.get("burn_usd_per_day")),
        "creators_count": raw.get("creators_count"),
        "platforms": sorted(p.lower() for p in raw.get("platforms", [])),
        "min_len_s": raw.get("min_len_s", 15),
        "max_len_s": raw.get("max_len_s", 60),
        "language": raw.get("language"),
        "requires_fan_page": bool(raw.get("requires_fan_page", False)),
        "ai_allowed": raw.get("ai_allowed"),
        "disclosure_required": bool(raw.get("disclosure_required", False)),
        "deadline_at": _dt(raw.get("deadline")),
        "rules_json": rules,
    }


def rules_hash(fields: dict) -> str:
    body = {k: fields.get(k) for k in RULE_FIELDS if k != "rules"}
    body["rules"] = {k: v for k, v in (fields.get("rules_json") or {}).items() if k not in NON_RULE_KEYS}
    if isinstance(body.get("deadline_at"), datetime):
        body["deadline_at"] = body["deadline_at"].isoformat()
    blob = json.dumps(body, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(blob.encode()).hexdigest()


def upsert(s: Session, raw: dict, actor: str = "worker:discovery") -> tuple[Campaign, str]:
    """Insert or refresh a campaign. Returns (campaign, 'new'|'unchanged'|'rules_changed')."""
    f = normalise(raw)
    h = rules_hash(f)
    c = s.scalars(select(Campaign).where(Campaign.external_id == f["external_id"])).first()
    if c is None:
        c = Campaign(**f, rules_hash=h)
        s.add(c)
        s.flush()
        s.add(CampaignRuleSnapshot(campaign_id=c.id, rules_hash=h, body=_snapshot_body(f)))
        audit.log(s, actor, "campaign", c.id, "campaign.discovered", title=c.title, url=c.url)
        return c, "new"
    for k, v in f.items():
        setattr(c, k, v)
    c.last_seen_at = utcnow()
    if h == c.rules_hash:
        return c, "unchanged"
    old = c.rules_hash
    c.rules_hash = h
    s.add(CampaignRuleSnapshot(campaign_id=c.id, rules_hash=h, body=_snapshot_body(f)))
    audit.log(s, actor, "campaign", c.id, "campaign.rules_changed", old=old, new=h)
    if c.state == "ACTIVE":
        transition(s, c, "PAUSED", actor, reason="rules changed")
        audit.request_approval(s, "campaign", c.id, "RULES_CHANGED",
                               f"Rules changed on '{c.title}'. Review the diff and re-approve.")
    return c, "rules_changed"


def _snapshot_body(f: dict) -> dict:
    body = {k: f.get(k) for k in f}
    body["deadline_at"] = f["deadline_at"].isoformat() if f.get("deadline_at") else None
    return json.loads(json.dumps(body, default=str))


def rule_diff(s: Session, c: Campaign) -> dict:
    snaps = s.scalars(select(CampaignRuleSnapshot).where(CampaignRuleSnapshot.campaign_id == c.id)
                      .order_by(CampaignRuleSnapshot.id.desc())).all()
    approved = next((x for x in snaps if x.rules_hash == c.approved_rules_hash), None)
    current = snaps[0] if snaps else None
    if not current or not approved:
        return {}
    def view(body: dict) -> dict:
        out = {k: body.get(k) for k in RULE_FIELDS if k != "rules"}
        out["rules"] = {k: v for k, v in (body.get("rules_json") or {}).items() if k not in NON_RULE_KEYS}
        return out
    a_view, c_view = view(approved.body), view(current.body)
    return {k: {"approved": a_view[k], "current": c_view[k]} for k in a_view if a_view[k] != c_view[k]}


def qualify(s: Session, c: Campaign, ctx: ranking.Ctx | None = None) -> str:
    """S2: score a DISCOVERED (or re-check a FILTERED_OUT) campaign."""
    ctx = ctx or ranking.build_ctx(s)
    value, reason = ranking.score(c, ctx)
    c.score = value
    if value is None:
        if c.state == "DISCOVERED":
            transition(s, c, "FILTERED_OUT", reason=reason)
        audit.log(s, "worker:ranking", "campaign", c.id, "campaign.filtered", reason=reason)
        return reason
    if c.state == "FILTERED_OUT":
        transition(s, c, "QUALIFIED", reason="now passes filters")
    elif c.state == "DISCOVERED":
        transition(s, c, "QUALIFIED", score=value)
    if c.state == "QUALIFIED":
        transition(s, c, "JOIN_PENDING")
        audit.request_approval(s, "campaign", c.id, "TERMS",
                               f"Accept the terms of '{c.title}' in CR, then approve here.")
    return "ok"


def accept_terms(s: Session, c: Campaign, actor: str = "operator") -> None:
    """H1: the operator accepted the campaign terms in CR. Records the approved rules."""
    from .policy import check_join
    d = check_join(s, c, human_confirmed=True)
    if not d.ok:
        raise PermissionError(d.reason)
    c.approved_rules_hash = c.rules_hash
    transition(s, c, "ACTIVE", actor)
    a = audit.open_approval(s, "campaign", c.id, "TERMS")
    if a:
        audit.decide_approval(s, a, "approved", actor)


def reapprove_rules(s: Session, c: Campaign, actor: str = "operator") -> None:
    """H6: the operator reviewed a rules diff and resumes the campaign."""
    c.approved_rules_hash = c.rules_hash
    if c.state == "PAUSED":
        transition(s, c, "ACTIVE", actor, reason="rules re-approved")
    a = audit.open_approval(s, "campaign", c.id, "RULES_CHANGED")
    if a:
        audit.decide_approval(s, a, "approved", actor)


def expire_and_exhaust(s: Session, now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    for c in s.scalars(select(Campaign).where(Campaign.state.in_(("ACTIVE", "PAUSED")))).all():
        dl = ranking._aware(c.deadline_at)
        if dl and dl < now:
            transition(s, c, "EXPIRED")
        elif c.state == "ACTIVE" and c.budget_remaining_cents is not None and c.budget_remaining_cents <= 0:
            transition(s, c, "EXHAUSTED")


# ------------------------------------------------------------------ scrap (operator drops a campaign)

_DISCARD_PATH = {   # clip state -> legal steps to DISCARDED
    "RENDERING": ["RENDER_FAILED", "NEEDS_HUMAN", "DISCARDED"],
    "RENDER_FAILED": ["NEEDS_HUMAN", "DISCARDED"],
    "RENDERED": ["QA_FAILED", "DISCARDED"],
    "QA_PASSED": ["AWAITING_APPROVAL", "DISCARDED"],
}


def scrap(s: Session, c: Campaign, actor: str = "operator") -> list[Path]:
    """Archive the campaign, discard every clip still in flight, and return the files that belong
    to it (source downloads, ingested assets, rendered clips) so the caller can remove them.
    Clips already posted keep their records: earnings and submissions stay auditable."""
    from .models import Clip, ClipCandidate, SourceAsset
    from .states import TERMINAL
    from .storage import storage
    st = storage()
    live = {"PUBLISHED", "SUBMITTED", "UNDER_REVIEW", "APPROVED", "EARNING", "REJECTED", "APPEALED"}
    for clip in s.scalars(select(Clip).where(Clip.campaign_id == c.id)).all():
        if clip.state in TERMINAL["clip"] or clip.state in live:
            continue
        for step in _DISCARD_PATH.get(clip.state, ["DISCARDED"]):
            transition(s, clip, step, actor, reason="campaign scrapped")
    if c.state == "ACTIVE":
        transition(s, c, "PAUSED", actor, reason="scrapped by operator")
    if c.state != "ARCHIVED":
        transition(s, c, "ARCHIVED", actor, reason="scrapped by operator")
    paths: list[Path] = []
    for a in s.scalars(select(SourceAsset).where(SourceAsset.campaign_id == c.id)).all():
        if a.storage_key:
            paths.append(st.path(a.storage_key).parent)
        if a.origin_url and not a.origin_url.startswith("http"):
            paths.append(Path(a.origin_url.removeprefix("file://")))
    for clip in s.scalars(select(Clip).where(Clip.campaign_id == c.id)).all():
        if clip.state not in live:
            paths.append(st.dir(f"clips/{clip.id}"))
    for src in (c.rules_json or {}).get("sources", []):
        loc = src.get("location", "")
        if loc and not loc.startswith("http"):
            paths.append(Path(loc))
    audit.log(s, actor, "campaign", c.id, "campaign.scrapped", files=len(paths))
    seen, out = set(), []
    for p in paths:
        if p.exists() and str(p) not in seen:
            seen.add(str(p))
            out.append(p)
    return out
