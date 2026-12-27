import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from clipagent import states
from clipagent.states import IllegalTransition


def test_legal_and_illegal():
    states.check("clip", "QA_PASSED", "AWAITING_APPROVAL")
    with pytest.raises(IllegalTransition):
        states.check("clip", "AWAITING_APPROVAL", "PUBLISHING")      # cannot skip scheduling
    with pytest.raises(IllegalTransition):
        states.check("clip", "RENDERED", "SCHEDULED")                # cannot skip QA and approval
    with pytest.raises(IllegalTransition):
        states.check("account", "SUSPENDED", "ACTIVE")               # recovery only via appeal -> PAUSED


def test_every_target_is_a_known_state():
    for name, machine in states.MACHINES.items():
        for src, targets in machine.items():
            for t in targets:
                assert t in machine, f"{name}: {src} -> unknown {t}"


def test_publishing_requires_approval_path():
    """Every path from CANDIDATE to PUBLISHING passes AWAITING_APPROVAL."""
    machine = states.CLIP
    seen, stack = set(), [("CANDIDATE", False)]
    while stack:
        node, approved = stack.pop()
        if (node, approved) in seen:
            continue
        seen.add((node, approved))
        approved = approved or node == "AWAITING_APPROVAL"
        for nxt in machine[node]:
            if nxt == "PUBLISHING":
                assert approved, f"reached PUBLISHING from {node} without approval"
            stack.append((nxt, approved))


@settings(max_examples=300)
@given(st.lists(st.integers(min_value=0, max_value=50), min_size=1, max_size=40))
def test_random_walks_only_take_legal_edges(choices):
    for name, machine in states.MACHINES.items():
        cur = next(iter(machine))
        for c in choices:
            targets = sorted(machine[cur])
            if not targets:
                assert cur in states.TERMINAL[name] or not machine[cur]
                break
            nxt = targets[c % len(targets)]
            states.check(name, cur, nxt)
            cur = nxt
