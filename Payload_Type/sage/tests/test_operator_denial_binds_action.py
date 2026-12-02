"""An operator rejection binds the ACTION for the rest of the request.

Root cause of the live re-proposal loop. On rejection the agent received only
`[DENIED by operator] <tool> was not executed.` — which says *the tool did not run*, not *this action
is closed*. The model read it as a failed attempt, re-proposed the identical action, the Supervisor
re-delegated the same objective, and the request looped until the global step limit.

The exact consent identity (`approval_action_fingerprint`) hashes the FULL canonical argument dict, and the observed
loop varied its arguments (`luid: ""` -> `"0"` -> `"0x5b16c"`), so a denial keyed on it matched nothing. A Reject is
therefore recorded by the one shared approval owner (`Model.apply_guarded_decision` -> `_deny_guarded_actions`) in
the request contract as the exact action AND its equivalence key, `semantic_action_key` (for raw tasking: tool,
command, callback; typed fields only, no prose), which every guarded proposal is checked against before any card,
in both supervised executors.

Deliberately: a denied action is closed, but the agent stays free to try a DIFFERENT approach. Rejection does not
end the request. A Respond (guidance) denies only the exact action shown.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ai.langgraph.model import Model  # noqa: E402
from ai.langgraph.request_contract import build_request_contract, semantic_action_key  # noqa: E402


def _action(name="issue_task_and_waitfor_task_output", **args):
    return {"name": name, "args": args}


def _key(action):
    return semantic_action_key(action.get("name"), action.get("args"))


def _supervised_model() -> Model:
    model = Model.__new__(Model)
    model._request_execution_digest = ""
    model._request_admitted_action_digests = set()
    model._request_dynamic_proposals = False
    model._active_approval_claim = None
    model._subgoal_authority_lock = None
    model._subgoal_authority = None
    model._subgoal_evidence_records = set()
    model._request_event_ledger = None
    model.state = {"messages": [], "supervisor_messages": []}
    model.install_request_contract(build_request_contract(
        request_id="request-denial", channel_id="channel-1", operation_id="operation-1",
        mode="supervised", autonomous_solve=False, callback_ids=("1", "2"),
    ))
    return model


def test_key_ignores_argument_variation():
    """The exact drift that defeated the full-argument digest."""
    base = _action(command="ticket_cache_list", callback_display_id=1, luid="")
    drift1 = _action(command="ticket_cache_list", callback_display_id=1, luid="0")
    drift2 = _action(command="ticket_cache_list", callback_display_id=1, luid="0x5b16c")

    assert _key(base) == _key(drift1) == _key(drift2)


def test_key_separates_target_and_command():
    """Same command on another callback, or another command on the same one, is a different action."""
    a = _action(command="ticket_cache_list", callback_display_id=1)
    other_cb = _action(command="ticket_cache_list", callback_display_id=2)
    other_cmd = _action(command="whoami", callback_display_id=1)

    assert _key(a) != _key(other_cb)
    assert _key(a) != _key(other_cmd)


def test_key_is_defensive_on_junk():
    for name, args in ((None, None), ("", {}), (42, []), ("tool", "not-a-dict")):
        assert isinstance(semantic_action_key(name, args), str)
    assert semantic_action_key("", {}) == ""


def test_rejection_records_the_equivalence_key():
    """A Reject must remember the action, not one exact argument dict."""
    model = _supervised_model()
    rejected = _action(command="ticket_cache_list", callback_display_id=1, luid="")
    model._deny_guarded_actions([rejected], binds_equivalents=True)

    assert model._operator_rejected_equivalent(rejected)
    # A reworded re-proposal of the same action against the same target is recognised.
    assert model._operator_rejected_equivalent(
        _action(command="ticket_cache_list", callback_display_id=1, luid="0x5b16c"))
    # A genuinely different action is NOT blocked — the agent must stay free to try another route.
    assert not model._operator_rejected_equivalent(_action(command="whoami", callback_display_id=1))


def test_denials_accumulate_across_rejections():
    model = _supervised_model()
    model._deny_guarded_actions([_action(command="ticket_cache_list", callback_display_id=1)], binds_equivalents=True)
    model._deny_guarded_actions([_action(command="whoami", callback_display_id=1)], binds_equivalents=True)
    assert model._operator_rejected_equivalent(_action(command="ticket_cache_list", callback_display_id=1))
    assert model._operator_rejected_equivalent(_action(command="whoami", callback_display_id=1))
    assert sum(1 for selector in model._request_contract.prohibited_actions if selector.semantic_key) == 2


def test_malformed_action_fails_closed_and_records_nothing():
    """A nameless action must never land an empty key in the contract — it would match everything."""
    model = _supervised_model()
    with pytest.raises(ValueError):
        model._deny_guarded_actions([{"name": "", "args": {}}], binds_equivalents=True)
    assert not model._request_contract.prohibited_actions


def test_steer_does_not_bind_the_action():
    """A steer (Respond) denies THIS exact proposal but must not close the action for the request.

    Operators routinely phrase a steer as conditional approval — "approved, but also do this on
    callback 2". Binding there would permanently block the action they just said yes to, which is a
    worse failure than the loop this binding exists to stop. Only a bare Reject binds equivalents.
    """
    model = _supervised_model()
    action = _action(command="ticket_cache_list", callback_display_id=1, luid="")

    model._deny_guarded_actions([action], binds_equivalents=False)
    assert not model._operator_rejected_equivalent(
        _action(command="ticket_cache_list", callback_display_id=1, luid="0")), "a steer must not bind"

    model._deny_guarded_actions([action], binds_equivalents=True)
    assert model._operator_rejected_equivalent(
        _action(command="ticket_cache_list", callback_display_id=1, luid="0")), "a bare reject binds"
