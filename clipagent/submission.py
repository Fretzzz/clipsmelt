"""S9 Submit and S10 track & settle (plan §6.6).

No documented clipper API exists for CR, so the assistant prepares a submission pack and
the operator submits in CR and confirms here with one click. `submit()` refuses to proceed
without human_confirmed=True unless L3 is fully unlocked (audited APIs + written CR OK).
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import audit
from .models import Campaign, Clip, PlatformAccount, Post, Submission, utcnow
from .policy import check_submit, missing_required_text
from .storage import storage
from .transitions import try_transition


def build_pack(s: Session, post: Post) -> Submission:
    existing = s.scalars(select(Submission).where(Submission.post_id == post.id)).first()
    if existing:
        return existing
    clip = s.get(Clip, post.clip_id)
    camp = s.get(Campaign, clip.campaign_id)
    acct = s.get(PlatformAccount, post.account_id)
    rules = camp.rules_json or {}
    caption = post.caption or clip.caption_text or ""
    checklist = []
    for t in rules.get("required_hashtags", []):
        tag = t if t.startswith("#") else f"#{t}"
        checklist.append({"item": tag, "ok": tag.lower() in caption.lower()})
    for m in rules.get("required_mentions", []):
        tag = m if m.startswith("@") else f"@{m}"
        checklist.append({"item": tag, "ok": tag.lower() in caption.lower()})
    for ph in rules.get("required_phrases", []):
        checklist.append({"item": f'caption says "{ph}"', "ok": ph.lower() in caption.lower()})
    for m in (rules.get("platform_mentions") or {}).get(post.platform, []):
        tag = m if m.startswith("@") else f"@{m}"
        checklist.append({"item": f"{tag} tagged in the {post.platform} caption", "ok": None})
    for t in rules.get("required_on_screen_text", []):
        checklist.append({"item": f"on-screen: {t}", "ok": True})
    if camp.disclosure_required:
        checklist.append({"item": "paid-promotion / branded-content toggle set on the platform", "ok": None})
    pack = {
        "campaign": {"id": camp.external_id, "title": camp.title, "url": camp.url},
        "post_url": post.url,
        "platform": post.platform,
        "account": f"@{acct.handle}",
        "caption_as_posted": caption,
        "checklist": checklist,
        "missing_required": missing_required_text(caption, rules),
        "rendered_file": str(storage().path(clip.render_key)) if clip.render_key else None,
        "reminders": [
            "Submit from the account that is linked and verified inside CR.",
            "Take an analytics screenshot if the campaign asks for one.",
            "Submit soon: views only count once the post is trackable.",
        ],
    }
    sub = Submission(post_id=post.id, campaign_id=camp.id, method="manual", pack=pack)
    s.add(sub)
    s.flush()
    audit.request_approval(s, "submission", sub.id, "SUBMISSION",
                           f"Submit {post.url} to '{camp.title}' in CR, then confirm")
    audit.log(s, "worker:submit", "submission", sub.id, "submission.pack_built", post_url=post.url)
    return sub


def confirm_submitted(s: Session, sub: Submission, human_confirmed: bool = True,
                      actor: str = "operator", method: str | None = None) -> None:
    post = s.get(Post, sub.post_id)
    d = check_submit(s, post, human_confirmed)
    if not d.ok:
        raise PermissionError(d.reason)
    sub.status = "SUBMITTED"
    sub.submitted_at = utcnow()
    sub.method = method or ("manual" if human_confirmed else "api")
    clip = s.get(Clip, post.clip_id)
    try_transition(s, clip, "SUBMITTED", actor)
    try_transition(s, clip, "UNDER_REVIEW", actor)
    a = audit.open_approval(s, "submission", sub.id, "SUBMISSION")
    if a:
        audit.decide_approval(s, a, "approved", actor)
    audit.log(s, actor, "submission", sub.id, "submission.submitted")


def record_review(s: Session, sub: Submission, outcome: str, reason: str = "",
                  views: int | None = None, earnings_usd: float | None = None,
                  actor: str = "operator") -> None:
    """Operator records CR's decision (one click) and pastes the rejection reason."""
    post = s.get(Post, sub.post_id)
    clip = s.get(Clip, post.clip_id)
    outcome = outcome.upper()
    if outcome not in ("APPROVED", "REJECTED", "PAID"):
        raise ValueError("outcome must be APPROVED, REJECTED or PAID")
    if views is not None:
        sub.views_verified = views
    if earnings_usd is not None:
        sub.earnings_cents = int(round(earnings_usd * 100))
    sub.decided_at = utcnow()
    if outcome == "REJECTED":
        sub.status, sub.rejection_reason = "REJECTED", reason
        try_transition(s, clip, "REJECTED", actor, reason=reason)
        audit.request_approval(s, "submission", sub.id, "APPEAL",
                               f"Rejected: {reason}. Appeal once, or accept.")
    elif outcome == "APPROVED":
        sub.status = "APPROVED"
        try_transition(s, clip, "APPROVED", actor)
        try_transition(s, clip, "EARNING", actor)
    else:
        sub.status = "PAID"
        if clip.state == "APPROVED":
            try_transition(s, clip, "EARNING", actor)
        try_transition(s, clip, "PAID", actor)
    audit.log(s, actor, "submission", sub.id, f"submission.{outcome.lower()}", reason=reason,
              views=views, earnings_usd=earnings_usd)


def appeal(s: Session, sub: Submission, note: str = "", actor: str = "operator") -> None:
    if sub.status != "REJECTED":
        raise ValueError("only rejected submissions can be appealed")
    if sub.appeal_count >= 1:
        raise ValueError("CR allows one appeal per rejection")
    sub.appeal_count += 1
    sub.status = "APPEALED"
    clip = s.get(Clip, s.get(Post, sub.post_id).clip_id)
    try_transition(s, clip, "APPEALED", actor, note=note)
    a = audit.open_approval(s, "submission", sub.id, "APPEAL")
    if a:
        audit.decide_approval(s, a, "approved", actor, note)


def close(s: Session, sub: Submission, actor: str = "operator") -> None:
    clip = s.get(Clip, s.get(Post, sub.post_id).clip_id)
    sub.status = "CLOSED"
    try_transition(s, clip, "CLOSED", actor)
    a = audit.open_approval(s, "submission", sub.id, "APPEAL")
    if a:
        audit.decide_approval(s, a, "rejected", actor, "accepted rejection")


def reconcile(s: Session, cr_balance_usd: float) -> dict:
    subs = s.scalars(select(Submission)).all()
    ours = sum((x.earnings_cents or 0) for x in subs if x.status in ("APPROVED", "PAID")) / 100
    delta = cr_balance_usd - ours
    pct = abs(delta) / cr_balance_usd * 100 if cr_balance_usd else 0.0
    audit.log(s, "operator", "system", None, "earnings.reconciled", cr_balance=cr_balance_usd,
              ours=ours, delta=delta)
    return {"cr_balance_usd": cr_balance_usd, "tracked_usd": round(ours, 2),
            "delta_usd": round(delta, 2), "delta_pct": round(pct, 2), "ok": pct < 5}
