"""Append-only event log, approvals and incidents."""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Approval, Event, Incident, utcnow

_SECRET_KEYS = ("token", "secret", "password", "authorization", "api_key", "kek")


def _scrub(payload: dict[str, Any]) -> dict[str, Any]:
    """Never write credentials into the audit log."""
    out: dict[str, Any] = {}
    for k, v in payload.items():
        if any(s in k.lower() for s in _SECRET_KEYS):
            out[k] = "***"
        elif isinstance(v, dict):
            out[k] = _scrub(v)
        elif isinstance(v, uuid.UUID):
            out[k] = str(v)
        else:
            out[k] = v
    return out


def log(s: Session, actor: str, entity_type: str, entity_id: uuid.UUID | None,
        action: str, **payload: Any) -> Event:
    ev = Event(actor=actor, entity_type=entity_type, entity_id=entity_id,
               action=action, payload=_scrub(payload))
    s.add(ev)
    return ev


def request_approval(s: Session, entity_type: str, entity_id: uuid.UUID, kind: str,
                     summary: str = "") -> Approval:
    """Idempotent: one open approval per (entity, kind)."""
    existing = s.scalars(select(Approval).where(
        Approval.entity_type == entity_type, Approval.entity_id == entity_id,
        Approval.kind == kind, Approval.decided_at.is_(None))).first()
    if existing:
        return existing
    a = Approval(entity_type=entity_type, entity_id=entity_id, kind=kind, summary=summary)
    s.add(a)
    log(s, "system", entity_type, entity_id, "approval.requested", kind=kind, summary=summary)
    return a


def decide_approval(s: Session, approval: Approval, decision: str, actor: str = "operator",
                    note: str = "") -> None:
    approval.decision = decision
    approval.decided_at = utcnow()
    approval.note = note or approval.note
    log(s, actor, approval.entity_type, approval.entity_id, "approval.decided",
        kind=approval.kind, decision=decision, note=note)


def open_approval(s: Session, entity_type: str, entity_id: uuid.UUID, kind: str) -> Approval | None:
    return s.scalars(select(Approval).where(
        Approval.entity_type == entity_type, Approval.entity_id == entity_id,
        Approval.kind == kind, Approval.decided_at.is_(None))).first()


def open_incident(s: Session, entity_type: str, entity_id: uuid.UUID | None, error_class: str,
                  message: str, severity: str = "warn", job: dict | None = None) -> Incident:
    inc = Incident(entity_type=entity_type, entity_id=entity_id, error_class=error_class,
                   message=message[:4000], severity=severity, job=job or {})
    s.add(inc)
    log(s, "system", entity_type, entity_id, "incident.opened", error_class=error_class,
        message=message[:500], severity=severity)
    return inc
