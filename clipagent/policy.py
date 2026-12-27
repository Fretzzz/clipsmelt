"""Policy engine (plan §2 principle 3, §13.2). Stands in front of every side effect.

Workers never call platform APIs directly; the orchestrator asks the guard first and the
guard can deny. Every denial carries a human-readable reason that ends up in NEEDS_HUMAN.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import Settings, get_settings
from .models import (
    AccountHealthSnapshot, Approval, Campaign, Clip, ClipCandidate, PlatformAccount, Post,
    SourceAsset, SystemFlag,
)

HEALTH_MIN = 80
# Hard platform ceilings we always stay under (the daily_cap default of 3 is far below these).
PLATFORM_DAILY_CEILING = {"tiktok": 15, "instagram": 50, "youtube": 100, "x": 50}


@dataclass(frozen=True)
class Allow:
    ok: bool = True
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class Deny:
    reasons: tuple[str, ...]
    ok: bool = False

    @property
    def reason(self) -> str:
        return "; ".join(self.reasons)


Decision = Allow | Deny


@dataclass
class _Checks:
    reasons: list[str] = field(default_factory=list)

    def require(self, cond: bool, reason: str) -> None:
        if not cond:
            self.reasons.append(reason)

    def result(self) -> Decision:
        return Deny(tuple(self.reasons)) if self.reasons else Allow()


# ---------------------------------------------------------------- flags / kill switch

def is_halted(s: Session) -> bool:
    if s.get(SystemFlag, "moved_to_server"):            # this copy retired: only the server may work and post
        return True
    flag = s.get(SystemFlag, "halt")
    return bool(flag and flag.value.get("on"))


def on_hold(s: Session, account_id) -> bool:
    """You paused this one account; the others go on, and its queue is kept."""
    f = s.get(SystemFlag, f"hold:{account_id}")
    return bool(f and f.value.get("on"))


def set_hold(s: Session, account_id, on: bool, actor: str = "operator") -> None:
    from .audit import log
    s.merge(SystemFlag(key=f"hold:{account_id}", value={"on": on, "by": actor,
                                                        "at": datetime.now(timezone.utc).isoformat()}))
    log(s, actor, "account", account_id, "account.hold_on" if on else "account.hold_off")


def set_halt(s: Session, on: bool, actor: str = "operator", reason: str = "") -> None:
    from .audit import log
    flag = s.get(SystemFlag, "halt") or SystemFlag(key="halt", value={})
    flag.value = {"on": on, "reason": reason, "by": actor,
                  "at": datetime.now(timezone.utc).isoformat()}
    s.merge(flag)
    log(s, actor, "system", None, "halt.on" if on else "halt.off", reason=reason)


def campaign_allow_list(s: Session) -> set[str]:
    flag = s.get(SystemFlag, "l3_allow_list")
    return set(flag.value.get("campaign_ids", [])) if flag else set()


def has_written_cr_confirmation(s: Session) -> bool:
    flag = s.get(SystemFlag, "cr_written_confirmation")
    return bool(flag and flag.value.get("on") and flag.value.get("evidence"))


# ---------------------------------------------------------------- helpers

def latest_health(s: Session, account_id) -> int | None:
    snap = s.scalars(select(AccountHealthSnapshot)
                     .where(AccountHealthSnapshot.account_id == account_id)
                     .order_by(AccountHealthSnapshot.taken_at.desc(), AccountHealthSnapshot.id.desc())
                     ).first()
    return snap.score if snap else None


def posts_in_last_24h(s: Session, account_id, now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    return s.scalar(select(func.count(Post.id)).where(
        Post.account_id == account_id,
        Post.status.in_(("PUBLISHED", "PUBLISHING")),
        Post.published_at >= now - timedelta(hours=24))) or 0


def _tag_list(rules: dict, key: str) -> list[str]:
    v = rules.get(key) or []
    return [v] if isinstance(v, str) else list(v)


def missing_required_text(caption: str, rules: dict) -> list[str]:
    caption_l = (caption or "").lower()
    missing = []
    for tag in _tag_list(rules, "required_hashtags"):
        t = tag if tag.startswith("#") else f"#{tag}"
        if not re.search(re.escape(t.lower()) + r"\b", caption_l):
            missing.append(t)
    for m in _tag_list(rules, "required_mentions"):
        t = m if m.startswith("@") else f"@{m}"
        if t.lower() not in caption_l:
            missing.append(t)
    for ph in _tag_list(rules, "required_phrases"):      # plain words the caption must contain
        if ph.lower() not in caption_l:
            missing.append(f'"{ph}"')
    return missing


def clip_asset(s: Session, clip: Clip) -> SourceAsset:
    cand = s.get(ClipCandidate, clip.candidate_id)
    return s.get(SourceAsset, cand.asset_id)


def clip_approved(s: Session, clip: Clip) -> bool:
    a = s.scalars(select(Approval).where(
        Approval.entity_type == "clip", Approval.entity_id == clip.id, Approval.kind == "CLIP",
        Approval.decision == "approved")).first()
    return a is not None


def fingerprint_live_on_platform(s: Session, clip: Clip, platform: str) -> bool:
    if not clip.fingerprint:
        return False
    q = (select(func.count(Post.id)).join(Clip, Clip.id == Post.clip_id)
         .where(Clip.fingerprint == clip.fingerprint, Clip.id != clip.id,
                Post.platform == platform, Post.status.in_(("PUBLISHED", "PUBLISHING"))))
    return (s.scalar(q) or 0) > 0


# ---------------------------------------------------------------- guards

def check_ingest(s: Session, campaign: Campaign, permission_basis: str | None,
                 permission_evidence: str | None) -> Decision:
    c = _Checks()
    c.require(not is_halted(s), "system halted (kill switch)")
    c.require(campaign.state == "ACTIVE", f"campaign is {campaign.state}, not ACTIVE")
    c.require(permission_basis in ("campaign_provided", "written_permission", "open_license"),
              "no permission basis for this footage (H2)")
    c.require(bool(permission_evidence and permission_evidence.strip()),
              "permission evidence is empty: link or quote the clause that allows use (H2)")
    return c.result()


def check_join(s: Session, campaign: Campaign, human_confirmed: bool) -> Decision:
    """Joining a campaign means accepting its terms: always a human decision (H1)."""
    c = _Checks()
    c.require(not is_halted(s), "system halted (kill switch)")
    c.require(human_confirmed, "accepting campaign terms needs the operator (H1)")
    c.require(campaign.state == "JOIN_PENDING", f"campaign is {campaign.state}, not JOIN_PENDING")
    return c.result()


def check_publish(s: Session, clip: Clip, account: PlatformAccount, mode: str,
                  settings: Settings | None = None, publisher_supports_disclosure: bool = True,
                  publisher_supports_ai_label: bool = True,
                  now: datetime | None = None, consent_recorded: bool = False,
                  caption: str | None = None) -> Decision:
    st = settings or get_settings()
    camp = s.get(Campaign, clip.campaign_id)
    asset = clip_asset(s, clip)
    c = _Checks()

    # 1. halt and autonomy
    c.require(not is_halted(s), "system halted (kill switch)")
    if mode != "manual" and not consent_recorded:          # consent = you pressed Post on this clip
        c.require(st.level_at_least("L2"),
                  f"autonomy {st.autonomy_level} does not publish through APIs (needs L2)")
    approved = clip_approved(s, clip)
    if not approved:
        auto_ok = (st.level_at_least("L3") and st.auto_publish
                   and str(camp.id) in campaign_allow_list(s)
                   and has_written_cr_confirmation(s))
        c.require(auto_ok, "clip has no operator approval (H3)")
    if st.dry_run:
        live_ok = consent_recorded and mode == "direct" and account.platform in st.live_platforms
        c.require(mode == "dry_run" or live_ok, "DRY_RUN is on: only the dry-run sink may publish")

    # 2. permission record
    c.require(bool(asset and asset.permission_basis and (asset.permission_evidence or "").strip()),
              "source asset has no permission basis/evidence")

    # 3. account
    c.require(account.platform in (camp.platforms or []),
              f"campaign does not accept {account.platform}")
    c.require(account.state == "ACTIVE", f"account is {account.state}, not ACTIVE")
    c.require(account.is_public, "account is not public (CR only counts public accounts)")
    c.require(account.cr_linked_verified, "account is not linked and verified inside CR")
    health = latest_health(s, account.id)
    c.require(health is not None, "no health snapshot for this account yet")
    if health is not None:
        c.require(health >= HEALTH_MIN, f"account health {health} < {HEALTH_MIN}")
    used = posts_in_last_24h(s, account.id, now)
    c.require(used < account.daily_cap, f"daily cap reached ({used}/{account.daily_cap})")
    c.require(used < PLATFORM_DAILY_CEILING.get(account.platform, 10),
              f"platform daily ceiling reached for {account.platform}")

    # 4. rules unchanged since approval
    c.require(camp.state == "ACTIVE", f"campaign is {camp.state}, not ACTIVE")
    c.require(bool(camp.rules_hash) and camp.rules_hash == camp.approved_rules_hash,
              "campaign rules changed since the operator approved them (H6)")

    # 5. required text and disclosure
    missing = missing_required_text(caption or clip.caption_text or "", camp.rules_json or {})
    c.require(not missing, f"caption is missing required tags: {', '.join(missing)}")
    if camp.disclosure_required:
        c.require(publisher_supports_disclosure,
                  "campaign requires a paid-promotion disclosure the publisher cannot set")

    # 6. synthetic media
    if clip.uses_synthetic_media:
        c.require(camp.ai_allowed is True, "clip uses synthetic media and the campaign does not allow AI")
        c.require(publisher_supports_ai_label, "clip uses synthetic media and the AI label cannot be applied")

    # 7. duplicate asset on platform
    c.require(not fingerprint_live_on_platform(s, clip, account.platform),
              f"an identical clip is already live on {account.platform}")

    # 8. TikTok specifics
    if account.platform == "tiktok":
        c.require(consent_recorded, "TikTok: preview not shown / consent not recorded")
        if mode == "direct":
            c.require(st.tiktok_audited, "TikTok: direct post needs an audited client; use draft")

    return c.result()


def check_submit(s: Session, post: Post, human_confirmed: bool,
                 settings: Settings | None = None) -> Decision:
    st = settings or get_settings()
    clip = s.get(Clip, post.clip_id)
    camp = s.get(Campaign, clip.campaign_id)
    acct = s.get(PlatformAccount, post.account_id)
    c = _Checks()
    c.require(not is_halted(s), "system halted (kill switch)")
    c.require(post.status == "PUBLISHED" and bool(post.url), "post is not published or has no URL")
    c.require(post.mode != "dry_run", "dry-run posts cannot be submitted")
    c.require(acct.cr_linked_verified, "account is not linked and verified inside CR")
    c.require(acct.is_public, "account is not public")
    c.require(camp.state == "ACTIVE", f"campaign is {camp.state}, not ACTIVE")
    c.require(camp.rules_hash == camp.approved_rules_hash, "campaign rules changed (H6)")
    if not human_confirmed:
        c.require(st.level_at_least("L3") and has_written_cr_confirmation(s),
                  "submission needs the operator's click (H7)")
    return c.result()
