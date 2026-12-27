"""The single place that writes `state` columns. Every change is validated and logged."""
from __future__ import annotations

from sqlalchemy.orm import Session

from . import audit, states
from .models import Campaign, Clip, PlatformAccount, utcnow

_KIND = {Campaign: "campaign", Clip: "clip", PlatformAccount: "account"}


def try_transition(s: Session, entity, target: str, actor: str = "system", **payload) -> bool:
    """Move if that is a legal step, else leave it. For a clip's second platform: the clip is already
    live or submitted because of its first post, and the post row carries the rest."""
    if target not in states.MACHINES[_KIND[type(entity)]].get(entity.state, set()):
        return False
    transition(s, entity, target, actor, **payload)
    return True


def transition(s: Session, entity: Campaign | Clip | PlatformAccount, target: str,
               actor: str = "system", **payload) -> None:
    kind = _KIND[type(entity)]
    current = entity.state
    if current == target:
        return
    states.check(kind, current, target)
    entity.state = target
    if isinstance(entity, Clip):
        entity.updated_at = utcnow()
    audit.log(s, actor, kind, entity.id, f"state.{target}", frm=current, to=target, **payload)
