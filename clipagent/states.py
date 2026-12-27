"""State machines (plan §3.2-3.4). Pure data; the orchestrator enforces them."""
from __future__ import annotations

CAMPAIGN: dict[str, set[str]] = {
    "DISCOVERED": {"FILTERED_OUT", "QUALIFIED"},
    "QUALIFIED": {"JOIN_PENDING", "FILTERED_OUT"},
    "JOIN_PENDING": {"ACTIVE", "ARCHIVED"},
    "ACTIVE": {"PAUSED", "EXHAUSTED", "EXPIRED"},
    "PAUSED": {"ACTIVE", "ARCHIVED", "EXPIRED"},
    "EXHAUSTED": {"ARCHIVED"},
    "EXPIRED": {"ARCHIVED"},
    "FILTERED_OUT": {"QUALIFIED"},     # re-qualifies if the operator's accounts or the campaign change
    "ARCHIVED": set(),
}

CLIP: dict[str, set[str]] = {
    "CANDIDATE": {"SELECTED", "DISCARDED"},
    "SELECTED": {"RENDERING", "DISCARDED"},
    "RENDERING": {"RENDERED", "RENDER_FAILED"},
    "RENDER_FAILED": {"RENDERING", "NEEDS_HUMAN"},
    "RENDERED": {"QA_PASSED", "QA_FAILED"},
    "QA_FAILED": {"SELECTED", "DISCARDED"},
    "QA_PASSED": {"AWAITING_APPROVAL"},
    "AWAITING_APPROVAL": {"SCHEDULED", "DISCARDED", "READY_MANUAL", "SELECTED", "FINISHING"},  # SELECTED: operator re-render
    # final edit (video-edit skill, bold look) after approval; L2+ goes back to the inbox to preview the finished file
    "FINISHING": {"READY_MANUAL", "AWAITING_APPROVAL", "DISCARDED"},
    # L1: approved clips are handed to the operator to post by hand
    "READY_MANUAL": {"PUBLISHED", "DISCARDED", "PUBLISHING", "FINISHING"},   # PUBLISHING: you pressed Post in the dashboard
    "SCHEDULED": {"PUBLISHING", "NEEDS_HUMAN", "DISCARDED"},
    "PUBLISHING": {"PUBLISHED", "PUBLISH_FAILED"},
    "PUBLISH_FAILED": {"SCHEDULED", "NEEDS_HUMAN", "READY_MANUAL"},
    "PUBLISHED": {"SUBMITTED"},
    "SUBMITTED": {"UNDER_REVIEW", "APPROVED", "REJECTED"},
    "UNDER_REVIEW": {"APPROVED", "REJECTED"},
    "REJECTED": {"APPEALED", "CLOSED"},
    "APPEALED": {"APPROVED", "CLOSED"},
    "APPROVED": {"EARNING", "PAID"},
    "EARNING": {"PAID"},
    # Resolving never skips the approval gate: back to re-render, or back to the inbox.
    "NEEDS_HUMAN": {"SELECTED", "DISCARDED", "AWAITING_APPROVAL"},
    "PAID": set(),
    "CLOSED": set(),
    "DISCARDED": set(),
}

ACCOUNT: dict[str, set[str]] = {
    "NEW": {"ONBOARDING"},
    "ONBOARDING": {"ACTIVE", "PAUSED"},
    "ACTIVE": {"THROTTLED", "PAUSED", "SUSPENDED"},
    "THROTTLED": {"ACTIVE", "PAUSED", "SUSPENDED"},
    "PAUSED": {"ONBOARDING", "SUSPENDED", "ACTIVE"},
    "SUSPENDED": {"RETIRED", "PAUSED"},
    "RETIRED": set(),
}

MACHINES = {"campaign": CAMPAIGN, "clip": CLIP, "account": ACCOUNT}

TERMINAL = {
    "campaign": {"ARCHIVED"},
    "clip": {"PAID", "CLOSED", "DISCARDED"},
    "account": {"RETIRED"},
}

# Kanban columns for the dashboard, in order
CLIP_COLUMNS = [
    ("Candidate", {"CANDIDATE", "SELECTED"}),
    ("Render", {"RENDERING", "RENDERED", "RENDER_FAILED"}),
    ("QA", {"QA_PASSED", "QA_FAILED"}),
    ("Approve", {"AWAITING_APPROVAL"}),
    ("Ready / Scheduled", {"FINISHING", "READY_MANUAL", "SCHEDULED", "PUBLISHING", "PUBLISH_FAILED"}),
    ("Published", {"PUBLISHED"}),
    ("Submitted", {"SUBMITTED", "UNDER_REVIEW", "REJECTED", "APPEALED"}),
    ("Earning", {"APPROVED", "EARNING", "PAID"}),
    ("Needs you", {"NEEDS_HUMAN"}),
]


class IllegalTransition(Exception):
    pass


def check(machine: str, current: str, target: str) -> None:
    allowed = MACHINES[machine].get(current)
    if allowed is None:
        raise IllegalTransition(f"{machine}: unknown state {current!r}")
    if target not in allowed:
        raise IllegalTransition(f"{machine}: {current} -> {target} is not allowed")
