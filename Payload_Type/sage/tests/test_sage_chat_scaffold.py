"""Unit tests for the sage_chat scaffold.

Covers the safety-critical always-terminal invariant, response_key discipline, cancel re-raise,
error path, the config precedence shim, the channel session key, and the streaming emitter — all
with a stubbed Model (no live LLM).
"""

import asyncio
import copy
import json
import httpx

import pytest
from types import SimpleNamespace

import sage_chat.session as chat_session
from sage_chat.config import build_model_kwargs, resolve_environment_llm_profile
from sage_chat.models import SAGE_MODELS
from sage_chat.session import (
    bind_channel_thread_id,
    channel_session_key,
    drop_channel_session,
    get_channel_session,
    put_channel_session,
)
from sage_chat.streaming import ChatStreamEmitter
from sage_chat.headless import HeadlessSageChat, build_chat_request
from tests.goal_lanes import bind_current_lifetime


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture(autouse=True)
def _isolated_channel_marker_db(tmp_path, monkeypatch):
    import sage_chat.service as service

    monkeypatch.setattr(chat_session, "_CHANNEL_MARKER_DB_PATH", str(tmp_path / "sage.db"))
    # Most scaffold tests use a fake Model factory without registering sessions.
    # Keep their established contract; marker tests below restore the real claim.
    async def always_new(_request):
        return True

    monkeypatch.setattr(service, "claim_channel_marker", always_new)


class _FakeModel:
    """Stand-in for ai.langgraph.model.Model — records invoke() and drives the emitter."""

    provider = "test"
    model = "test"

    def __init__(self, behavior="ok", stream=("🤖[Agent]> hi",), return_value="done"):
        self._response_emitter = None
        self._thread_id_override = None
        self.behavior = behavior
        self.stream = stream
        self.return_value = return_value
        self.stop_called = False
        self.closed_delegation_statuses = []
        self.invoked_with = None
        self.installed_request_contracts = []

    def request_stop(self, reason: str = "operator"):
        self.stop_called = True

    async def _close_all_delegations(self, status="finished"):
        self.closed_delegation_statuses.append(status)

    async def _hitl_interrupt_pending(self, thread_id):
        return False

    def install_request_contract(self, contract):
        self._request_contract = contract
        self.installed_request_contracts.append(contract)

    async def invoke(self, prompt, is_interactive=False):
        self.invoked_with = (prompt, is_interactive)
        for block in self.stream:
            await self._response_emitter(block)
        if self.behavior == "cancel":
            raise asyncio.CancelledError()
        if self.behavior == "error":
            raise RuntimeError("boom")
        return self.return_value


class _DriverChat(HeadlessSageChat):
    """HeadlessSageChat with _get_or_create_model stubbed to a _FakeModel."""

    def __init__(self, model, preexisted=False):
        super().__init__()
        self._model = model
        self._preexisted = preexisted

    async def _get_or_create_model(self, request):
        return self._model, self._preexisted


# --------------------------------------------------------------------------------------
# Always-terminal + response_key discipline
# --------------------------------------------------------------------------------------

def test_happy_path_emits_exactly_one_terminal():
    model = _FakeModel(stream=("🤖> one", "🛠️> two"))
    chat = _DriverChat(model)
    req = build_chat_request("do the thing", channel_id=5, request_id=9)
    _run(chat.chat(req))

    terminals = chat.terminal_emissions
    assert len(terminals) == 1, f"expected exactly one terminal, got {chat.emissions}"
    assert terminals[0]["kind"] == "complete"
    # The terminal lands in the MAIN window (assistant key), not a sub-agent/event stream.
    assert terminals[0]["response_key"].startswith("assistant:")
    # prompt threaded through, first turn → is_interactive False
    assert model.invoked_with == ("do the thing", False)


def _mythic_stored_request_status(terminal):
    """The chat_request status Mythic stores for a terminal emission.

    Mirrors normalizeChatContainerResponseStatus in Mythic's recv_chat_response.go: only streaming,
    complete, error, and cancelled are kept; otherwise an error wins, then complete=True means complete.
    """
    if terminal["kind"] == "complete":
        return "complete"
    if terminal["kind"] == "error":
        return "error"
    status = str(terminal.get("status") or "").strip().lower()
    if status in {"streaming", "complete", "error", "cancelled"}:
        return status
    return "complete" if terminal.get("complete") else ""


def test_self_halt_terminal_is_not_complete_and_lands_in_main_window():
    """A self-halt must (1) record its real ending, not a silent `complete` (no operator-facing false
    success), and (2) surface the terminal in the MAIN chat window even when the last streamed block was a
    collapsed sub-agent panel (a run can otherwise end entirely inside the Mythic_Operator panel)."""

    class _HaltModel(_FakeModel):
        def request_terminal_disposition(self):
            return "stopped", "🛑 Stopped — routing loop (test notice)."

        async def invoke(self, prompt, is_interactive=False):
            self.invoked_with = (prompt, is_interactive)
            # Simulate a turn whose last streamed block was a delegation (sub-agent) stream and that
            # produced no main-window final — exactly the shape seen in a live run.
            self._response_emitter.last_response_key = (
                "agent_text:mythic_operator:chat:5:request:9:7"
            )
            self._response_emitter.last_content = ""
            return ""  # recursion_handback / no main-window final text

    model = _HaltModel(stream=(), return_value="")
    chat = _DriverChat(model)
    req = build_chat_request("do the thing", channel_id=5, request_id=9)
    _run(chat.chat(req))

    terminals = chat.terminal_emissions
    assert len(terminals) == 1, f"expected exactly one terminal, got {chat.emissions}"
    terminal = terminals[0]
    # Mythic cannot store `stopped` (it would rewrite it to complete), so the request terminates with a
    # status Mythic keeps and the real ending rides in the terminal metadata.
    assert _mythic_stored_request_status(terminal) == "complete"
    assert terminal["metadata"]["turn_outcome"] == "stopped"
    assert terminal.get("complete_request") is True
    # Forced onto the main-window assistant key, not the sub-agent delegation stream.
    assert terminal["response_key"].startswith("assistant:")
    assert not terminal["response_key"].startswith("agent_text:")
    # The operator sees the halt explanation rather than silence or "Completed.".
    assert "routing loop (test notice)" in terminal["content"]
    assert "Completed." not in terminal["content"]


def test_genuine_completion_still_uses_send_complete_in_main_window():
    """Guard the no-regression side: a real completion keeps the `complete` terminal path."""

    class _CompleteModel(_FakeModel):
        def request_terminal_disposition(self):
            return "complete", ""

    model = _CompleteModel(stream=("🤖> done",), return_value="all done")
    chat = _DriverChat(model)
    req = build_chat_request("do the thing", channel_id=5, request_id=9)
    _run(chat.chat(req))

    terminals = chat.terminal_emissions
    assert len(terminals) == 1
    assert terminals[0]["kind"] == "complete"
    assert terminals[0]["response_key"].startswith("assistant:")


def test_blocked_final_answer_records_blocked_turn_outcome_on_the_terminal():
    """A request the Supervisor ends as blocked terminates `complete` in Mythic's vocabulary, with the
    blocked ending recorded in the terminal metadata Mythic stores."""

    class _BlockedModel(_FakeModel):
        def request_terminal_disposition(self):
            return "complete", ""

        def request_turn_outcome(self):
            return "blocked"

    chat = _DriverChat(_BlockedModel(stream=("🤖> ⛔ **Blocked** denied",), return_value="denied"))
    _run(chat.chat(build_chat_request("do the thing", channel_id=5, request_id=9)))

    terminal, = chat.terminal_emissions
    assert _mythic_stored_request_status(terminal) == "complete"
    assert terminal["metadata"]["turn_outcome"] == "blocked"


@pytest.mark.parametrize("disposition", ("cancelled", "error"))
def test_halt_statuses_mythic_stores_are_still_sent_as_the_request_status(disposition):
    class _HaltModel(_FakeModel):
        def request_terminal_disposition(self):
            return disposition, "halt notice"

        def request_turn_outcome(self):
            return disposition

    chat = _DriverChat(_HaltModel(stream=(), return_value=""))
    _run(chat.chat(build_chat_request("do the thing", channel_id=5, request_id=9)))

    terminal, = chat.terminal_emissions
    assert _mythic_stored_request_status(terminal) == disposition
    assert terminal["metadata"]["turn_outcome"] == disposition


def test_undeclared_outcome_adds_no_turn_outcome_metadata():
    chat = _DriverChat(_FakeModel(stream=("🤖> done",), return_value="all done"))
    _run(chat.chat(build_chat_request("do the thing", channel_id=5, request_id=9)))

    terminal, = chat.terminal_emissions
    assert "turn_outcome" not in (terminal.get("metadata") or {})


def test_restarted_native_channel_refuses_lost_scope_before_model_invoke():
    from mythic_container.ChatBase import ChatMessageContext

    model = _FakeModel()
    chat = _DriverChat(model)
    request = build_chat_request("continue the investigation", channel_id=90501, request_id=90502)
    request.RequestMessageID = 70502
    request.Context = [
        ChatMessageContext(id=70501, author_type="operator", message="only inspect existing evidence"),
        ChatMessageContext(id=70502, author_type="operator", message=request.Prompt),
    ]

    _run(chat.chat(request))

    assert model.invoked_with is None
    assert len(chat.terminal_emissions) == 1
    terminal = chat.terminal_emissions[0]
    assert terminal["kind"] == "complete"
    assert "prior scope and evidence are not restored" in terminal["content"]
    assert "No tools were used" in terminal["content"]


def test_restarted_native_channel_with_empty_context_refuses_by_persisted_marker(monkeypatch):
    import sage_chat.service as service

    monkeypatch.setattr(service, "claim_channel_marker", chat_session.claim_channel_marker)
    first = build_chat_request("inspect", channel_id=90507, request_id=90508)
    _run(_DriverChat(_FakeModel()).chat(first))

    resumed_model = _FakeModel()
    resumed = build_chat_request("continue", channel_id=90507, request_id=90509)
    resumed.Context = []
    resumed_chat = _DriverChat(resumed_model)
    _run(resumed_chat.chat(resumed))

    assert resumed_model.invoked_with is None
    assert "prior scope and evidence are not restored" in resumed_chat.terminal_emissions[0]["content"]


def test_explicit_auto_recovery_marker_restores_original_objective_and_contract(monkeypatch, tmp_path):
    from types import SimpleNamespace
    import sage_chat.service as service
    from ai.langgraph import controller_recovery as recovery

    class FixedStore(recovery.ControllerRecoveryStore):
        def __init__(self, operation_id, channel_id):
            super().__init__(operation_id, channel_id, db_path=str(tmp_path / "sage.db"))

    class RecoveryModel(_FakeModel):
        def __init__(self, request, kwargs, signature):
            super().__init__(stream=(), return_value="resumed")
            self.provider = kwargs["provider"]
            self.model = kwargs["model"]
            self.mode = "auto"
            self.policy_mode = kwargs["policy_mode"]
            self.operation_id = request.OperationID
            self.channel_id = request.ChannelID
            self.apitoken_id = request.APITokenID
            self._chat_request_config_signature = signature
            self.mythic_client = SimpleNamespace(_eng_key=lambda: "engagement:fixture")

        async def resume_autonomous_controller(self):
            return await self.invoke(self._controller_resume_state["objective"], is_interactive=False)

    monkeypatch.setenv("SAGE_AUTO_CONTROLLER_RECOVERY", "1")
    monkeypatch.setenv("SAGE_EVAL_UNBOUNDED_ARM", "1")
    monkeypatch.setattr(recovery, "ControllerRecoveryStore", FixedStore)

    async def prior_channel(_request):
        return False

    monkeypatch.setattr(service, "claim_channel_marker", prior_channel)
    original = build_chat_request("original objective", channel_id=90670, request_id=71,
                                  config={"mode": "auto"})
    kwargs = build_model_kwargs(original)
    signature = service._model_config_signature(kwargs, service.build_bloodhound_env(original))
    model = RecoveryModel(original, kwargs, signature)
    contract = service._build_request_contract(original, model, has_input_response=False)
    binding = recovery.binding_for_model(model, contract)
    saved = {
        "original_request_id": contract.request_id,
        "objective": original.Prompt,
        "binding": binding,
        "request_contract_digest": contract.digest,
    }
    # The recovery row belongs to the lifetime that wrote it, which bound the channel first (synthetic seed).
    bind_current_lifetime(original.OperationID, original.ChannelID)
    store = FixedStore(original.OperationID, original.ChannelID)
    store.acquire()
    store.write(binding, "clean", saved)
    store.release()

    resumed = build_chat_request("SAGE_RESUME_CONTROLLER 71", channel_id=90670,
                                 request_id=72, config={"mode": "auto"})
    chat = _DriverChat(model)
    _run(chat.chat(resumed))

    assert model.invoked_with == ("original objective", False)
    assert model.installed_request_contracts[-1].digest == contract.digest
    assert model._controller_resume_state == saved
    assert chat.terminal_emissions[-1]["content"] == "resumed"


def test_explicit_auto_recovery_rejects_changed_identity_before_model(monkeypatch, tmp_path):
    import sage_chat.service as service
    from ai.langgraph import controller_recovery as recovery

    class FixedStore(recovery.ControllerRecoveryStore):
        def __init__(self, operation_id, channel_id):
            super().__init__(operation_id, channel_id, db_path=str(tmp_path / "sage.db"))

    monkeypatch.setenv("SAGE_AUTO_CONTROLLER_RECOVERY", "1")
    monkeypatch.setenv("SAGE_EVAL_UNBOUNDED_ARM", "1")
    monkeypatch.setattr(recovery, "ControllerRecoveryStore", FixedStore)
    bind_current_lifetime(1, 90671)  # the lifetime that wrote the recovery row (synthetic seed)
    store = FixedStore(1, 90671)
    store.acquire()
    store.write({"identity": "original"}, "clean", {
        "original_request_id": "chat:90671:request:71", "objective": "original objective",
        "binding": {"identity": "original"},
    })
    store.release()
    model = _FakeModel()
    chat = _DriverChat(model)
    _run(chat.chat(build_chat_request("SAGE_RESUME_CONTROLLER 71", channel_id=90671,
                                      request_id=72, config={"mode": "auto"})))
    assert model.invoked_with is None
    assert "binding changed" in chat.terminal_emissions[-1]["content"]


def test_channel_marker_is_operation_scoped_and_claim_is_atomic():
    from sage_chat.session import claim_channel_marker

    first = build_chat_request("first", channel_id=90510, operation_id=1)
    other_operation = build_chat_request("first", channel_id=90510, operation_id=2)

    async def competing_claims():
        return await asyncio.gather(
            claim_channel_marker(first),
            claim_channel_marker(first),
        )

    assert sorted(_run(competing_claims())) == [False, True]
    assert _run(claim_channel_marker(other_operation)) is True


def test_channel_marker_db_failure_prevents_model_invoke(monkeypatch, tmp_path):
    import sage_chat.service as service

    monkeypatch.setattr(service, "claim_channel_marker", chat_session.claim_channel_marker)
    monkeypatch.setattr(chat_session, "_CHANNEL_MARKER_DB_PATH", str(tmp_path / "missing" / "sage.db"))
    model = _FakeModel()
    chat = _DriverChat(model)
    _run(chat.chat(build_chat_request("inspect", channel_id=90511)))
    assert model.invoked_with is None
    assert chat.terminal_emissions[0]["kind"] == "error"


def test_restarted_channel_rejects_stale_native_approval(monkeypatch):
    import sage_chat.service as service
    from mythic_container.ChatBase import ChatInputResponse

    monkeypatch.setattr(service, "claim_channel_marker", chat_session.claim_channel_marker)
    first = build_chat_request("inspect", channel_id=90512, request_id=90513)
    _run(_DriverChat(_FakeModel()).chat(first))

    stale_model = _FakeModel()
    resumed = build_chat_request("", channel_id=90512, request_id=90514)
    resumed.InputResponse = ChatInputResponse(action="accept")
    chat = _DriverChat(stale_model)
    _run(chat.chat(resumed))
    assert stale_model.invoked_with is None
    assert chat.terminal_emissions[0]["kind"] == "complete"
    assert "No tools were used" in chat.terminal_emissions[0]["content"]


def test_fresh_channel_and_live_session_allow_native_turns_with_context():
    from mythic_container.ChatBase import ChatMessageContext

    fresh_model = _FakeModel()
    fresh_chat = _DriverChat(fresh_model)
    fresh = build_chat_request("inspect", channel_id=90503, request_id=90504)
    fresh.RequestMessageID = 70504
    fresh.Context = [ChatMessageContext(id=70504, author_type="operator", message="inspect")]
    _run(fresh_chat.chat(fresh))
    assert fresh_model.invoked_with == ("inspect", False)

    live_model = _FakeModel()
    live_chat = _DriverChat(live_model, preexisted=True)
    continued = build_chat_request("continue", channel_id=90505, request_id=90506)
    continued.RequestMessageID = 70506
    continued.Context = [ChatMessageContext(id=70505, author_type="operator", message="prior scope")]
    _run(put_channel_session(continued, live_model))
    try:
        _run(live_chat.chat(continued))
        assert live_model.invoked_with == ("continue", True)
    finally:
        _run(drop_channel_session(continued))


def test_local_resource_denial_is_distinct_from_provider_outage():
    from ai.resource_budget import ResourceBudgetExceeded
    from sage_chat.service import _resource_budget_notice

    try:
        try:
            raise ResourceBudgetExceeded("provider_tokens")
        except ResourceBudgetExceeded as denied:
            raise RuntimeError("Connection error.") from denied
    except RuntimeError as wrapped:
        assert _resource_budget_notice(wrapped) == (
            "Sage's configured resource budget stopped this request."
        )
    assert _resource_budget_notice(RuntimeError("Connection error.")) == ""
    assert _resource_budget_notice(RuntimeError("ResourceBudgetExceeded")) == ""


def test_native_service_reconciles_one_typed_terminal_after_request_terminal():
    from ai.langgraph.request_events import RequestEventLedger, stable_event_id

    class _LifecycleModel(_FakeModel):
        def request_event_transcript(self):
            return self.ledger.reconstruct_transcript()

        def request_control_transitions(self):
            return [
                row
                for row in self.request_event_transcript()
                if row["kind"] == "control_transition"
            ]

        def begin_visibility_turn(
            self,
            _scope,
            *,
            operator_prompt,
            native_request_id,
            logical_request_id,
        ):
            self.ledger = RequestEventLedger(logical_request_id)
            self.ledger.record(
                event_id=stable_event_id(
                    logical_request_id,
                    "operator_input",
                    native_request_id,
                ),
                kind="operator_input",
                phase="received",
                content=operator_prompt,
            )

        def install_request_contract(self, contract):
            super().install_request_contract(contract)
            self.ledger.record(
                event_id=stable_event_id(
                    contract.request_id,
                    "control_transition",
                    "contract",
                ),
                kind="control_transition",
                phase="request_installed",
                content="request contract installed",
            )

        async def finalize_visibility_turn(self, *, require_final):
            return self.ledger.reconcile(require_final=require_final)

        def record_request_terminal(self, status):
            self.ledger.record(
                event_id=stable_event_id(
                    self.ledger.request_id,
                    "control_transition",
                    "terminal",
                ),
                kind="control_transition",
                phase="request_terminal",
                content=status,
            )

        def record_final_response(self, content, *, response_key):
            event_id = stable_event_id(
                self.ledger.request_id,
                "final_response",
                "terminal",
            )
            self.ledger.record(
                event_id=event_id,
                kind="final_response",
                phase="emitted",
                content=content,
            )
            return event_id

        def record_final_response_projection(self, event_id, *, response_key):
            self.ledger.record_projection(
                event_id=event_id,
                kind="final_response",
                phase="emitted",
                projection_key=response_key,
            )

    model = _LifecycleModel(stream=(), return_value="done")
    chat = _DriverChat(model)
    request = build_chat_request(
        "exact operator prompt",
        channel_id=5,
        request_id=91,
    )

    _run(chat.chat(request))

    assert len(chat.terminal_emissions) == 1
    report = model.ledger.reconcile()
    assert report["ok"] is True
    transcript = model.ledger.reconstruct_transcript()
    assert transcript[0]["kind"] == "operator_input"
    assert transcript[0]["content"] == "exact operator prompt"
    assert transcript[-2]["phase"] == "request_terminal"
    assert transcript[-1]["kind"] == "final_response"
    assert chat.terminal_emissions[0]["metadata"]["event_id"] == transcript[-1]["event_id"]
    assert [
        row["phase"]
        for row in chat.terminal_emissions[0]["metadata"]["control_transitions"]
    ] == ["request_installed", "request_terminal"]

    error_model = _LifecycleModel(behavior="error", stream=())
    error_chat = _DriverChat(error_model)
    _run(error_chat.chat(build_chat_request(
        "failing operator prompt",
        channel_id=5,
        request_id=92,
    )))
    assert len(error_chat.terminal_emissions) == 1
    assert error_chat.terminal_emissions[0]["kind"] == "error"
    error_report = error_model.ledger.reconcile()
    assert error_report["ok"] is True, error_report
    error_transcript = error_model.ledger.reconstruct_transcript()
    assert error_transcript[-2]["content"] == "error"
    assert error_transcript[-1]["content"] == "boom"

    from ai.resource_budget import ResourceBudgetExceeded

    class _BudgetDeniedModel(_LifecycleModel):
        async def invoke(self, prompt, is_interactive=False):
            try:
                raise ResourceBudgetExceeded("provider_tokens")
            except ResourceBudgetExceeded as denied:
                raise RuntimeError("Connection error.") from denied

    budget_model = _BudgetDeniedModel(stream=())
    budget_chat = _DriverChat(budget_model)
    _run(budget_chat.chat(build_chat_request(
        "budgeted prompt", channel_id=508, request_id=93,
    )))
    budget_terminal = budget_chat.terminal_emissions[0]
    assert budget_terminal["kind"] == "error"
    assert budget_terminal["error"] == (
        "Sage's configured resource budget stopped this request."
    )

    from ai.langgraph.model import STOP_REASON_STEP_LIMIT, _OperatorStopRequested

    class _HaltModel(_LifecycleModel):
        async def invoke(self, prompt, is_interactive=False):
            raise _OperatorStopRequested(
                STOP_REASON_STEP_LIMIT, "Step budget: 21 used, limit 20."
            )

    halt_chat = _DriverChat(_HaltModel(stream=()))
    _run(halt_chat.chat(build_chat_request("halted", channel_id=509, request_id=94)))
    halt_text = halt_chat.terminal_emissions[0]["error"]
    assert "step budget" in halt_text.lower()
    assert "21 used, limit 20" in halt_text
    assert "Sage request failed." not in halt_text

    class _UnsafePayloadModel(_LifecycleModel):
        async def invoke(self, prompt, is_interactive=False):
            raise RuntimeError({"private_message": "must not publish"})

    unsafe_chat = _DriverChat(_UnsafePayloadModel(stream=()))
    _run(unsafe_chat.chat(build_chat_request("unsafe error", channel_id=510, request_id=95)))
    unsafe_text = unsafe_chat.terminal_emissions[0]["error"]
    assert "RuntimeError" in unsafe_text
    assert "must not publish" not in unsafe_text


def test_same_channel_turns_are_serialized():
    class _SerialModel(_FakeModel):
        def __init__(self):
            super().__init__(stream=())
            self.active = 0
            self.max_active = 0
            self.prompts = []

        async def invoke(self, prompt, is_interactive=False):
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.prompts.append(prompt)
            try:
                await asyncio.sleep(0.02)
                await self._response_emitter(f"done:{prompt}")
            finally:
                self.active -= 1
            return "done"

    async def scenario():
        model = _SerialModel()
        chat = _DriverChat(model, preexisted=True)
        first = build_chat_request("first", channel_id=105, request_id=1)
        second = build_chat_request("second", channel_id=105, request_id=2)
        await asyncio.gather(chat.chat(first), chat.chat(second))
        return model

    model = _run(scenario())
    assert model.max_active == 1
    assert model.prompts == ["first", "second"]


def test_response_key_discipline():
    model = _FakeModel(stream=("block-a", "block-b"), return_value="")
    chat = _DriverChat(model)
    req = build_chat_request("hi", channel_id=5, request_id=9)
    _run(chat.chat(req))

    texts = [e for e in chat.emissions if e["kind"] == "text"]
    assert [t["response_key"] for t in texts] == ["assistant:9:1", "assistant:9:2"]
    complete = [e for e in chat.emissions if e["kind"] == "complete"][0]
    assert complete["response_key"] == "assistant:9:2"
    assert complete["content"] == "block-b"
    assert complete["complete_request"] is True


def test_preexisting_session_is_interactive():
    model = _FakeModel()
    chat = _DriverChat(model, preexisted=True)
    _run(chat.chat(build_chat_request("second turn", channel_id=5, request_id=10)))
    assert model.invoked_with[1] is True


def test_native_chat_marks_model_command_name_chat():
    model = _FakeModel()
    chat = _DriverChat(model)
    _run(chat.chat(build_chat_request("first turn", channel_id=5, request_id=10)))
    assert model.command_name == "chat"


def test_native_chat_installs_one_typed_contract_before_invoke():
    model = _FakeModel()
    model.mode = "supervised"
    chat = _DriverChat(model)
    request = build_chat_request(
        "same prose",
        channel_id=5,
        operation_id=8,
        request_id=10,
        config={"mode": "supervised"},
    )
    _run(chat.chat(request))

    assert len(model.installed_request_contracts) == 1
    contract = model.installed_request_contracts[0]
    assert contract.request_id == "chat:5:request:10"
    assert contract.scope.operation_id == "8"
    assert contract.scope.channel_id == "5"
    assert contract.lane.value == "supervised_workflow"
    assert model.invoked_with == ("same prose", False)


def test_identical_prompt_uses_typed_mode_not_prose_for_lane():
    supervised_model = _FakeModel()
    supervised_model.mode = "supervised"
    auto_model = _FakeModel()
    auto_model.mode = "auto"
    prompt = "Explain the current objective."

    _run(_DriverChat(supervised_model).chat(build_chat_request(
        prompt,
        channel_id=51,
        operation_id=8,
        request_id=1,
        config={"mode": "supervised"},
    )))
    _run(_DriverChat(auto_model).chat(build_chat_request(
        prompt,
        channel_id=52,
        operation_id=8,
        request_id=1,
        config={"mode": "auto"},
    )))

    assert supervised_model.installed_request_contracts[0].lane.value == "supervised_workflow"
    assert auto_model.installed_request_contracts[0].lane.value == "autonomous_objective"


def test_autonomous_native_chat_fails_closed_without_exact_bloodhound_tools(monkeypatch):
    from ai import bloodhound_config
    from sage_chat.service import SageChat

    async def _ensure(**_kwargs):
        return True, "connected"

    monkeypatch.setattr(bloodhound_config, "ensure_bloodhound_connected", _ensure)
    monkeypatch.setattr(
        bloodhound_config,
        "bloodhound_tool_admission",
        lambda: {
            "ready": False,
            "reason": "BloodHound MCP missing exact tools: cypher_query.",
        },
    )

    class _Model:
        def __init__(self, **_kwargs):
            self.initialized = False

        async def initialize(self):
            self.initialized = True

        def set_verbose(self, _value):
            return None

    monkeypatch.setattr("ai.langgraph.model.Model", _Model)
    chat = SageChat()

    # Matches the operator-facing wording, not the old internal phrase "exact-tool admission".
    # A later change kept this fail-closed behaviour exactly and changed only what the refusal
    # SAYS: a message naming an internal invariant left an operator unable to tell that BloodHound
    # was the subject. `test_bloodhound_autonomous_refusal.py` pins the message's full contract.
    with pytest.raises(RuntimeError, match="BloodHound is not connected"):
        _run(
            chat._get_or_create_model(
                build_chat_request(
                    "objective",
                    channel_id=801,
                    request_id=1,
                    config={"mode": "auto"},
                )
            )
        )


def test_supervised_native_chat_keeps_bloodhound_fail_soft(monkeypatch):
    from ai import bloodhound_config
    from sage_chat.service import SageChat

    events = []

    async def _ensure(**_kwargs):
        return False, "missing config"

    monkeypatch.setattr(bloodhound_config, "ensure_bloodhound_connected", _ensure)
    monkeypatch.setattr(
        bloodhound_config,
        "bloodhound_tool_admission",
        lambda: {"ready": False, "reason": "not used for supervised mode"},
    )

    class _Model:
        def __init__(self, **_kwargs):
            self.provider = "openai"
            self.model = "test-model"

        async def initialize(self):
            events.append("initialize")

        def set_verbose(self, _value):
            return None

    monkeypatch.setattr("ai.langgraph.model.Model", _Model)
    chat = SageChat()

    _run(
        chat._get_or_create_model(
            build_chat_request(
                "inspect",
                channel_id=802,
                request_id=1,
                config={"mode": "supervised", "autonomous_solve": "false"},
            )
        )
    )

    assert events == ["initialize"]


def test_autonomous_native_chat_initializes_after_exact_bloodhound_admission(monkeypatch):
    from ai import bloodhound_config
    from sage_chat.service import SageChat

    events = []

    async def _ensure(**_kwargs):
        events.append("connect")
        return True, "connected"

    monkeypatch.setattr(bloodhound_config, "ensure_bloodhound_connected", _ensure)
    monkeypatch.setattr(
        bloodhound_config,
        "bloodhound_tool_admission",
        lambda: {
            "ready": True,
            "server": "BloodHound",
            "reason": "BloodHound MCP exposes the required exact tools.",
        },
    )
    monkeypatch.setattr(
        SageChat,
        "_bloodhound_connection_locally_pinned",
        staticmethod(lambda _server: True),
    )

    class _Model:
        def __init__(self, **_kwargs):
            self.provider = "openai"
            self.model = "test-model"

        async def initialize(self):
            events.append("initialize")

        def set_verbose(self, _value):
            return None

    monkeypatch.setattr("ai.langgraph.model.Model", _Model)
    from tests.test_bloodhound_ingest_contract import FakeIngestTool, install_bloodhound

    ingest = FakeIngestTool()
    install_bloodhound(monkeypatch, ingest)
    chat = SageChat()

    _run(
        chat._get_or_create_model(
            build_chat_request(
                "objective",
                channel_id=803,
                request_id=1,
                config={"mode": "auto"},
            )
        )
    )

    assert events == ["connect", "initialize"]
    assert ingest.calls == [{"info_type": "status", "job_id": 0}], "auto admission reads the ingest contract"


def test_autonomous_native_chat_fails_closed_when_the_connected_mcp_cannot_report_ingest_status(monkeypatch):
    from ai import bloodhound_config
    from sage_chat.service import SageChat
    from tests.test_bloodhound_ingest_contract import FakeIngestTool, install_bloodhound

    events = []

    async def _ensure(**_kwargs):
        events.append("connect")
        return True, "BloodHound MCP already connected."

    monkeypatch.setattr(bloodhound_config, "ensure_bloodhound_connected", _ensure)
    monkeypatch.setattr(
        bloodhound_config,
        "bloodhound_tool_admission",
        lambda: {"ready": True, "server": "BloodHound", "reason": "exact tools"},
    )
    monkeypatch.setattr(SageChat, "_bloodhound_connection_locally_pinned", staticmethod(lambda _server: True))
    install_bloodhound(monkeypatch, FakeIngestTool(patched=False))

    class _Model:
        def __init__(self, **_kwargs):
            self.provider = "openai"
            self.model = "test-model"

        async def initialize(self):
            events.append("initialize")

        def set_verbose(self, _value):
            return None

    monkeypatch.setattr("ai.langgraph.model.Model", _Model)
    chat = SageChat()
    with pytest.raises(RuntimeError) as raised:
        _run(chat._get_or_create_model(
            build_chat_request("objective", channel_id=806, request_id=1, config={"mode": "auto"})
        ))

    message = str(raised.value)
    assert events == ["connect"], "the solve must not initialize without a verifiable ingest contract"
    assert "cannot report ingest status" in message and "Unknown info_type 'status'" in message
    assert "rebuild the image" in message
    assert "is not connected" not in message


def test_supervised_native_chat_stays_fail_soft_when_ingest_is_unavailable(monkeypatch):
    from ai import bloodhound_config
    from sage_chat.service import SageChat
    from tests.test_bloodhound_ingest_contract import FakeIngestTool, install_bloodhound

    async def _ensure(**_kwargs):
        return True, "BloodHound MCP already connected."

    monkeypatch.setattr(bloodhound_config, "ensure_bloodhound_connected", _ensure)
    monkeypatch.setattr(
        bloodhound_config,
        "bloodhound_tool_admission",
        lambda: {"ready": True, "server": "BloodHound", "reason": "exact tools"},
    )
    monkeypatch.setattr(SageChat, "_bloodhound_connection_locally_pinned", staticmethod(lambda _server: True))
    install_bloodhound(monkeypatch, FakeIngestTool(patched=False))

    admitted = _run(SageChat.__new__(SageChat)._ensure_bloodhound_connected(autonomous_required=False))

    assert admitted is True, "graph reads stay available; only ingest is degraded (and announced per turn)"


@pytest.mark.parametrize("patched", [True, False])
@pytest.mark.parametrize("already_connected", [True, False])
def test_bloodhound_command_reports_connection_and_ingest_readiness_separately(
    monkeypatch, patched, already_connected,
):
    from ai import bloodhound_config
    from sage_chat import slash
    from tests.test_bloodhound_ingest_contract import FakeIngestTool, install_bloodhound

    message = "BloodHound MCP already connected." if already_connected else "Connected to BloodHound MCP (13 tools)."

    async def _ensure(directory=None, env=None, force=False):
        return True, message

    monkeypatch.setattr(bloodhound_config, "ensure_bloodhound_connected", _ensure)
    tool = FakeIngestTool(patched=patched)
    install_bloodhound(monkeypatch, tool)

    reply = _run(slash._handle_bloodhound(None, ""))

    assert reply.startswith(f"**Connection:** {message}")
    assert tool.calls == [{"info_type": "status", "job_id": 0}], "an already-connected server is still probed"
    if patched:
        assert "**Ingest:** Ready." in reply
    else:
        assert "**Ingest:** NOT ready" in reply and "Unknown info_type 'status'" in reply
        assert "rebuild the image" in reply


def test_bloodhound_command_does_not_probe_ingest_without_a_connection(monkeypatch):
    from ai import bloodhound_config
    from sage_chat import slash
    from tests.test_bloodhound_ingest_contract import FakeIngestTool, install_bloodhound

    async def _ensure(directory=None, env=None, force=False):
        return False, "Failed to connect to BloodHound MCP: Connection closed"

    monkeypatch.setattr(bloodhound_config, "ensure_bloodhound_connected", _ensure)
    tool = FakeIngestTool()
    install_bloodhound(monkeypatch, tool)

    reply = _run(slash._handle_bloodhound(None, ""))

    assert "**Connection:** Failed to connect" in reply
    assert "**Ingest:** Unavailable until BloodHound is connected." in reply
    assert tool.calls == []


def test_bloodhound_tool_admission_requires_exact_names(monkeypatch):
    from ai import bloodhound_config

    class _Tool:
        def __init__(self, name):
            self.name = name

    monkeypatch.setattr(
        bloodhound_config.MCPManager,
        "get_connected_servers",
        lambda: ["BloodHound"],
    )
    monkeypatch.setattr(
        bloodhound_config.MCPManager,
        "is_bloodhound_server",
        lambda server: server == "BloodHound",
    )
    monkeypatch.setattr(
        bloodhound_config.MCPManager,
        "get_tools_by_server",
        lambda _server: [_Tool("file_upload"), _Tool("domain_info"), _Tool("cypher-query")],
    )

    admission = bloodhound_config.bloodhound_tool_admission()

    assert admission["ready"] is False
    assert admission["missing_tools"] == ["cypher_query"]


def test_bloodhound_tool_admission_rejects_whitespace_near_match(monkeypatch):
    from ai import bloodhound_config

    class _Tool:
        def __init__(self, name):
            self.name = name

    monkeypatch.setattr(
        bloodhound_config.MCPManager,
        "get_connected_servers",
        lambda: ["BloodHound"],
    )
    monkeypatch.setattr(
        bloodhound_config.MCPManager,
        "is_bloodhound_server",
        lambda server: server == "BloodHound",
    )
    monkeypatch.setattr(
        bloodhound_config.MCPManager,
        "get_tools_by_server",
        lambda _server: [_Tool(" file_upload"), _Tool("domain_info"), _Tool("cypher_query")],
    )

    admission = bloodhound_config.bloodhound_tool_admission()

    assert admission["ready"] is False
    assert admission["missing_tools"] == ["file_upload"]
    assert admission["invalid_tool_name_count"] == 1


def test_bloodhound_tool_admission_rejects_duplicate_exact_name(monkeypatch):
    from ai import bloodhound_config

    class _Tool:
        def __init__(self, name):
            self.name = name

    monkeypatch.setattr(
        bloodhound_config.MCPManager,
        "get_connected_servers",
        lambda: ["BloodHound"],
    )
    monkeypatch.setattr(
        bloodhound_config.MCPManager,
        "is_bloodhound_server",
        lambda server: server == "BloodHound",
    )
    monkeypatch.setattr(
        bloodhound_config.MCPManager,
        "get_tools_by_server",
        lambda _server: [
            _Tool("file_upload"),
            _Tool("file_upload"),
            _Tool("domain_info"),
            _Tool("cypher_query"),
        ],
    )

    admission = bloodhound_config.bloodhound_tool_admission()

    assert admission["ready"] is False
    assert admission["missing_tools"] == []
    assert admission["duplicate_tool_names"] == ["file_upload"]
    assert "duplicate exact tools: file_upload" in admission["reason"]


def test_bloodhound_tool_admission_rejects_invalid_unrelated_name(monkeypatch):
    from ai import bloodhound_config

    class _Tool:
        def __init__(self, name):
            self.name = name

    monkeypatch.setattr(
        bloodhound_config.MCPManager,
        "get_connected_servers",
        lambda: ["BloodHound"],
    )
    monkeypatch.setattr(
        bloodhound_config.MCPManager,
        "is_bloodhound_server",
        lambda server: server == "BloodHound",
    )
    monkeypatch.setattr(
        bloodhound_config.MCPManager,
        "get_tools_by_server",
        lambda _server: [
            _Tool("file_upload"),
            _Tool("domain_info"),
            _Tool("cypher_query"),
            _Tool(" group_info"),
        ],
    )

    admission = bloodhound_config.bloodhound_tool_admission()

    assert admission["ready"] is False
    assert admission["missing_tools"] == []
    assert admission["invalid_tool_name_count"] == 1
    assert "invalid tool names: 1" in admission["reason"]


def test_bloodhound_tool_admission_rejects_multiple_matching_servers(monkeypatch):
    from ai import bloodhound_config

    monkeypatch.setattr(
        bloodhound_config.MCPManager,
        "get_connected_servers",
        lambda: ["BloodHound", "BloodHound-Replica"],
    )
    monkeypatch.setattr(
        bloodhound_config.MCPManager,
        "is_bloodhound_server",
        lambda _server: True,
    )

    admission = bloodhound_config.bloodhound_tool_admission()

    assert admission["ready"] is False
    assert admission["matching_server_count"] == 2
    assert admission["server"] is None
    assert admission["matching_servers"] == ["BloodHound", "BloodHound-Replica"]


def test_new_model_records_exact_admission_state(monkeypatch):
    from ai import bloodhound_config
    from sage_chat.service import SageChat

    async def _ensure(**_kwargs):
        return True, "connected"

    monkeypatch.setattr(bloodhound_config, "ensure_bloodhound_connected", _ensure)
    monkeypatch.setattr(
        bloodhound_config,
        "bloodhound_tool_admission",
        lambda: {"ready": True, "server": "BloodHound", "reason": "ready"},
    )
    monkeypatch.setattr(
        SageChat,
        "_bloodhound_connection_locally_pinned",
        staticmethod(lambda _server: True),
    )

    class _Model:
        def __init__(self, **_kwargs):
            self.provider = "openai"
            self.model = "test-model"
            self.mode = "supervised"

        async def initialize(self):
            return None

        def set_verbose(self, _value):
            return None

    monkeypatch.setattr("ai.langgraph.model.Model", _Model)
    chat = SageChat()

    model, preexisted = _run(
        chat._get_or_create_model(
            build_chat_request("inspect", channel_id=804, request_id=1)
        )
    )

    assert preexisted is False
    assert model._bloodhound_exact_admission_at_initialize is True


def test_reused_auto_session_is_recreated_for_current_supervised_request(monkeypatch):
    import sage_chat.service as service

    request = build_chat_request("objective", channel_id=805, request_id=1)
    prior_request = build_chat_request(
        "prior objective",
        channel_id=805,
        request_id=0,
        config={"mode": "auto", "autonomous_solve": "true"},
    )
    stopped = []
    dropped = []
    created = []

    class _Existing:
        mode = "auto"
        policy_mode = "hybrid"
        _max_steps = 200
        _bloodhound_exact_admission_at_initialize = False
        apitoken_id = request.APITokenID
        operation_id = request.OperationID

        def request_stop(self, reason: str = "operator"):
            stopped.append(True)

    existing = _Existing()
    existing._chat_request_config_signature = service._model_config_signature(
        service.build_model_kwargs(prior_request)
    )

    async def _get_existing(_request):
        return existing

    async def _drop(_request, *, expected_model=None):
        dropped.append(expected_model)
        return True

    async def _put(_request, model):
        created.append(model)

    async def _ensure(_self, *, autonomous_required=False, **_kwargs):
        assert autonomous_required is False
        return False

    class _Model:
        def __init__(self, **kwargs):
            created.append(kwargs)
            self.mode = kwargs["mode"]
            self.policy_mode = kwargs["policy_mode"]
            self._max_steps = kwargs["max_steps"]
            self.apitoken_id = kwargs["apitoken_id"]
            self.operation_id = kwargs["operation_id"]

        async def initialize(self):
            return None

        def set_verbose(self, _value):
            return None

    monkeypatch.setattr(service, "get_channel_session", _get_existing)
    monkeypatch.setattr(service, "drop_channel_session", _drop)
    monkeypatch.setattr(service, "put_channel_session", _put)
    monkeypatch.setattr(service.SageChat, "_ensure_bloodhound_connected", _ensure)
    monkeypatch.setattr("ai.langgraph.model.Model", _Model)

    replacement, preexisted = _run(service.SageChat()._get_or_create_model(request))

    assert replacement is not existing
    assert preexisted is False
    assert stopped == [True]
    assert dropped == [existing]
    assert replacement.mode == "conversation"
    assert all("autonomous_solve" not in item for item in created if isinstance(item, dict))


def test_reused_session_with_identical_resolved_config_is_preserved(monkeypatch):
    import sage_chat.service as service

    request = build_chat_request("inspect", channel_id=806, request_id=1)
    kwargs = service.build_model_kwargs(request)

    class _Existing:
        mode = kwargs["mode"]
        policy_mode = kwargs["policy_mode"]
        _max_steps = kwargs["max_steps"]
        _bloodhound_exact_admission_at_initialize = False
        apitoken_id = request.APITokenID
        operation_id = request.OperationID
        _chat_request_config_signature = service._model_config_signature(kwargs)

    existing = _Existing()

    async def _get_existing(_request):
        return existing

    async def _unexpected_drop(*_args, **_kwargs):
        raise AssertionError("identical config must not rotate the session")

    monkeypatch.setattr(service, "get_channel_session", _get_existing)
    monkeypatch.setattr(service, "drop_channel_session", _unexpected_drop)

    reused, preexisted = _run(service.SageChat()._get_or_create_model(request))

    assert reused is existing
    assert preexisted is True


@pytest.mark.parametrize(
    ("config", "override_mode", "expected_autonomy"),
    (
        ({"mode": "supervised", "autonomous_solve": "false"}, "auto", True),
        # Migrated on the channel's first request: each prompt stays the goal, so supervised still pursues it.
        ({"mode": "auto", "autonomous_solve": "true"}, "supervised", True),
        # No goal: `/mode supervised` grants approval-gated authority only; the request stops when its actions do.
        ({"mode": "auto"}, "supervised", False),
    ),
)
def test_slash_mode_override_reuses_unchanged_base_request_with_bound_autonomy(
    monkeypatch,
    config,
    override_mode,
    expected_autonomy,
):
    import sage_chat.service as service
    from sage_chat.slash import _handle_mode

    from sage_chat.channel_goal import migrate_legacy_autonomous_solve

    request = build_chat_request("next turn", channel_id=807, request_id=2, config=config)
    kwargs = service.build_model_kwargs(request)
    signature = service._model_config_signature(kwargs)
    ensure_calls = []
    migrate_legacy_autonomous_solve(request)  # what the handler does before any session is reused

    class _Existing:
        mode = kwargs["mode"]
        policy_mode = kwargs["policy_mode"]
        _max_steps = kwargs["max_steps"]
        _bloodhound_exact_admission_at_initialize = True
        apitoken_id = request.APITokenID
        operation_id = request.OperationID
        _chat_request_config_signature = signature

    existing = _Existing()
    assert "Mode set" in _handle_mode(existing, override_mode)

    async def _get_existing(_request):
        return existing

    async def _unexpected_drop(*_args, **_kwargs):
        raise AssertionError("an override bound to unchanged base config must not rotate")

    async def _ensure(_self, *, autonomous_required=False, **_kwargs):
        ensure_calls.append(autonomous_required)
        return True

    monkeypatch.setattr(service, "get_channel_session", _get_existing)
    monkeypatch.setattr(service, "drop_channel_session", _unexpected_drop)
    monkeypatch.setattr(service.SageChat, "_ensure_bloodhound_connected", _ensure)

    reused, preexisted = _run(service.SageChat()._get_or_create_model(request))

    assert reused is existing
    assert preexisted is True
    assert reused.mode == override_mode
    assert reused._chat_mode_override == override_mode
    assert ensure_calls == [expected_autonomy]  # an objective run requires BloodHound; otherwise a fail-soft keep-warm


def test_slash_mode_changes_authority_only_and_binds_the_override_to_the_base_config():
    from sage_chat.slash import _handle_mode

    class _Existing:
        mode = "supervised"
        _chat_request_config_signature = "base-signature"

    existing = _Existing()
    assert "Mode set" in _handle_mode(existing, "auto")
    assert existing.mode == "auto"

    assert "Mode set" in _handle_mode(existing, "supervised")
    assert existing.mode == "supervised"
    assert existing._chat_mode_override_base_signature == "base-signature"
    # The stop condition is the channel goal's, read per request; `/mode` never touches it.
    assert not hasattr(existing, "_autonomous_solve") and not hasattr(existing, "_request_goal")


def test_slash_conversation_is_exact_and_disables_bound_autonomy():
    from sage_chat.slash import _handle_mode

    class _Existing:
        mode = "auto"
        _chat_request_config_signature = "base-signature"

    existing = _Existing()
    assert "Mode set" in _handle_mode(existing, "conversation")
    assert existing.mode == "conversation"
    assert "conversation" in _handle_mode(existing, "")
    assert "Valid: `conversation`, `supervised`, `auto`" in _handle_mode(
        existing,
        "execute",
    )


def test_base_request_config_change_rotates_session_and_clears_slash_mode_override(monkeypatch):
    import sage_chat.service as service
    from sage_chat.slash import _handle_mode

    prior_request = build_chat_request("prior", channel_id=808, request_id=1)
    current_request = build_chat_request(
        "current",
        channel_id=808,
        request_id=2,
        config={"max_steps": "201"},
    )
    prior_kwargs = service.build_model_kwargs(prior_request)
    stopped = []
    dropped = []

    class _Existing:
        mode = prior_kwargs["mode"]
        policy_mode = prior_kwargs["policy_mode"]
        _max_steps = prior_kwargs["max_steps"]
        _bloodhound_exact_admission_at_initialize = False
        apitoken_id = current_request.APITokenID
        operation_id = current_request.OperationID
        _chat_request_config_signature = service._model_config_signature(prior_kwargs)

        def request_stop(self, reason: str = "operator"):
            stopped.append(True)

    existing = _Existing()
    _handle_mode(existing, "auto")

    async def _get_existing(_request):
        return existing

    async def _drop(_request, *, expected_model=None):
        dropped.append(expected_model)
        return True

    async def _put(_request, _model):
        return None

    async def _ensure(_self, *, autonomous_required=False, **_kwargs):
        assert autonomous_required is False
        return False

    class _Model:
        def __init__(self, **kwargs):
            self.mode = kwargs["mode"]
            self.policy_mode = kwargs["policy_mode"]
            self._max_steps = kwargs["max_steps"]
            self.apitoken_id = kwargs["apitoken_id"]
            self.operation_id = kwargs["operation_id"]

        async def initialize(self):
            return None

        def set_verbose(self, _value):
            return None

    monkeypatch.setattr(service, "get_channel_session", _get_existing)
    monkeypatch.setattr(service, "drop_channel_session", _drop)
    monkeypatch.setattr(service, "put_channel_session", _put)
    monkeypatch.setattr(service.SageChat, "_ensure_bloodhound_connected", _ensure)
    monkeypatch.setattr("ai.langgraph.model.Model", _Model)

    replacement, preexisted = _run(service.SageChat()._get_or_create_model(current_request))

    assert replacement is not existing
    assert preexisted is False
    assert stopped == [True]
    assert dropped == [existing]
    assert replacement.mode == "conversation"
    assert replacement._chat_mode_override == ""
    assert replacement._chat_mode_override_base_signature == ""
    assert replacement._chat_request_config_signature == service._model_config_signature(
        service.build_model_kwargs(current_request)
    )


def test_channel_metadata_publishes_before_model_invoke():
    class _MetadataAwareModel(_FakeModel):
        async def invoke(self, prompt, is_interactive=False):
            assert chat.channel_metadata_updates
            return await super().invoke(prompt, is_interactive=is_interactive)

    model = _MetadataAwareModel()
    chat = _DriverChat(model)
    _run(chat.chat(build_chat_request("first turn", channel_id=5, request_id=10)))


def test_channel_metadata_heartbeat_publishes_changed_rounds(monkeypatch):
    import sage_chat.service as service

    class _LongModel(_FakeModel):
        _global_step_count = 0
        _policy_model_calls = 0

        async def invoke(self, prompt, is_interactive=False):
            self._policy_model_calls = 1
            await asyncio.sleep(0.03)
            self._policy_model_calls = 2
            await asyncio.sleep(0.03)
            return "done"

    monkeypatch.setattr(service, "_CHANNEL_METADATA_HEARTBEAT_SECONDS", 0.01)
    chat = _DriverChat(_LongModel())
    _run(chat.chat(build_chat_request("long turn", channel_id=5, request_id=10)))

    rounds = [
        next(item["value"] for item in update["items"] if item["key"] == "rounds")
        for update in chat.channel_metadata_updates
    ]
    assert rounds[0] == 0
    assert 1 in rounds
    assert rounds[-1] == 2


def test_channel_metadata_tracks_active_agent_then_returns_idle(monkeypatch):
    import sage_chat.service as service

    class _ActivityModel(_FakeModel):
        _global_step_count = 0
        _policy_model_calls = 0

        def set_active_agent(self, name):
            self._active_agent_label = name

        async def invoke(self, prompt, is_interactive=False):
            self.set_active_agent("Mythic Operator")
            await asyncio.sleep(0.03)
            return "done"

    monkeypatch.setattr(service, "_CHANNEL_METADATA_HEARTBEAT_SECONDS", 0.01)
    chat = _DriverChat(_ActivityModel(stream=()))
    _run(chat.chat(build_chat_request("inspect", channel_id=5, request_id=10)))

    agents = [
        next(item["value"] for item in update["items"] if item["key"] == "active_agent")
        for update in chat.channel_metadata_updates
    ]
    assert agents[0] == "Supervisor"
    assert "Mythic Operator" in agents
    assert agents[-1] == "Idle"


# --------------------------------------------------------------------------------------
# Cancel + error paths
# --------------------------------------------------------------------------------------

def test_cancel_reraises_and_cooperatively_stops():
    model = _FakeModel(behavior="cancel")
    chat = _DriverChat(model, preexisted=True)
    req = build_chat_request("go", channel_id=505, request_id=11)
    _run(put_channel_session(req, model))
    with pytest.raises(asyncio.CancelledError):
        _run(chat.chat(req))
    # cooperative stop fired; the SDK (not us) emits the cancelled terminal, so we must NOT have.
    assert model.stop_called is True
    assert chat.terminal_emissions == []
    assert _run(get_channel_session(req)) is None


def test_cancel_during_post_invoke_metadata_still_closes_request(monkeypatch):
    import sage_chat.service as service

    class _MetadataModel(_FakeModel):
        def __init__(self):
            super().__init__(stream=())
            self._active_agent_label = ""
            self.operator_stops = []

        def set_active_agent(self, value):
            self._active_agent_label = value

        async def _emit_operator_stop(self, content, *, status):
            self.operator_stops.append((content, status))

        async def finalize_visibility_turn(self, *, require_final):
            return {"ok": True}

    class _MetadataChat(_DriverChat):
        async def update_channel_metadata(self, request, metadata):
            if metadata == {"agent": "Idle"}:
                raise asyncio.CancelledError()
            return await super().update_channel_metadata(request, metadata)

    monkeypatch.setattr(service, "build_channel_metadata", lambda model: {
        "agent": model._active_agent_label,
    })
    model = _MetadataModel()
    chat = _MetadataChat(model, preexisted=True)
    request = build_chat_request("run then cancel", channel_id=506, request_id=14)
    _run(put_channel_session(request, model))
    with pytest.raises(asyncio.CancelledError):
        _run(chat.chat(request))

    assert model.invoked_with is not None
    assert model.stop_called is True
    assert len(model.operator_stops) == 1
    assert model.operator_stops[0][1] == "cancelled"
    assert _run(get_channel_session(request)) is None


def test_handler_exception_emits_one_error_terminal():
    model = _FakeModel(behavior="error")
    chat = _DriverChat(model)
    req = build_chat_request("go", channel_id=5, request_id=12)
    _run(chat.chat(req))  # run_chat_turn swallows the exception into send_error
    errors = [e for e in chat.emissions if e["kind"] == "error"]
    assert len(errors) == 1
    assert errors[0]["complete_request"] is True
    assert len(chat.terminal_emissions) == 1
    assert model.closed_delegation_statuses == ["error"]


# --------------------------------------------------------------------------------------
# Streaming emitter
# --------------------------------------------------------------------------------------

def test_emitter_skips_empty_and_increments_blocks():
    sent = []

    class _Rec:
        async def send_text(self, request, response_key, content="", metadata=None):
            sent.append((response_key, content))

    req = build_chat_request("x", request_id=3)
    emitter = ChatStreamEmitter(_Rec(), req)
    assert _run(emitter("")) is False       # empty → no send
    assert _run(emitter("a")) is True
    assert _run(emitter("b")) is True
    assert sent == [("assistant:3:1", "a"), ("assistant:3:2", "b")]
    assert emitter.last_response_key == "assistant:3:2"
    assert emitter.last_content == "b"


def test_no_assistant_output_preserves_nonempty_native_return_text():
    chat = _DriverChat(_FakeModel(stream=()))
    _run(chat.chat(build_chat_request("quiet turn", channel_id=5, request_id=13)))

    assert chat.terminal_emissions == [{
        "kind": "complete",
        "response_key": "assistant:13:turn",
        "content": "done",
        "metadata": {"channel_id": 5},
        "complete_request": True,
    }]


def test_native_terminal_appends_deterministic_historical_task_provenance():
    class _ProvenanceModel(_FakeModel):
        def current_request_task_provenance_notice(self):
            return (
                "**Task provenance:** Mythic task 24 was not issued by this request; "
                "its output came from prior or external Mythic task history."
            )

    chat = _DriverChat(
        _ProvenanceModel(stream=(), return_value="The ticket cache contains one entry.")
    )
    _run(chat.chat(build_chat_request("inspect tickets", channel_id=58, request_id=2)))

    assert chat.terminal_emissions[0]["content"] == (
        "The ticket cache contains one entry.\n\n"
        "**Task provenance:** Mythic task 24 was not issued by this request; "
        "its output came from prior or external Mythic task history."
    )


def test_native_error_terminal_appends_deterministic_historical_task_provenance():
    notice = (
        "**Task provenance:** Mythic task 24 was not issued by this request; "
        "its output came from prior or external Mythic task history."
    )

    class _ErrorProvenanceModel(_FakeModel):
        def __init__(self):
            super().__init__(behavior="error", stream=())
            self.recorded_final = ""

        def current_request_task_provenance_notice(self):
            return notice

        async def finalize_visibility_turn(self, *, require_final):
            return {"ok": True}

        def record_request_terminal(self, _status):
            return None

        def record_final_response(self, content, *, response_key):
            self.recorded_final = content
            return "event:error-final"

        def record_final_response_projection(self, _event_id, *, response_key):
            return None

    model = _ErrorProvenanceModel()
    chat = _DriverChat(model)
    _run(chat.chat(build_chat_request("inspect then fail", channel_id=58, request_id=3)))

    assert chat.terminal_emissions == [{
        "kind": "error",
        "response_key": "assistant:3:turn",
        "error": f"boom\n\n{notice}",
        "metadata": {"channel_id": 58, "event_id": "event:error-final"},
        "complete_request": True,
    }]
    assert model.recorded_final == f"boom\n\n{notice}"


@pytest.mark.parametrize("status", ["cancelled", "stopped"])
def test_native_lifecycle_terminal_appends_deterministic_historical_task_provenance(status):
    notice = (
        "**Task provenance:** Mythic task 24 was not issued by this request; "
        "its output came from prior or external Mythic task history."
    )

    class _LifecycleProvenanceModel(_FakeModel):
        def __init__(self):
            super().__init__(stream=())
            self.operator_stops = []

        def current_request_task_provenance_notice(self):
            return notice

        async def _emit_operator_stop(self, content, *, status):
            self.operator_stops.append((content, status))

    model = _LifecycleProvenanceModel()
    _run(
        HeadlessSageChat._stop_and_close_request_lifecycles(
            model,
            status=status,
            reason="operator" if status == "cancelled" else "session_rotated",
        )
    )

    assert len(model.operator_stops) == 1
    content, observed_status = model.operator_stops[0]
    assert content.endswith(f"\n\n{notice}")
    assert observed_status == status


@pytest.mark.parametrize("status", ["cancelled", "stopped"])
def test_native_lifecycle_terminal_without_historical_read_is_byte_exact(status):
    class _LifecycleCurrentOnlyModel(_FakeModel):
        def __init__(self):
            super().__init__(stream=())
            self.operator_stops = []

        def current_request_task_provenance_notice(self):
            return ""

        async def _emit_operator_stop(self, content, *, status):
            self.operator_stops.append((content, status))

    from ai.langgraph.model import stop_notice_for

    reason = "operator" if status == "cancelled" else "session_rotated"
    model = _LifecycleCurrentOnlyModel()
    _run(
        HeadlessSageChat._stop_and_close_request_lifecycles(
            model,
            status=status,
            reason=reason,
        )
    )

    assert model.operator_stops == [(stop_notice_for(reason), status)]


def test_native_cancel_path_emits_provenance_narrative_before_sdk_cancel_terminal():
    notice = (
        "**Task provenance:** Mythic task 24 was not issued by this request; "
        "its output came from prior or external Mythic task history."
    )

    class _CancelledProvenanceModel(_FakeModel):
        def __init__(self):
            super().__init__(behavior="cancel", stream=())
            self.operator_stops = []

        def current_request_task_provenance_notice(self):
            return notice

        async def _emit_operator_stop(self, content, *, status):
            self.operator_stops.append((content, status))

    model = _CancelledProvenanceModel()
    chat = _DriverChat(model)
    request = build_chat_request("inspect then cancel", channel_id=58, request_id=4)

    with pytest.raises(asyncio.CancelledError):
        _run(chat.chat(request))

    # The SDK owns the content-free cancelled status. Sage must first emit one provenance-bearing
    # final narrative through its request lifecycle so historical output is never misattributed.
    assert chat.terminal_emissions == []
    assert len(model.operator_stops) == 1
    content, status = model.operator_stops[0]
    assert content.endswith(f"\n\n{notice}")
    assert status == "cancelled"


def test_native_return_replaces_last_stream_block_as_the_single_terminal():
    chat = _DriverChat(
        _FakeModel(
            stream=("prompt echo", "progress update"),
            return_value="distinct terminal report",
        )
    )
    _run(chat.chat(build_chat_request("objective", channel_id=5, request_id=131)))

    assert chat.terminal_emissions == [{
        "kind": "complete",
        "response_key": "assistant:131:2",
        "content": "distinct terminal report",
        "metadata": {"channel_id": 5},
        "complete_request": True,
    }]


def test_no_assistant_output_uses_nonempty_terminal_fallback_when_native_return_is_blank():
    chat = _DriverChat(_FakeModel(stream=(), return_value="   "))
    _run(chat.chat(build_chat_request("quiet turn", channel_id=5, request_id=130)))

    assert chat.terminal_emissions == [{
        "kind": "complete",
        "response_key": "assistant:130:turn",
        "content": "Completed.",
        "metadata": {"channel_id": 5},
        "complete_request": True,
    }]


def test_terminal_message_carries_observed_runtime_telemetry():
    class _TelemetryModel(_FakeModel):
        def controller_runtime_telemetry(self):
            return {
                "policy_mode": "llm",
                "model_calls": 2,
                "semantic_transaction_count": 2,
                "authorized_transaction_count": 2,
                "semantic_policy_coverage": 1.0,
            }

    chat = _DriverChat(_TelemetryModel(stream=("final",)))
    _run(chat.chat(build_chat_request("objective", channel_id=5, request_id=14)))

    terminal = chat.terminal_emissions[0]
    assert terminal["response_key"] == "assistant:14:1"
    assert terminal["metadata"]["runtime_telemetry"]["policy_mode"] == "llm"
    assert terminal["metadata"]["runtime_telemetry"]["semantic_policy_coverage"] == 1.0


def test_native_chat_publishes_retry_wait_metadata_before_sleep():
    from ai.provider_retry import Policy, RetryState, RetryingAsyncHTTPTransport

    class _RetryModel(_FakeModel):
        def __init__(self):
            super().__init__(stream=("finished",))
            self._provider_retry_state = RetryState(Policy())

        async def invoke(self, prompt, is_interactive=False):
            responses = [
                httpx.Response(429, headers={"retry-after": "0.001"},
                               json={"error": {"code": "rate_limit_exceeded"}}),
                httpx.Response(200, json={"ok": True}),
            ]
            transport = RetryingAsyncHTTPTransport(
                httpx.MockTransport(lambda _request: responses.pop(0)),
                self._provider_retry_state,
            )
            async with httpx.AsyncClient(transport=transport) as client:
                assert (await client.get("https://unit.invalid")).status_code == 200
            return await super().invoke(prompt, is_interactive=is_interactive)

        def controller_runtime_telemetry(self):
            return {"provider_retry": self._provider_retry_state.snapshot()}

    chat = _DriverChat(_RetryModel())
    _run(chat.chat(build_chat_request("offline", channel_id=5, request_id=140)))
    progress = [e for e in chat.emissions if e["response_key"] == "provider_retry:140"]
    assert len(progress) == 3
    assert len(progress[0]["metadata"]["runtime_telemetry"]["provider_retry"]["wait_pending"]) == 1
    assert progress[0]["metadata"]["runtime_telemetry"]["provider_retry"]["wait_pending"][0]["sleep_started_at_epoch"] is None
    assert progress[1]["metadata"]["runtime_telemetry"]["provider_retry"]["wait_pending"][0]["sleep_started_at_epoch"] is not None
    assert progress[2]["metadata"]["runtime_telemetry"]["provider_retry"]["wait_pending"] == []
    assert len(chat.terminal_emissions) == 1


def test_emit_tool_use_produces_tool_use_card():
    chat = HeadlessSageChat()
    req = build_chat_request("x")
    emitter = ChatStreamEmitter(chat, req)

    assert _run(emitter.emit_tool_use(
        tool_call_id="call_1",
        tool_name="search_credentials",
        tool_source="mythic",
        status="started",
        content="Using Mythic tool `search_credentials`...",
        complete=False,
        arguments_present=True,
    )) is True

    assert len(chat.emissions) == 1
    emitted = chat.emissions[0]
    assert emitted["response_key"] == "tool_use:call_1:search_credentials"
    assert emitted["metadata"]["special_type"] == "tool_use"
    tool_use = emitted["metadata"]["tool_use"]
    assert tool_use["status"] == "started"
    assert tool_use["tool_name"] == "search_credentials"
    assert tool_use["tool_source"] == "mythic"
    assert tool_use["arguments_present"] is True
    assert "delegation_id" not in emitted["metadata"]
    assert "delegation_name" not in emitted["metadata"]
    assert "delegation_id" not in tool_use
    assert "delegation_name" not in tool_use


def test_emit_tool_use_ships_full_output_lazily():
    """Large result: result_preview holds a short preview; tool_use.output carries the full raw result
    (Mythic serves that lazily via 'View output', so it never inflates the chat message)."""
    chat = HeadlessSageChat()
    emitter = ChatStreamEmitter(chat, build_chat_request("x"))
    assert _run(emitter.emit_tool_use(
        tool_call_id="call_9", tool_name="get_task_history_for_callback", tool_source="mythic",
        status="completed", content="finished", complete=True,
        result_preview="preview…[View output]", output="FULL RAW RESULT " * 500,
    )) is True
    tool_use = chat.emissions[-1]["metadata"]["tool_use"]
    assert tool_use["result_preview"] == "preview…[View output]"
    assert tool_use["output"].startswith("FULL RAW RESULT")


def test_emit_tool_use_small_result_has_no_lazy_output():
    """Small result stays fully inline (result_preview) with no separate lazy output field."""
    chat = HeadlessSageChat()
    emitter = ChatStreamEmitter(chat, build_chat_request("x"))
    assert _run(emitter.emit_tool_use(
        tool_call_id="call_1", tool_name="whoami", tool_source="mythic",
        status="completed", content="done", complete=True,
        result_preview="CORP\\kevin", output=None,
    )) is True
    tool_use = chat.emissions[-1]["metadata"]["tool_use"]
    assert tool_use["result_preview"] == "CORP\\kevin"
    assert "output" not in tool_use          # nothing lazy for a small result


def test_emit_subagent_status_produces_subagent_card():
    chat = HeadlessSageChat()
    req = build_chat_request("x")
    emitter = ChatStreamEmitter(chat, req)

    assert _run(emitter.emit_subagent_status(
        title="List all domains",
        prompt="List all active domains and report the source of each one.",
        delegation_id="bloodhound:1",
        delegation_name="BloodHound",
        status="running",
        tool_count=0,
        icon="BH",
    )) is True

    assert len(chat.emissions) == 1
    emitted = chat.emissions[0]
    assert emitted["kind"] == "response"
    assert emitted["metadata"]["special_type"] == "subagent"
    assert emitted["metadata"]["delegation_id"] == "bloodhound:1"
    assert emitted["metadata"]["delegation_name"] == "BloodHound"
    subagent = emitted["metadata"]["subagent"]
    assert subagent["title"] == "List all domains"
    assert subagent["prompt"] == "List all active domains and report the source of each one."
    assert subagent["status"] == "running"
    assert subagent["tool_count"] == 0
    assert subagent["icon"] == "BH"


def test_finished_subagent_card_carries_summary_without_duplicate_content():
    chat = HeadlessSageChat()
    emitter = ChatStreamEmitter(chat, build_chat_request("x"))

    assert _run(emitter.emit_subagent_status(
        title="List callbacks",
        prompt="List current callbacks.",
        delegation_id="mythic_operator:1",
        delegation_name="Mythic_Operator",
        status="finished",
        summary="Two active callbacks were found.",
        content="",
        complete=True,
    )) is True

    emitted = chat.emissions[0]
    assert emitted["metadata"]["subagent"]["summary"] == "Two active callbacks were found."
    assert emitted["content"] == ""


def test_emit_subagent_status_forwards_icon_color():
    """A provided icon_color reaches the subagent card metadata (fixes per-card random colors)."""
    chat = HeadlessSageChat()
    req = build_chat_request("x")
    emitter = ChatStreamEmitter(chat, req)

    assert _run(emitter.emit_subagent_status(
        title="List all domains",
        delegation_id="bloodhound:1",
        delegation_name="BloodHound",
        status="running",
        tool_count=0,
        icon="BH",
        icon_color="#E5484D",
    )) is True

    subagent = chat.emissions[0]["metadata"]["subagent"]
    assert subagent["icon_color"] == "#E5484D"


def test_delegation_color_is_deterministic_and_frontmatter_driven():
    """Model._delegation_color pins one stable color per agent, resolved in the documented order:
    the agent's prompt frontmatter ``color:`` (operator-editable), then the built-in fallback
    palette, then '' (Mythic auto-derives)."""
    from ai.langgraph.model import Model
    from ai.langgraph.prompt_loader import load_prompt_meta

    # Frontmatter is authoritative for any agent that ships a prompt file. Assert the resolution
    # contract, not a literal: an operator recoloring a card is a supported edit, not a failure.
    for agent, prompt in (("BloodHound", "bloodhound"), ("Mythic_Operator", "mythic_operator")):
        assert Model._delegation_color(agent) == load_prompt_meta(prompt)["color"].strip()
    # No prompt file at all → the built-in fallback palette supplies the color.
    assert Model._delegation_color("Execution") == "#3B82F6"
    # Same agent → same color every call (the whole point — no per-card drift).
    assert Model._delegation_color("BloodHound") == Model._delegation_color("BloodHound")
    # Unknown agent with no prompt file / no frontmatter color → empty (UI derives).
    assert Model._delegation_color("Nonexistent_Agent") == ""


def test_emit_agent_text_is_delegation_tagged_not_main_text():
    chat = HeadlessSageChat()
    req = build_chat_request("x")
    emitter = ChatStreamEmitter(chat, req)

    assert _run(emitter.emit_agent_text(
        content="I'll inspect callback state",
        delegation_id="mythic_operator:1",
        delegation_name="Mythic_Operator",
    )) is True

    assert len(chat.emissions) == 1
    emitted = chat.emissions[0]
    assert emitted["response_key"].startswith("agent_text:mythic_operator:1:")
    assert not emitted["response_key"].startswith("assistant:")
    assert emitted["metadata"]["delegation_id"] == "mythic_operator:1"
    assert emitted["metadata"]["delegation_name"] == "Mythic_Operator"


def test_emit_tool_use_includes_delegation_metadata_when_provided():
    chat = HeadlessSageChat()
    req = build_chat_request("x")
    emitter = ChatStreamEmitter(chat, req)

    assert _run(emitter.emit_tool_use(
        tool_call_id="call_2",
        tool_name="list_domains",
        tool_source="mcp",
        status="started",
        content="Using MCP tool `list_domains`...",
        complete=False,
        delegation_id="bloodhound:1",
        delegation_name="BloodHound",
    )) is True

    emitted = chat.emissions[0]
    assert emitted["metadata"]["delegation_id"] == "bloodhound:1"
    assert emitted["metadata"]["delegation_name"] == "BloodHound"
    tool_use = emitted["metadata"]["tool_use"]
    assert tool_use["delegation_id"] == "bloodhound:1"
    assert tool_use["delegation_name"] == "BloodHound"


def test_emit_tool_use_started_then_finished_reuse_key():
    chat = HeadlessSageChat()
    req = build_chat_request("x")
    emitter = ChatStreamEmitter(chat, req)

    assert _run(emitter.emit_tool_use(
        tool_call_id="call_1",
        tool_name="search_credentials",
        tool_source="mythic",
        status="started",
        content="Using Mythic tool `search_credentials`...",
        complete=False,
        arguments_present=True,
    )) is True
    assert _run(emitter.emit_tool_use(
        tool_call_id="call_1",
        tool_name="search_credentials",
        tool_source="mythic",
        status="completed",
        content="Tool `search_credentials` finished.",
        complete=True,
        result_preview="ok done",
    )) is True

    assert len(chat.emissions) == 2
    started, finished = chat.emissions
    assert started["response_key"] == "tool_use:call_1:search_credentials"
    assert finished["response_key"] == "tool_use:call_1:search_credentials"
    assert started["status"] == "streaming"
    assert finished["status"] == "complete"
    assert finished["metadata"]["tool_use"]["result_preview"] == "ok done"
    assert finished["metadata"]["tool_use"]["status"] == "completed"


def test_lifecycle_event_id_is_shared_by_tool_evidence_and_projection():
    chat = HeadlessSageChat()
    request = build_chat_request("x", request_id=34)
    emitter = ChatStreamEmitter(chat, request)
    event_id = "tool:stable-lifecycle-id"

    for status, complete in (("started", False), ("completed", True)):
        assert _run(emitter.emit_tool_use(
            event_id=event_id,
            tool_call_id="provider-reused-id",
            tool_name="list_callbacks",
            tool_source="mythic",
            status=status,
            content=status,
            complete=complete,
        ))

    assert [row["response_key"] for row in chat.emissions] == [
        f"event:{event_id}",
        f"event:{event_id}",
    ]
    assert all(
        row["metadata"]["event_id"] == event_id
        for row in chat.emissions
    )


def test_stop_final_text_projection_carries_the_lifecycle_event_id():
    chat = HeadlessSageChat()
    emitter = ChatStreamEmitter(
        chat,
        build_chat_request("stop", request_id=35),
    )

    assert _run(emitter.emit_final_response(
        event_id="final_response:stable-id",
        content="Session stopped.",
    ))

    assert chat.emissions == [{
        "kind": "text",
        "response_key": "event:final_response:stable-id",
        "content": "Session stopped.",
        "metadata": {"event_id": "final_response:stable-id"},
    }]


def test_subagent_lifecycle_reuses_key_and_tags_tool_card():
    chat = HeadlessSageChat()
    req = build_chat_request("x")
    emitter = ChatStreamEmitter(chat, req)
    delegation_id = "bloodhound:1"

    assert _run(emitter.emit_subagent_status(
        title="List all domains",
        prompt="List all active domains and report the source of each one.",
        delegation_id=delegation_id,
        delegation_name="BloodHound",
        status="running",
        tool_count=0,
        icon="BH",
    )) is True
    assert _run(emitter.emit_tool_use(
        tool_call_id="call_3",
        tool_name="list_domains",
        tool_source="mcp",
        status="started",
        content="Using MCP tool `list_domains`...",
        complete=False,
        delegation_id=delegation_id,
        delegation_name="BloodHound",
    )) is True
    assert _run(emitter.emit_subagent_status(
        title="List all domains",
        prompt="List all active domains and report the source of each one.",
        delegation_id=delegation_id,
        delegation_name="BloodHound",
        status="running",
        tool_count=1,
        icon="BH",
    )) is True
    assert _run(emitter.emit_subagent_status(
        title="List all domains",
        prompt="List all active domains and report the source of each one.",
        delegation_id=delegation_id,
        delegation_name="BloodHound",
        status="finished",
        tool_count=1,
        icon="BH",
        content="Found one domain.",
        complete=True,
    )) is True

    subagent_emissions = [
        emitted for emitted in chat.emissions
        if emitted["metadata"]["special_type"] == "subagent"
    ]
    tool_emissions = [
        emitted for emitted in chat.emissions
        if emitted["metadata"]["special_type"] == "tool_use"
    ]
    assert len(subagent_emissions) == 3
    assert {emitted["response_key"] for emitted in subagent_emissions} == {"subagent:bloodhound_1"}
    assert subagent_emissions[0]["metadata"]["subagent"]["tool_count"] == 0
    assert subagent_emissions[1]["metadata"]["subagent"]["tool_count"] == 1
    assert subagent_emissions[2]["metadata"]["subagent"]["status"] == "finished"
    assert [
        emitted["metadata"]["subagent"]["prompt"]
        for emitted in subagent_emissions
    ] == [
        "List all active domains and report the source of each one.",
        "List all active domains and report the source of each one.",
        "List all active domains and report the source of each one.",
    ]
    assert subagent_emissions[2]["complete"] is True
    assert subagent_emissions[2]["content"] == "Found one domain."
    assert len(tool_emissions) == 1
    assert tool_emissions[0]["metadata"]["delegation_id"] == delegation_id
    assert tool_emissions[0]["metadata"]["tool_use"]["delegation_id"] == delegation_id


def test_control_tools_do_not_render_operator_cards():
    from ai.langgraph.model import _is_control_tool

    assert _is_control_tool("handback_to_supervisor") is True
    assert _is_control_tool("summarize_and_handback") is True
    assert _is_control_tool("transfer_to_Mythic_Operator") is True
    assert _is_control_tool("respond_to_user") is True
    assert _is_control_tool("request_continuation") is True
    assert _is_control_tool("execute_capability") is False
    assert _is_control_tool("list_callbacks") is False
    assert _is_control_tool("") is False


def test_supervisor_handoff_text_streams_once_but_tool_only_handoff_stays_silent():
    from ai.langgraph.model import Model
    from langchain_core.messages import AIMessage

    model = Model.__new__(Model)
    model.channel_id = 7
    model.verbose = True
    model._streamed_supervisor_message_keys = set()
    streamed = []

    async def _stream(content):
        streamed.append(content)
        return True

    model._stream_message_to_mythic = _stream
    handoff = AIMessage(
        content="I found the callback inventory and need Mythic-specific verification.",
        name="Supervisor",
        tool_calls=[{
            "id": "handoff-1",
            "name": "transfer_to_Mythic_Operator",
            "args": {"task_description": "Verify callbacks"},
            "type": "tool_call",
        }],
    )
    event = {"Supervisor": {"supervisor_messages": [handoff]}}

    _run(model._process_stream_event(event))
    _run(model._process_stream_event(event))
    _run(model._process_stream_event({
        "Supervisor": {"supervisor_messages": [AIMessage(
            content="",
            name="Supervisor",
            tool_calls=[{
                "id": "handoff-2",
                "name": "transfer_to_BloodHound",
                "args": {},
                "type": "tool_call",
            }],
        )]},
    }))

    assert streamed == ["I found the callback inventory and need Mythic-specific verification.\n"]


def test_message_capture_marks_real_agent_activity_not_summarization():
    from uuid import uuid4
    from ai.langgraph.model import MessageCaptureCallback

    active = []
    callback = MessageCaptureCallback("MCP_Manager", activity_func=active.append)
    _run(callback.on_chat_model_start({}, [], run_id=uuid4(), metadata={}))
    _run(callback.on_chat_model_start(
        {}, [], run_id=uuid4(), metadata={"lc_source": "summarization"}
    ))

    assert active == ["MCP_Manager"]


class _SubagentStatusRecorder:
    def __init__(self):
        self.calls = []

    async def emit_subagent_status(self, **kwargs):
        self.calls.append(kwargs)
        return True


def test_delegation_reentry_same_source_seq_keeps_one_card():
    from ai.langgraph.model import Model

    emitter = _SubagentStatusRecorder()
    model = Model.__new__(Model)
    model._active_delegations = {}
    model._delegation_seq = 0
    model._response_emitter = emitter

    _run(model._open_delegation("Mythic_Operator", "do X", 7))
    _run(model._open_delegation("Mythic_Operator", "do X", 7))

    assert len(emitter.calls) == 1
    assert emitter.calls[0]["delegation_id"] == "mythic_operator:1"
    assert model._active_delegations["Mythic_Operator"]["source_seq"] == 7

    _run(model._open_delegation("Mythic_Operator", "do Y", 9))

    running_calls = [call for call in emitter.calls if call["status"] == "running"]
    assert [call["delegation_id"] for call in running_calls] == [
        "mythic_operator:1",
        "mythic_operator:2",
    ]
    assert model._active_delegations["Mythic_Operator"]["source_seq"] == 9


def test_delegation_card_uses_short_title_but_retains_full_instruction():
    from ai.langgraph.model import Model

    emitter = _SubagentStatusRecorder()
    model = Model.__new__(Model)
    model._active_delegations = {}
    model._delegation_seq = 0
    model._response_emitter = emitter

    instruction = "List all active Mythic callbacks and report each host, user, and integrity level."
    _run(model._open_delegation("Mythic_Operator", instruction, 7, title="List active callbacks"))
    _run(model._bump_delegation_progress("Mythic_Operator"))
    _run(model._close_delegation("Mythic_Operator"))

    assert emitter.calls[0]["title"] == "List active callbacks"
    assert emitter.calls[0]["prompt"] == instruction
    assert emitter.calls[1]["prompt"] == instruction
    assert emitter.calls[2]["prompt"] == instruction
    assert emitter.calls[2]["complete"] is True


def test_delegation_safety_close_falls_back_to_last_text():
    from ai.langgraph.model import Model

    emitter = _SubagentStatusRecorder()
    model = Model.__new__(Model)
    model._response_emitter = emitter
    model._active_delegations = {
        "Mythic_Operator": {
            "id": "mythic_operator:1",
            "name": "Mythic_Operator",
            "title": "do X",
            "tool_count": 2,
            "icon": "MO",
            "source_seq": 7,
            "last_text": "Callback 1 history shows only failed tasks.",
        }
    }

    _run(model._close_delegation("Mythic_Operator"))

    assert len(emitter.calls) == 1
    finished = emitter.calls[0]
    assert finished["content"] == ""
    assert finished["summary"] == "Callback 1 history shows only failed tasks."
    assert finished["status"] == "finished"
    assert finished["complete"] is True
    assert finished["tool_count"] == 2


def test_delegation_close_prefers_final_summary_then_explicit_content():
    from ai.langgraph.model import Model

    emitter = _SubagentStatusRecorder()
    model = Model.__new__(Model)
    model._response_emitter = emitter
    delegation = {
        "id": "mythic_operator:1",
        "name": "Mythic_Operator",
        "title": "do X",
        "tool_count": 3,
        "icon": "MO",
        "source_seq": 7,
        "last_text": "mid-run reasoning line",
        "final_summary": "",
    }

    model._active_delegations = {"Mythic_Operator": dict(delegation)}
    _run(model._capture_delegation_final_summary("Mythic_Operator", "DONE: dumped 4 hashes from DC01"))
    _run(model._close_delegation("Mythic_Operator"))
    assert emitter.calls[-1]["content"] == "DONE: dumped 4 hashes from DC01"

    model._active_delegations = {"Mythic_Operator": dict(delegation)}
    _run(model._capture_delegation_final_summary("Mythic_Operator", "DONE: dumped 4 hashes from DC01"))
    _run(model._close_delegation("Mythic_Operator", content="explicit copy-back summary"))
    assert emitter.calls[-1]["content"] == "explicit copy-back summary"


# --------------------------------------------------------------------------------------
# Config precedence + session key
# --------------------------------------------------------------------------------------

def test_config_precedence_config_over_secret_over_env(monkeypatch):
    monkeypatch.setenv("provider", "ollama")
    monkeypatch.setenv("model", "env-model")
    req = build_chat_request(
        "hi",
        config={"provider": "anthropic"},           # Config wins over Secret + env
        secrets={"model": "secret-model", "API_KEY": "sk-abc"},  # Secret wins over env
    )
    kwargs = build_model_kwargs(req)
    assert kwargs["provider"] == "anthropic"
    assert kwargs["model"] == "secret-model"
    assert kwargs["config"]["configurable"]["api_key"] == "sk-abc"
    # neutral placeholders — chat has no task
    assert kwargs["task_id"] == 0 and kwargs["agent_task_id"] == ""
    assert kwargs["operation_id"] == req.OperationID


def test_mode_auto_needs_no_autonomy_flag():
    req = build_chat_request("hi", config={"mode": "auto"})
    kwargs = build_model_kwargs(req)
    assert kwargs["mode"] == "auto"
    assert "autonomous_solve" not in kwargs  # auto's lane and stop come from Mode alone


def test_build_model_kwargs_threads_eval_force_prefix_from_channel_config(monkeypatch):
    monkeypatch.setenv("SAGE_EVAL_FORCE_CAPABILITY_PREFIX_JSON", '[{"capability":"env"}]')
    raw = '[{"capability":"read-managed-local-admin-secret","exact_target":"target=blue-ops01"}]'
    req = build_chat_request("hi", config={"SAGE_EVAL_FORCE_CAPABILITY_PREFIX_JSON": raw})

    kwargs = build_model_kwargs(req)

    assert kwargs["eval_force_capability_prefix_json"] == raw


def test_build_model_kwargs_threads_absolute_eval_deadline_from_channel_config():
    req = build_chat_request("hi", config={"SAGE_EVAL_ARM_DEADLINE_EPOCH": "1789325100.25"})

    kwargs = build_model_kwargs(req)

    assert kwargs["eval_arm_deadline_epoch"] == 1789325100.25


def test_channel_session_key_is_channel_id():
    req = build_chat_request("hi", channel_id=77)
    assert channel_session_key(req) == "77"


def test_channel_checkpoint_generations_are_stable_per_model_and_unique_across_replacements():
    req = build_chat_request("hi", channel_id=77)
    first = _FakeModel()
    second = _FakeModel()

    first_id = bind_channel_thread_id(req, first)
    assert bind_channel_thread_id(req, first) == first_id
    second_id = bind_channel_thread_id(req, second)

    assert first_id.startswith("77:generation:")
    assert second_id.startswith("77:generation:")
    assert first_id != second_id


# --------------------------------------------------------------------------------------
# Slash commands
# --------------------------------------------------------------------------------------

from mythic_container.ChatBase import ChatSlashCommandInvocation
from sage_chat.slash import handle_slash, SLASH_COMMANDS


def _slash_req(name, argument="", channel_id=5, request_id=1):
    r = build_chat_request("", channel_id=channel_id, request_id=request_id)
    r.SlashCommand = ChatSlashCommandInvocation(name=name, argument=argument)
    return r


def test_slash_commands_declared():
    assert {c.Name for c in SLASH_COMMANDS} == {"findings", "watcher", "state", "list", "tools", "mode", "goal", "model", "stop", "mcp", "bloodhound", "sandbox", "report", "acp", "skills", "skill", "callback-root", "uploads"}


def test_slash_findings_is_canonical_with_hidden_singular_alias():
    class _FindingChat(HeadlessSageChat):
        def __init__(self):
            super().__init__()
            self.calls = []

        async def handle_finding_command(self, request, model):
            self.calls.append((request.OperationID, model))
            return "canonical findings"

    chat = _FindingChat()
    handled = _run(handle_slash(chat, _slash_req("findings"), None, "slash:1"))
    assert handled is True
    assert chat.calls == [(1, None)]
    assert chat.terminal_emissions[-1]["content"] == "canonical findings"

    handled = _run(handle_slash(chat, _slash_req("finding"), None, "slash:2"))
    assert handled is True
    assert chat.calls == [(1, None), (1, None)]
    assert chat.terminal_emissions[-1]["content"] == "canonical findings"

    handled = _run(
        handle_slash(chat, _slash_req("findings", "extra"), None, "slash:3")
    )
    assert handled is True
    assert chat.calls == [(1, None), (1, None)]
    assert chat.terminal_emissions[-1]["content"].startswith("Usage: `/findings`")


def test_slash_state_no_session_is_handled_with_one_terminal(monkeypatch):
    from sage_chat import slash

    async def _no_resolve(model, request):  # no Mythic in unit tests — simulate an unresolvable operation
        return None

    monkeypatch.setattr(slash, "_resolve_chat_ledger", _no_resolve)
    chat = HeadlessSageChat()
    handled = _run(handle_slash(chat, _slash_req("state"), None, "slash:1"))
    assert handled is True
    assert len(chat.terminal_emissions) == 1
    assert "start a session" in chat.emissions[-1]["content"]


def test_slash_mode_show_then_set():
    chat = HeadlessSageChat()

    class _M:
        mode = "supervised"
        _chat_request_config_signature = "base-signature"

    m = _M()
    _run(handle_slash(chat, _slash_req("mode"), m, "slash:1"))
    assert "supervised" in chat.emissions[-1]["content"]
    _run(handle_slash(chat, _slash_req("mode", "auto"), m, "slash:2"))
    assert m.mode == "auto"
    assert m._chat_mode_override == "auto"
    assert m._chat_mode_override_base_signature == "base-signature"


def test_structured_unknown_slash_names_fail_closed_without_model_fallthrough():
    for index, name in enumerate(("findingss", "findingx", "frobnicate", ""), start=1):
        chat = HeadlessSageChat()
        handled = _run(
            handle_slash(chat, _slash_req(name), None, f"slash:{index}")
        )
        assert handled is True
        assert len(chat.terminal_emissions) == 1
        assert chat.terminal_emissions[0]["content"].startswith(
            "Unknown Sage slash command"
        )


def test_slash_mcp_and_bloodhound_declared():
    assert {c.Name for c in SLASH_COMMANDS} >= {"mcp", "bloodhound", "sandbox"}


def test_slash_mcp_list_empty():
    from ai import mcp as mcpmod
    import sage_chat.slash as slashmod
    orig = mcpmod.MCPManager.get_connected_servers
    mcpmod.MCPManager.get_connected_servers = lambda: []
    try:
        chat = HeadlessSageChat()
        _run(handle_slash(chat, _slash_req("mcp", "list"), None, "slash:1"))
        assert "No MCP servers connected" in chat.emissions[-1]["content"]
    finally:
        mcpmod.MCPManager.get_connected_servers = orig


def test_slash_mcp_connect_invalid_json():
    chat = HeadlessSageChat()
    _run(handle_slash(chat, _slash_req("mcp", "connect {not valid}"), None, "slash:1"))
    assert "Invalid JSON" in chat.emissions[-1]["content"]


def test_slash_mcp_connect_rejects_nonlist_read_only_tool_policy():
    chat = HeadlessSageChat()
    _run(handle_slash(
        chat,
        _slash_req(
            "mcp",
            'connect {"type":"sse","name":"Nemesis","url":"https://nemesis.local/mcp",'
            '"read_only_tools":"search-files"}',
        ),
        None,
        "slash:1",
    ))
    assert "must be a JSON list" in chat.emissions[-1]["content"]


def test_slash_mcp_connect_rejects_whitespace_normalized_tool_authority():
    chat = HeadlessSageChat()
    _run(handle_slash(
        chat,
        _slash_req(
            "mcp",
            'connect {"type":"sse","name":"Nemesis","url":"https://nemesis.local/mcp",'
            '"read_only_tools":[" search-files"]}',
        ),
        None,
        "slash:1",
    ))
    assert "without surrounding whitespace" in chat.emissions[-1]["content"]


def test_slash_mcp_connect_sse_passes_tls_and_timeout_options(monkeypatch):
    from ai import mcp as mcpmod

    captured = {}

    class _Config:
        extra_params = None

    sentinel = _Config()

    def _sse_config(**kwargs):
        captured.update(kwargs)
        return sentinel

    async def _connect(conf):
        assert conf is sentinel
        return True, None

    monkeypatch.setattr(mcpmod, "create_sse_config", _sse_config)
    monkeypatch.setattr(mcpmod.MCPManager, "connect_server", _connect)

    chat = HeadlessSageChat()
    _run(
        handle_slash(
            chat,
            _slash_req(
                "mcp",
                'connect {"type":"sse","name":"Nemesis","url":"https://nemesis.local/mcp/sse",'
                '"headers":{"Authorization":"Basic bjpu"},"timeout":12,"sse_read_timeout":45,'
                '"ssl_verify":false,"session_kwargs":{"read_timeout_seconds":90},'
                '"read_only_tools":["search-files","count-files","search-files"],'
                '"sage_execution_class":"non_target_control_plane"}',
            ),
            None,
            "slash:1",
        )
    )

    assert captured == {
        "name": "Nemesis",
        "url": "https://nemesis.local/mcp/sse",
        "headers": {"Authorization": "Basic bjpu"},
        "timeout": 12,
        "sse_read_timeout": 45,
        "ssl_verify": False,
        "session_kwargs": {"read_timeout_seconds": 90},
        "sage_execution_class": "non_target_control_plane",
    }
    assert sentinel.extra_params == {"read_only_tools": ["search-files", "count-files"]}
    assert "Connected MCP server `Nemesis`" in chat.emissions[-1]["content"]


def test_slash_mcp_disconnect(monkeypatch):
    from ai import mcp as mcpmod

    async def _disc(name):
        return True

    monkeypatch.setattr(mcpmod.MCPManager, "disconnect_server", _disc)
    chat = HeadlessSageChat()
    _run(handle_slash(chat, _slash_req("mcp", "disconnect srv1"), None, "slash:1"))
    assert "Disconnected MCP server `srv1`" in chat.emissions[-1]["content"]


def test_slash_mcp_call_invokes_one_exact_locally_allowlisted_tool(monkeypatch):
    from ai import mcp as mcpmod

    observed = {}

    class _Config:
        extra_params = {"read_only_tools": ["search-files"]}

    class _Tool:
        name = "search-files"

        async def ainvoke(self, arguments):
            observed["arguments"] = arguments
            return {"rows": [{"path": "a.txt"}]}

    monkeypatch.setattr(mcpmod.MCPManager, "configs", {"Nemesis": _Config()}, raising=False)
    monkeypatch.setattr(mcpmod.MCPManager, "get_connected_servers", lambda: ["Nemesis"])
    monkeypatch.setattr(mcpmod.MCPManager, "get_tools_by_server", lambda server: [_Tool()] if server == "Nemesis" else [])
    monkeypatch.setattr(mcpmod.MCPManager, "is_bloodhound_server", lambda server: False)

    chat = HeadlessSageChat()
    _run(handle_slash(
        chat,
        _slash_req("mcp", 'call Nemesis search-files {"query":"hello"}'),
        None,
        "slash:1",
    ))

    assert observed["arguments"] == {"query": "hello"}
    assert "MCP result — `Nemesis.search-files`" in chat.emissions[-1]["content"]
    assert '"path": "a.txt"' in chat.emissions[-1]["content"]


@pytest.mark.parametrize(
    ("argument", "expected"),
    [
        ('call Nemesis search-files {"query":"hello"}', "no local `read_only_tools` allowlist"),
        ('call Other search-files {"query":"hello"}', "no connected server named exactly `Other`"),
        ('call Nemesis search-files {not-json}', "Invalid JSON"),
    ],
)
def test_slash_mcp_call_denies_without_exact_local_authority(monkeypatch, argument, expected):
    from ai import mcp as mcpmod

    class _Config:
        extra_params = {}

    class _Tool:
        name = "search-files"

    monkeypatch.setattr(mcpmod.MCPManager, "configs", {"Nemesis": _Config()}, raising=False)
    monkeypatch.setattr(mcpmod.MCPManager, "get_connected_servers", lambda: ["Nemesis"])
    monkeypatch.setattr(mcpmod.MCPManager, "get_tools_by_server", lambda server: [_Tool()] if server == "Nemesis" else [])
    monkeypatch.setattr(mcpmod.MCPManager, "is_bloodhound_server", lambda server: False)

    chat = HeadlessSageChat()
    _run(handle_slash(chat, _slash_req("mcp", argument), None, "slash:1"))

    assert expected in chat.emissions[-1]["content"]


@pytest.mark.parametrize(
    "raw_json",
    [
        '{"outer":{"key":1,"key":2}}',
        '{"value":NaN}',
        '{"value":Infinity}',
        '{"value":-Infinity}',
        '{"value":1e999}',
    ],
)
def test_slash_mcp_call_rejects_ambiguous_or_nonfinite_json_without_invocation(
    monkeypatch, raw_json
):
    from ai import mcp as mcpmod

    invocations = []

    class _Config:
        extra_params = {"read_only_tools": ["search-files"]}

    class _Tool:
        name = "search-files"

        async def ainvoke(self, arguments):
            invocations.append(arguments)
            return {}

    monkeypatch.setattr(mcpmod.MCPManager, "configs", {"Nemesis": _Config()}, raising=False)
    monkeypatch.setattr(mcpmod.MCPManager, "get_connected_servers", lambda: ["Nemesis"])
    monkeypatch.setattr(mcpmod.MCPManager, "get_tools_by_server", lambda server: [_Tool()])
    monkeypatch.setattr(mcpmod.MCPManager, "is_bloodhound_server", lambda server: False)

    chat = HeadlessSageChat()
    _run(handle_slash(
        chat,
        _slash_req("mcp", f"call Nemesis search-files {raw_json}"),
        None,
        "slash:1",
    ))

    assert "Invalid JSON for `/mcp call`" in chat.emissions[-1]["content"]
    assert invocations == []


def test_slash_mcp_call_denies_duplicate_or_malformed_tool_registry(monkeypatch):
    from ai import mcp as mcpmod

    class _Config:
        extra_params = {"read_only_tools": ["search-files"]}

    class _Tool:
        def __init__(self, name):
            self.name = name

    monkeypatch.setattr(mcpmod.MCPManager, "configs", {"Nemesis": _Config()}, raising=False)
    monkeypatch.setattr(mcpmod.MCPManager, "get_connected_servers", lambda: ["Nemesis"])
    monkeypatch.setattr(mcpmod.MCPManager, "is_bloodhound_server", lambda server: False)

    monkeypatch.setattr(
        mcpmod.MCPManager,
        "get_tools_by_server",
        lambda server: [_Tool("search-files"), _Tool("search-files")],
    )
    duplicate_chat = HeadlessSageChat()
    _run(handle_slash(
        duplicate_chat,
        _slash_req("mcp", 'call Nemesis search-files {"query":"hello"}'),
        None,
        "slash:1",
    ))
    assert "duplicate tools named `search-files`" in duplicate_chat.emissions[-1]["content"]

    monkeypatch.setattr(
        mcpmod.MCPManager,
        "get_tools_by_server",
        lambda server: [_Tool(" search-files")],
    )
    malformed_chat = HeadlessSageChat()
    _run(handle_slash(
        malformed_chat,
        _slash_req("mcp", 'call Nemesis search-files {"query":"hello"}'),
        None,
        "slash:1",
    ))
    assert "exposes malformed tool names" in malformed_chat.emissions[-1]["content"]


def test_slash_mcp_call_denies_duplicate_unselected_catalog_names(monkeypatch):
    from ai import mcp as mcpmod

    invocations = []

    class _Config:
        extra_params = {"read_only_tools": ["search-files"]}

    class _Tool:
        def __init__(self, name):
            self.name = name

        async def ainvoke(self, arguments):
            invocations.append(arguments)
            return {}

    monkeypatch.setattr(mcpmod.MCPManager, "configs", {"Nemesis": _Config()}, raising=False)
    monkeypatch.setattr(mcpmod.MCPManager, "get_connected_servers", lambda: ["Nemesis"])
    monkeypatch.setattr(
        mcpmod.MCPManager,
        "get_tools_by_server",
        lambda server: [_Tool("search-files"), _Tool("other"), _Tool("other")],
    )
    monkeypatch.setattr(mcpmod.MCPManager, "is_bloodhound_server", lambda server: False)

    chat = HeadlessSageChat()
    _run(handle_slash(
        chat,
        _slash_req("mcp", 'call Nemesis search-files {"query":"hello"}'),
        None,
        "slash:1",
    ))

    assert "exposes duplicate tool names" in chat.emissions[-1]["content"]
    assert invocations == []


def test_slash_mcp_call_denies_canonical_bloodhound_server(monkeypatch):
    from ai import mcp as mcpmod

    class _Config:
        extra_params = {"read_only_tools": ["cypher_query"]}

    class _Tool:
        name = "cypher_query"

    monkeypatch.setattr(mcpmod.MCPManager, "configs", {"BloodHound": _Config()}, raising=False)
    monkeypatch.setattr(mcpmod.MCPManager, "get_connected_servers", lambda: ["BloodHound"])
    monkeypatch.setattr(mcpmod.MCPManager, "get_tools_by_server", lambda server: [_Tool()])
    monkeypatch.setattr(mcpmod.MCPManager, "is_bloodhound_server", lambda server: server == "BloodHound")

    chat = HeadlessSageChat()
    _run(handle_slash(
        chat,
        _slash_req("mcp", 'call BloodHound cypher_query {"query":"MATCH (n) RETURN n"}'),
        None,
        "slash:1",
    ))

    assert "excludes the canonical BloodHound server" in chat.emissions[-1]["content"]


def test_slash_mcp_call_denies_casefold_bloodhound_name_without_canonical_match(monkeypatch):
    from ai import mcp as mcpmod

    class _Config:
        extra_params = {"read_only_tools": ["read"]}

    monkeypatch.setattr(mcpmod.MCPManager, "configs", {"bLoOdHoUnD": _Config()}, raising=False)
    monkeypatch.setattr(mcpmod.MCPManager, "get_connected_servers", lambda: ["bLoOdHoUnD"])
    monkeypatch.setattr(mcpmod.MCPManager, "get_tools_by_server", lambda server: [])
    monkeypatch.setattr(mcpmod.MCPManager, "is_bloodhound_server", lambda server: False)

    chat = HeadlessSageChat()
    _run(handle_slash(
        chat,
        _slash_req("mcp", 'call bLoOdHoUnD read {"query":"x"}'),
        None,
        "slash:1",
    ))

    assert "excludes the canonical BloodHound server" in chat.emissions[-1]["content"]


@pytest.mark.parametrize(
    "tool_factory",
    [
        lambda: type(
            "_Tool",
            (),
            {
                "name": "search-files",
                "metadata": {"readOnlyHint": False},
                "ainvoke": lambda self, arguments: (_ for _ in ()).throw(AssertionError("must not invoke")),
            },
        )(),
        lambda: type(
            "_Tool",
            (),
            {
                "name": "search-files",
                "annotations": {"destructiveHint": True},
                "ainvoke": lambda self, arguments: (_ for _ in ()).throw(AssertionError("must not invoke")),
            },
        )(),
    ],
)
def test_slash_mcp_call_denies_explicit_non_read_only_annotations(monkeypatch, tool_factory):
    from ai import mcp as mcpmod

    class _Config:
        extra_params = {"read_only_tools": ["search-files"]}

    monkeypatch.setattr(mcpmod.MCPManager, "configs", {"Nemesis": _Config()}, raising=False)
    monkeypatch.setattr(mcpmod.MCPManager, "get_connected_servers", lambda: ["Nemesis"])
    monkeypatch.setattr(mcpmod.MCPManager, "get_tools_by_server", lambda server: [tool_factory()])
    monkeypatch.setattr(mcpmod.MCPManager, "is_bloodhound_server", lambda server: False)

    chat = HeadlessSageChat()
    _run(handle_slash(
        chat,
        _slash_req("mcp", 'call Nemesis search-files {"query":"hello"}'),
        None,
        "slash:1",
    ))

    assert "has an explicit non-read-only annotation" in chat.emissions[-1]["content"]


def test_slash_mcp_call_times_out_after_bounded_wait(monkeypatch):
    from ai import mcp as mcpmod
    import sage_chat.slash as slashmod

    class _Config:
        extra_params = {"read_only_tools": ["search-files"]}

    class _Tool:
        name = "search-files"

        async def ainvoke(self, arguments):
            await asyncio.sleep(0.02)
            return {"rows": []}

    monkeypatch.setattr(mcpmod.MCPManager, "configs", {"Nemesis": _Config()}, raising=False)
    monkeypatch.setattr(mcpmod.MCPManager, "get_connected_servers", lambda: ["Nemesis"])
    monkeypatch.setattr(mcpmod.MCPManager, "get_tools_by_server", lambda server: [_Tool()])
    monkeypatch.setattr(mcpmod.MCPManager, "is_bloodhound_server", lambda server: False)
    monkeypatch.setattr(slashmod, "_MCP_CALL_TIMEOUT_SECONDS", 0.001)

    chat = HeadlessSageChat()
    _run(handle_slash(
        chat,
        _slash_req("mcp", 'call Nemesis search-files {"query":"hello"}'),
        None,
        "slash:1",
    ))

    assert "timed out after 0.001 seconds" in chat.emissions[-1]["content"]


def test_slash_mcp_call_deadline_survives_cancellation_resistant_tool(monkeypatch):
    from ai import mcp as mcpmod
    import sage_chat.slash as slashmod

    invocations = 0

    class _Config:
        extra_params = {"read_only_tools": ["search-files"]}

    class _Tool:
        name = "search-files"

        async def ainvoke(self, arguments):
            nonlocal invocations
            invocations += 1
            try:
                await asyncio.sleep(1)
            except asyncio.CancelledError:
                await asyncio.sleep(0.05)
                return {"late": True}

    monkeypatch.setattr(mcpmod.MCPManager, "configs", {"Nemesis": _Config()}, raising=False)
    monkeypatch.setattr(mcpmod.MCPManager, "get_connected_servers", lambda: ["Nemesis"])
    monkeypatch.setattr(mcpmod.MCPManager, "get_tools_by_server", lambda server: [_Tool()])
    monkeypatch.setattr(mcpmod.MCPManager, "is_bloodhound_server", lambda server: False)
    monkeypatch.setattr(slashmod, "_MCP_CALL_TIMEOUT_SECONDS", 0.005)

    async def scenario():
        chat = HeadlessSageChat()
        started = asyncio.get_running_loop().time()
        await handle_slash(
            chat,
            _slash_req("mcp", 'call Nemesis search-files {"query":"hello"}'),
            None,
            "slash:1",
        )
        slash_elapsed = asyncio.get_running_loop().time() - started
        await asyncio.sleep(0.07)
        return chat, slash_elapsed

    chat, slash_elapsed = _run(scenario())

    assert slash_elapsed < 0.04
    assert invocations == 1
    assert "timed out after 0.005 seconds" in chat.emissions[-1]["content"]


def test_slash_bloodhound(monkeypatch):
    from ai import bloodhound_config as bh

    async def _ensure(directory=None, **_kwargs):
        return (True, "BloodHound MCP connected.")

    monkeypatch.setattr(bh, "ensure_bloodhound_connected", _ensure)
    chat = HeadlessSageChat()
    _run(handle_slash(chat, _slash_req("bloodhound"), None, "slash:1"))
    assert "BloodHound MCP connected" in chat.emissions[-1]["content"]


def test_slash_sandbox_executes_without_model_turn(monkeypatch):
    import sage_chat.slash as slashmod

    class _Tools:
        async def sandbox_exec(self, code_or_command, language="shell", timeout=None):
            assert code_or_command == "print(2 + 2)"
            assert language == "python"
            assert timeout is None
            return '{"exit_code": 0, "status": "ok", "stderr": "", "stdout": "4\\n", "timed_out": false, "truncated": false}'

    async def _tools_for_request(model, request):
        assert model is None
        return _Tools()

    monkeypatch.setattr(slashmod, "_sandbox_tools_for_request", _tools_for_request)
    chat = HeadlessSageChat()
    _run(handle_slash(chat, _slash_req("sandbox", "python print(2 + 2)"), None, "slash:1"))
    text = chat.emissions[-1]["content"]
    assert "**Sandbox result**" in text
    assert "| Language | `python` |" in text
    assert "```stdout\n4\n\n```" in text


def test_slash_sandbox_usage_for_missing_code():
    chat = HeadlessSageChat()
    _run(handle_slash(chat, _slash_req("sandbox"), None, "slash:1"))
    assert "Usage: `/sandbox [shell|python] <code>`" in chat.emissions[-1]["content"]


def test_slash_dispatched_via_chat_without_creating_model():
    class _NoModelChat(HeadlessSageChat):
        async def _get_or_create_model(self, request):  # must not be called for a handled slash
            raise AssertionError("slash command should not construct a Model")

    chat = _NoModelChat()
    _run(chat.chat(_slash_req("state", channel_id=9, request_id=3)))
    assert len(chat.terminal_emissions) == 1


@pytest.mark.parametrize(
    ("slash_name", "slash_arg", "channel_id"),
    (("mode", "supervised", 90515), ("help", "", 90518)),
)
def test_new_channel_slash_then_prompt_can_establish_scope(
    monkeypatch, slash_name, slash_arg, channel_id,
):
    import sage_chat.service as service
    from mythic_container.ChatBase import ChatMessageContext

    monkeypatch.setattr(service, "claim_channel_marker", chat_session.claim_channel_marker)
    model = _FakeModel()
    chat = _DriverChat(model)
    first = _slash_req(slash_name, slash_arg, channel_id=channel_id, request_id=90516)
    _run(chat.chat(first))
    assert model.invoked_with is None

    prompt = build_chat_request("inspect", channel_id=channel_id, request_id=90517)
    prompt.RequestMessageID = 70517
    prompt.Context = [ChatMessageContext(id=70516, author_type="operator", message=f"/{slash_name}")]
    _run(chat.chat(prompt))
    assert model.invoked_with == ("inspect", False)


def test_slash_sandbox_dispatched_via_chat_without_creating_model(monkeypatch):
    import sage_chat.slash as slashmod

    class _NoModelChat(HeadlessSageChat):
        async def _get_or_create_model(self, request):
            raise AssertionError("slash command should not construct a Model")

    class _Tools:
        async def sandbox_exec(self, code_or_command, language="shell", timeout=None):
            return '{"exit_code": 0, "status": "ok", "stderr": "", "stdout": "ok\\n", "timed_out": false, "truncated": false}'

    async def _tools_for_request(model, request):
        return _Tools()

    monkeypatch.setattr(slashmod, "_sandbox_tools_for_request", _tools_for_request)
    chat = _NoModelChat()
    _run(chat.chat(_slash_req("sandbox", "shell printf ok", channel_id=9, request_id=4)))
    assert len(chat.terminal_emissions) == 1
    assert "**Sandbox result**" in chat.emissions[-1]["content"]


# --------------------------------------------------------------------------------------
# MythicTools chat-token auth rewrite
# --------------------------------------------------------------------------------------

def test_build_model_kwargs_threads_channel_auth():
    req = build_chat_request("hi", channel_id=42, operation_id=7)
    req.APITokenID = 99
    kwargs = build_model_kwargs(req)
    assert kwargs["channel_id"] == 42
    assert kwargs["apitoken_id"] == 99
    assert kwargs["operation_id"] == 7


def test_login_chat_branch_degrades_when_mint_fails(monkeypatch):
    """channel_id set → chat branch; if the token mint fails (offline), client stays None (fail closed).

    Patches ``create`` on the real ``ChatAPITokenProvider`` class (not the module attribute) so the fake
    is used no matter how ``login()`` imports the symbol — otherwise the real RPC blocks on absent RabbitMQ.
    """
    from ai.langgraph import mythic_tools as mt
    from mythic_container.ChatBase import ChatAPITokenProvider

    async def _boom(cls, *a, **k):
        raise RuntimeError("no mythic reachable")

    monkeypatch.setattr(ChatAPITokenProvider, "create", classmethod(_boom))
    client = mt.MythicTools(channel_id=5, operation_id=1, apitoken_id=2)
    _run(client.login())
    assert client.client is None  # degraded, did not raise or hang


def test_login_chat_branch_mints_channel_token(monkeypatch):
    """Happy chat path: token minted via ChatAPITokenProvider(ChatChannelID) and passed to mythic.login."""
    from ai.langgraph import mythic_tools as mt
    from mythic_container.ChatBase import ChatAPITokenProvider

    class _Prov:
        async def get_token(self):
            return "chat-token"

    async def _create(cls, op, ch, tok):
        assert (op, ch, tok) == (1, 5, 2)
        return _Prov()

    seen = {}

    async def _fake_login(apitoken, server_ip, server_port, ssl):
        seen["apitoken"] = apitoken
        return "CLIENT"

    monkeypatch.setattr(ChatAPITokenProvider, "create", classmethod(_create))
    monkeypatch.setattr(mt.mythic, "login", _fake_login)
    client = mt.MythicTools(channel_id=5, operation_id=1, apitoken_id=2)
    _run(client.login())
    assert client.client == "CLIENT"
    assert seen["apitoken"] == "chat-token"


def test_login_task_branch_unchanged(monkeypatch):
    """No channel_id but agent_task_id set → legacy task path mints from AgentTaskID."""
    from ai.langgraph import mythic_tools as mt

    seen = {}

    class _Resp:
        Success = True
        APIToken = "task-token"

    async def _fake_rpc(msg):
        return _Resp()

    async def _fake_login(apitoken, server_ip, server_port, ssl):
        seen["apitoken"] = apitoken
        return "TASKCLIENT"

    monkeypatch.setattr(mt, "SendMythicRPCAPITokenCreate", _fake_rpc)
    monkeypatch.setattr(mt.mythic, "login", _fake_login)
    client = mt.MythicTools(agent_task_id="task-123")
    _run(client.login())
    assert client.client == "TASKCLIENT"
    assert seen["apitoken"] == "task-token"


# --------------------------------------------------------------------------------------
# Native-card HITL
# --------------------------------------------------------------------------------------

from sage_chat.hitl import (
    approved_action_ids_for_request,
    approval_action_digest,
    approval_action_fingerprint,
    approval_claim_actions,
    approval_proposal_digest,
    approval_selection_digest,
    approval_response_matches,
    build_approval_request,
    make_card_emitter,
    resolve_approval_decision,
    should_confirm,
)


def _decision_word(decision):
    """What a stub records: the shared decision's outcome ("approve"/"deny"), as the old string protocol did."""
    return "approve" if getattr(decision, "approved", False) else "deny"
from mythic_container.ChatBase import ChatInputResponse


class _HitlModel:
    """Stub Model that raises a card on the first turn and resumes on the next."""

    def __init__(self):
        self._response_emitter = None
        self._hitl_card_emitter = None
        self._hitl_card_pending = False
        self._thread_id_override = None
        self._pending = False
        self.resumed_with = None
        self.approval_claims = []
        self.approval_claim_clears = 0
        self.open_tool_close_statuses = []
        self.open_tool_ids = ("claimed-tool",)

    async def _hitl_interrupt_pending(self, thread_id):
        return self._pending

    def install_approval_claim(self, context):
        self.approval_claims.append(dict(context))

    def apply_guarded_decision(self, context, decision):
        approved_action_ids = tuple(decision.approved_action_ids) if decision.approved else ()
        rebound = dict(context)
        rebound["approved_action_ids"] = list(approved_action_ids)
        rebound["approved_actions"] = [
            action
            for action in context["actions"]
            if approval_action_fingerprint(action) in approved_action_ids
        ]
        rebound["selection_digest"] = (
            approval_selection_digest(
                rebound["request_contract_digest"],
                rebound["action_digest"],
                approved_action_ids,
            )
            if approved_action_ids
            else ""
        )
        return rebound

    def clear_approval_claim(self):
        self.approval_claim_clears += 1

    def _open_tool_lifecycle_ids(self):
        return self.open_tool_ids

    async def _close_open_tool_lifecycles(
        self,
        status="cancelled",
        *,
        event_ids=None,
    ):
        self.open_tool_close_statuses.append((status, tuple(event_ids or ())))

    async def invoke(self, prompt, is_interactive=False):
        # Simulate hitting a guarded tool: emit the card (which finishes request N) and pause.
        await self._hitl_card_emitter([{"name": "execute_capability", "args": {"target": "DC01"}}])
        self._hitl_card_pending = True
        self._pending = True

    async def handle_hitl_resume(
        self,
        decision,
        thread_id,
        operator_message="",
        expected_action_digest="",
        approved_action_ids=None,
        selection_mode="",
    ):
        del expected_action_digest, approved_action_ids, selection_mode, operator_message
        self.resumed_with = _decision_word(decision)
        self.steered_with = decision.guidance
        self._pending = False
        await self._response_emitter(f"🤖> resume:{self.resumed_with}")
        return ""

    def request_stop(self, reason: str = "operator"):
        pass


class _HitlDriverChat(HeadlessSageChat):
    def __init__(self, model):
        super().__init__()
        self._model = model

    async def _get_or_create_model(self, request):
        return self._model, self._model._pending  # preexisted-ish; routing uses interrupt_pending anyway


class _ControllerHitlModel(_HitlModel):
    """Stub controller-owned approval that is pending outside LangGraph checkpoint state."""

    def __init__(self):
        super().__init__()
        self._controller_hitl_pending = {"tool": "execute_capability", "args": {"target": "DC01"}}

    async def handle_controller_hitl_resume(self, decision):
        self.resumed_with = _decision_word(decision)
        self.resumed_operator_message = decision.guidance
        self._controller_hitl_pending = None
        await self._response_emitter(f"🤖> controller-resume:{self.resumed_with}")
        return ""


class _MultiHitlModel(_HitlModel):
    def __init__(self):
        super().__init__()
        self.selected_action_ids = None

    async def invoke(self, prompt, is_interactive=False):
        del prompt, is_interactive
        await self._hitl_card_emitter([
            {
                "name": "issue_task_and_waitfor_task_output",
                "args": {
                    "command": "whoami",
                    "parameters": "",
                    "callback_display_id": 7,
                },
            },
            {
                "name": "add_credential",
                "args": {"credential": "example", "account": "sam"},
            },
        ])
        self._hitl_card_pending = True
        self._pending = True

    async def handle_hitl_resume(
        self,
        decision,
        thread_id,
        operator_message="",
        expected_action_digest="",
        approved_action_ids=None,
        selection_mode="",
    ):
        del thread_id, operator_message, expected_action_digest, selection_mode, approved_action_ids
        self.resumed_with = _decision_word(decision)
        self.selected_action_ids = tuple(decision.approved_action_ids) if decision.approved else ()
        self._pending = False
        return ""


def _install_pending_approval_context(
    model,
    request,
    approval_id="approval-1",
    action_requests=None,
):
    from ai.langgraph.request_contract import build_request_contract

    thread_id = bind_channel_thread_id(request, model)
    action_requests = action_requests or [
        {"name": "execute_capability", "args": {"target": "DC01"}}
    ]
    contract = build_request_contract(
        request_id=f"chat:{request.ChannelID}:request:{request.RequestID}",
        channel_id=str(request.ChannelID),
        operation_id=str(request.OperationID),
        mode="supervised",
    )
    model._request_contract = contract
    action_digest = approval_action_digest(action_requests)
    context = {
        "approval_id": approval_id,
        "thread_id": thread_id,
        "turn_id": contract.request_id,
        "request_id": contract.request_id,
        "request_contract_digest": contract.digest,
        "tool_name": "execute_capability",
        "actions": approval_claim_actions(action_requests),
        "selection_mode": "single",
        "action_digest": action_digest,
        "proposal_digest": approval_proposal_digest(contract.digest, action_digest),
        "operation_id": str(request.OperationID),
        "apitoken_id": str(request.APITokenID),
    }
    model._pending_approval_context = context
    return context


def _input_response_for_context(action, context, choice=None, response=""):
    card = build_approval_request(context["actions"])
    input_type = (
        "single_choice"
        if context.get("selection_mode") == "exact_one"
        else "approval"
    )
    canonical_choices = card.get("choices", [])
    selected_choice = choice or {}
    if (
        action == "select"
        and isinstance(choice, dict)
        and set(choice) == {"id"}
    ):
        selected_choice = next(
            (
                dict(candidate)
                for candidate in canonical_choices
                if candidate["id"] == choice["id"]
            ),
            dict(choice),
        )
    input_request_message_id = 71
    resolved_by_operator_id = 19
    resolved_by = "operator"
    resolved_at = "2026-07-24T00:00:00Z"
    response_payload = {
        "action": action,
        "input_request_message_id": input_request_message_id,
        "resolved_by_operator_id": resolved_by_operator_id,
        "resolved_by": resolved_by,
        "resolved_at": resolved_at,
    }
    if action == "select":
        response_payload["choice"] = selected_choice
    if response:
        response_payload["response"] = response
    input_request = {
        "status": {
            "accept": "accepted",
            "reject": "rejected",
            "respond": "responded",
            "select": "selected",
        }[action],
        "input_type": input_type,
        "title": card["title"],
        "prompt": card["prompt"],
        "description": card["description"],
        # Mythic persists this field for all input-request types, including
        # an empty catalog for a one-action approval card.
        "choices": canonical_choices,
        "data": {
            **card["data"],
            "sage_approval_context": dict(context),
        },
        "response": response_payload,
        "resolved_by_operator_id": resolved_by_operator_id,
        "resolved_by": resolved_by,
        "resolved_at": resolved_at,
    }
    return ChatInputResponse(
        action=action,
        response=response,
        choice=selected_choice,
        input_request_message_id=input_request_message_id,
        input_request=input_request,
        resolved_by_operator_id=resolved_by_operator_id,
        resolved_by=resolved_by,
        resolved_at=resolved_at,
    )


def test_should_confirm_policy():
    assert should_confirm("execute_capability") is True
    assert should_confirm("list_callbacks") is False          # not guarded
    assert should_confirm("execute_capability", "auto") is False  # auto never arms


def test_approval_request_shape():
    req = build_approval_request([{"name": "create_payload", "args": {"os": "windows"}}])
    assert set(req) == {"title", "prompt", "description", "data"}
    assert "create_payload" in req["title"]
    assert req["data"]["tool_name"] == "create_payload"
    assert req["data"]["display_name"] == "create_payload"
    assert req["data"]["arguments"] == {"os": "windows"}
    assert req["data"]["guarded_action_count"] == 1


def test_approval_request_prompt_teaches_all_three_operator_affordances():
    """Reject closes the card with no reply; Respond is the deny-with-guidance path.

    Mythic's Reject button never collects text, so the card must not present a
    two-affordance story: an operator who wants to deny with guidance must know
    that Respond is the path that carries their text to Sage.
    """
    req = build_approval_request([{"name": "create_payload", "args": {"os": "windows"}}])
    assert "Reject denies without any reply" in req["prompt"]
    assert "Respond denies the action and sends your typed text to Sage as steering guidance" in req["prompt"]


def test_approval_request_uses_capability_display_name_without_changing_guarded_tool():
    req = build_approval_request([{
        "name": "execute_capability",
        "args": {"action": {"name": "forge-golden-ticket"}, "inputs": {"callback_id": "3"}},
    }])
    assert req["title"] == "Approve: forge-golden-ticket"
    assert "forge-golden-ticket" in req["prompt"]
    assert req["data"]["tool_name"] == "execute_capability"
    assert req["data"]["display_name"] == "forge-golden-ticket"


def test_approval_request_discloses_every_guarded_action_and_exact_arguments():
    req = build_approval_request([
        {"name": "create_payload", "args": {"os": "windows", "arch": "x64"}},
        {"name": "execute_capability", "args": {"action": {"name": "dcsync-krbtgt"}}},
    ])

    assert req["title"] == "Approve 2 guarded actions"
    assert "proposed 2 guarded actions" in req["prompt"]
    assert "Action 1: create_payload" in req["description"]
    assert "os: windows" in req["description"]
    assert "Action 2: dcsync-krbtgt" in req["description"]
    assert req["data"]["guarded_action_count"] == 2
    assert [action["tool_name"] for action in req["data"]["actions"]] == [
        "create_payload",
        "execute_capability",
    ]
    assert len(req["choices"]) == 2
    assert len({choice["id"] for choice in req["choices"]}) == 2


def test_approval_request_rejects_duplicate_action_identities():
    action = {
        "name": "execute_capability",
        "args": {"action": {"name": "example"}, "inputs": {"callback_id": "7"}},
    }
    with pytest.raises(ValueError, match="duplicate guarded action identities"):
        build_approval_request([action, dict(action)])


def test_failed_approval_card_send_never_installs_resumable_context():
    class _BrokenChat:
        async def send_approval_request(self, *_args, **_kwargs):
            raise RuntimeError("transport down")

    request = build_chat_request("x", channel_id=6, request_id=1)
    stored = []
    emitter = make_card_emitter(
        _BrokenChat(),
        request,
        approval_context_store=stored.append,
    )

    with pytest.raises(RuntimeError, match="transport down"):
        _run(emitter([{"name": "execute_capability", "args": {"target": "DC01"}}]))
    assert stored == []


def test_approval_cards_use_unique_keys_and_optional_delegation_tags():
    chat = HeadlessSageChat()
    req = build_chat_request("x", channel_id=5, request_id=9)
    emitter = make_card_emitter(chat, req)

    _run(emitter([{"name": "execute_capability", "args": {"callback": 2}}]))
    _run(emitter([{"name": "execute_capability", "args": {"callback": 2}}]))

    input_reqs = [
        emitted
        for emitted in chat.emissions
        if emitted["kind"] == "complete"
        and emitted.get("metadata", {}).get("special_type") == "input_requested"
    ]
    assert len(input_reqs) == 2
    assert input_reqs[0]["response_key"] != input_reqs[1]["response_key"]   # each approval is a fresh card
    assert all(
        emitted["response_key"].startswith("input_requested:")             # SDK's unique input_requested:{uuid}
        for emitted in input_reqs
    )
    assert all(emitted["complete_request"] is False for emitted in input_reqs)

    tagged_chat = HeadlessSageChat()
    tagged_emitter = make_card_emitter(
        tagged_chat,
        req,
        delegation_lookup=lambda: ("mythic_operator:1", "Mythic_Operator"),
    )
    _run(tagged_emitter([{"name": "execute_capability", "args": {"callback": 2}}]))
    tagged = tagged_chat.emissions[0]
    assert tagged["metadata"]["delegation_id"] == "mythic_operator:1"
    assert tagged["metadata"]["delegation_name"] == "Mythic_Operator"


def test_hitl_confirm_flow_input_request_then_resume():
    model = _HitlModel()
    chat = _HitlDriverChat(model)

    # Request N: guarded tool → approval request. This posts an `input_requested` block with
    # complete_request=False (the channel-release), NOT a terminal. Handler returns None.
    _run(chat.chat(build_chat_request("do risky thing", channel_id=5, request_id=1)))
    assert chat.terminal_emissions == []  # released by input_requested, not a complete-terminal
    input_reqs = [e for e in chat.emissions if e.get("metadata", {}).get("special_type") == "input_requested"]
    assert len(input_reqs) == 1
    assert model._pending is True
    paused_contract = model._request_contract

    # Request N+1: operator ACCEPTS → InputResponse(action="accept") → resume APPROVE, one terminal.
    chat.emissions.clear()
    reqN1 = build_chat_request("", channel_id=5, request_id=2)
    reqN1.InputResponse = _input_response_for_context("accept", model._pending_approval_context)
    _run(chat.chat(reqN1))
    assert model._request_contract is paused_contract
    assert model.resumed_with == "approve"
    assert model._pending is False
    assert len(model.approval_claims) == 1
    assert model.approval_claims[0]["request_contract_digest"] == paused_contract.digest
    assert model.approval_claim_clears == 1
    assert model.open_tool_close_statuses == [
        ("cancelled", ("claimed-tool",)),
    ]
    assert len(chat.terminal_emissions) == 1


def test_hitl_reject_resumes_deny():
    """Operator REJECT → InputResponse(action='reject') → resume deny (server now sends a real response)."""
    model = _HitlModel()
    model._pending = True  # an interrupt is already pending on this channel
    chat = _HitlDriverChat(model)
    reqR = build_chat_request("", channel_id=5, request_id=2)
    context = _install_pending_approval_context(model, reqR)
    reqR.InputResponse = _input_response_for_context("reject", context)
    _run(chat.chat(reqR))
    assert model.resumed_with == "deny"
    assert model.approval_claims == []
    assert model.open_tool_close_statuses == [
        ("cancelled", ("claimed-tool",)),
    ]
    assert len(chat.terminal_emissions) == 1


class _ResumeFinalReportModel(_HitlModel):
    """Request shape from supervised channel 5, requests 2/4/8/10.

    Before the card, the worker opens a tool card. After the operator accepts (the same Mythic request
    resumes), the worker streams its final report, and the resume cleanup then terminalizes the
    pre-card tool card in place.
    """

    async def invoke(self, prompt, is_interactive=False):
        await self._response_emitter.emit_tool_use(
            event_id="tool:pre-card", tool_call_id="c1", tool_name="issue_task_and_waitfor_task_output",
            tool_source="mythic", status="started", content="", complete=False,
        )
        await super().invoke(prompt, is_interactive)

    async def handle_hitl_resume(self, decision, thread_id, **kwargs):
        self.resumed_with = _decision_word(decision)
        self._pending = False
        await self._response_emitter("📊 **Final Report**\nCollection verified.")
        await self._response_emitter.emit_tool_use(
            event_id="tool:pre-card", tool_call_id="c1", tool_name="issue_task_and_waitfor_task_output",
            tool_source="mythic", status="cancelled", content="", complete=True,
        )
        return ""


def _accepted_resume_of_same_request(model, request_id):
    chat = _HitlDriverChat(model)
    _run(chat.chat(build_chat_request("collect", channel_id=5, request_id=request_id)))
    assert chat.terminal_emissions == []
    resume = build_chat_request("", channel_id=5, request_id=request_id)
    resume.InputResponse = _input_response_for_context("accept", model._pending_approval_context)
    _run(chat.chat(resume))
    return chat


def test_resumed_request_finalizes_its_final_report_once_after_closing_a_pre_card_tool():
    chat = _accepted_resume_of_same_request(_ResumeFinalReportModel(), request_id=8)
    assert len(chat.terminal_emissions) == 1
    terminal = chat.terminal_emissions[0]
    # The final report block is finalized in place; no second copy is created under the turn key.
    assert terminal["response_key"] == "assistant:8:1"
    assert terminal["content"].startswith("📊 **Final Report**")
    assert not [e for e in chat.emissions if e["response_key"] == "assistant:8:turn"]


def test_resumed_request_still_puts_the_terminal_after_a_row_created_after_the_final_block():
    class _NewCardAfterFinal(_ResumeFinalReportModel):
        async def handle_hitl_resume(self, decision, thread_id, **kwargs):
            await super().handle_hitl_resume(decision, thread_id, **kwargs)
            await self._response_emitter.emit_tool_use(
                event_id="tool:post-final", tool_call_id="c2", tool_name="list_callbacks",
                tool_source="mythic", status="finished", content="done", complete=True,
            )
            return ""

    chat = _accepted_resume_of_same_request(_NewCardAfterFinal(), request_id=8)
    assert chat.terminal_emissions[-1]["response_key"] == "assistant:8:turn"


def test_stream_emitter_continues_row_order_only_for_the_same_request():
    async def run(previous_request_id):
        previous = ChatStreamEmitter(HeadlessSageChat(), build_chat_request("x", channel_id=5, request_id=previous_request_id))
        await previous.emit_tool_use(event_id="tool:pre-card", tool_call_id="c1", tool_name="t",
                                     tool_source="mythic", status="started", content="", complete=False)
        await previous("before the card")
        emitter = ChatStreamEmitter(HeadlessSageChat(), build_chat_request("", channel_id=5, request_id=8),
                                    continues=previous)
        await emitter("final report")
        await emitter.emit_tool_use(event_id="tool:pre-card", tool_call_id="c1", tool_name="t",
                                    tool_source="mythic", status="cancelled", content="", complete=True)
        return emitter.reusable_terminal_key()

    # Same request: the pre-card card is an existing row, and block numbering continues.
    assert asyncio.run(run(8)) == "assistant:8:2"
    # A different request shares nothing with the previous emitter.
    assert asyncio.run(run(7)) == ""


def test_multi_action_native_card_uses_batch_approval():
    """Multi-action HITL cards use send_approval_request (batch Accept/Reject), not single_choice."""
    model = _MultiHitlModel()
    chat = _HitlDriverChat(model)
    _run(chat.chat(build_chat_request(
        "Run one approved action.",
        channel_id=105,
        request_id=1,
    )))
    card = next(
        item for item in chat.emissions
        if item.get("metadata", {}).get("special_type") == "input_requested"
    )
    input_request = card["metadata"]["input_requested"]
    assert input_request["input_type"] == "approval"
    context = dict(model._pending_approval_context)
    assert context["selection_mode"] == "single"

    response = build_chat_request("", channel_id=105, request_id=2)
    response.InputResponse = _input_response_for_context("accept", context)
    _run(chat.chat(response))
    assert model.resumed_with == "approve"

    # Batch accept approves all actions in the batch.
    model = _MultiHitlModel()
    chat = _HitlDriverChat(model)
    _run(chat.chat(build_chat_request(
        "Run one approved action.",
        channel_id=107,
        request_id=1,
    )))
    context = dict(model._pending_approval_context)
    response = build_chat_request("", channel_id=107, request_id=2)
    response.InputResponse = _input_response_for_context("accept", context)
    _run(chat.chat(response))
    assert model.resumed_with == "approve"


def test_replayed_approval_response_resumes_checkpoint_only_once():
    class _SlowResumeModel(_HitlModel):
        def __init__(self):
            super().__init__()
            self.resume_calls = 0

        async def handle_hitl_resume(
            self,
            decision,
            thread_id,
            operator_message="",
            expected_action_digest="",
            approved_action_ids=None,
            selection_mode="",
        ):
            del expected_action_digest, approved_action_ids, selection_mode
            self.resume_calls += 1
            await asyncio.sleep(0.02)
            self.resumed_with = _decision_word(decision)
            self._pending = False
            return ""

    async def scenario():
        model = _SlowResumeModel()
        model._pending = True
        chat = _HitlDriverChat(model)
        first = build_chat_request("", channel_id=106, request_id=1)
        context = _install_pending_approval_context(model, first)
        first.InputResponse = _input_response_for_context("accept", context)
        second = build_chat_request("", channel_id=106, request_id=2)
        second.InputResponse = _input_response_for_context("accept", context)
        await asyncio.gather(chat.chat(first), chat.chat(second))
        return model, chat

    model, chat = _run(scenario())
    assert model.resume_calls == 1
    assert any("no longer active" in str(item.get("content", "")) for item in chat.emissions)


def test_controller_hitl_card_response_resumes_controller_pending_move():
    model = _ControllerHitlModel()
    chat = _HitlDriverChat(model)
    req = build_chat_request("", channel_id=5, request_id=3)
    context = _install_pending_approval_context(model, req)
    req.InputResponse = _input_response_for_context("accept", context)
    _run(chat.chat(req))
    assert model.resumed_with == "approve"
    assert model._controller_hitl_pending is None
    assert len(chat.terminal_emissions) == 1


def test_controller_hitl_respond_denies_pending_action_and_carries_steering():
    model = _ControllerHitlModel()
    chat = _HitlDriverChat(model)
    request = build_chat_request("", channel_id=5, request_id=4)
    context = _install_pending_approval_context(model, request)
    request.InputResponse = _input_response_for_context(
        "respond", context, response="Use the other callback for the next proposal",
    )

    _run(chat.chat(request))

    assert model.resumed_with == "deny"
    assert model.resumed_operator_message == "Use the other callback for the next proposal"
    assert len(chat.terminal_emissions) == 1


def test_delayed_approval_for_old_generation_cannot_approve_new_pending_action():
    old_model = _HitlModel()
    old_chat = _HitlDriverChat(old_model)
    _run(old_chat.chat(build_chat_request("old guarded action", channel_id=51, request_id=1)))
    old_context = dict(old_model._pending_approval_context)

    # _HitlDriverChat stands in for _get_or_create_model, which saves each new generation's channel
    # record; without that step the replacement's card write meets the old generation's record and
    # fails closed by design. Clear it here as the production rotation would replace it.
    import sqlite3
    with sqlite3.connect(chat_session.channel_session_db_path()) as db:
        db.execute("DELETE FROM sage_chat_channel_sessions WHERE channel_id=51")

    new_model = _HitlModel()
    new_chat = _HitlDriverChat(new_model)
    _run(new_chat.chat(build_chat_request("new guarded action", channel_id=51, request_id=2)))
    assert new_model._pending is True
    assert new_model._pending_approval_context != old_context

    stale = build_chat_request("", channel_id=51, request_id=3)
    stale.InputResponse = _input_response_for_context("accept", old_context)
    new_chat.emissions.clear()
    _run(new_chat.chat(stale))

    assert new_model.resumed_with is None
    assert new_model._pending is True
    assert new_model._pending_approval_context != old_context
    assert new_model.open_tool_close_statuses == []
    assert any("no longer active" in str(item.get("content", "")) for item in new_chat.emissions)


def test_fresh_prompt_replaces_pending_hitl_session_instead_of_resuming_it():
    old_model = _HitlModel()
    old_model._pending = True
    replacement = _FakeModel(stream=("fresh answer",))

    class _RotatingChat(HeadlessSageChat):
        def __init__(self):
            super().__init__()
            self.calls = 0

        async def _get_or_create_model(self, request):
            self.calls += 1
            return (old_model, True) if self.calls == 1 else (replacement, False)

    chat = _RotatingChat()
    _run(chat.chat(build_chat_request("What callbacks do we have?", channel_id=52, request_id=1)))

    assert chat.calls == 2
    assert old_model.resumed_with is None
    assert replacement.invoked_with == ("What callbacks do we have?", False)


def test_fresh_prompt_rotates_session_when_hitl_probe_fails():
    class _ProbeFailureModel(_HitlModel):
        async def _hitl_interrupt_pending(self, thread_id):
            raise RuntimeError("checkpoint unavailable")

    old_model = _ProbeFailureModel()
    replacement = _FakeModel(stream=("fresh answer",))

    class _RotatingChat(HeadlessSageChat):
        def __init__(self):
            super().__init__()
            self.calls = 0

        async def _get_or_create_model(self, request):
            self.calls += 1
            return (old_model, True) if self.calls == 1 else (replacement, False)

    chat = _RotatingChat()
    _run(chat.chat(build_chat_request("What callbacks do we have?", channel_id=54, request_id=1)))

    assert chat.calls == 2
    assert replacement.invoked_with == ("What callbacks do we have?", False)


def test_approval_response_correlation_fails_closed_without_echoed_context():
    model = _HitlModel()
    request = build_chat_request("", channel_id=53, request_id=1)
    expected = _install_pending_approval_context(model, request)
    request.InputResponse = ChatInputResponse(action="accept")

    assert approval_response_matches(request, expected) is False


@pytest.mark.parametrize(
    "field",
    (
        "approval_id",
        "thread_id",
        "turn_id",
        "request_id",
        "request_contract_digest",
        "tool_name",
        "selection_mode",
        "actions",
        "action_digest",
        "proposal_digest",
        "operation_id",
        "apitoken_id",
    ),
)
def test_approval_response_rejects_every_mismatched_binding_field(field):
    model = _HitlModel()
    request = build_chat_request("", channel_id=153, request_id=8)
    expected = _install_pending_approval_context(model, request)
    actual = dict(expected)
    actual[field] = f"{actual[field]}-stale"
    if field == "actions":
        request.InputResponse = _input_response_for_context("accept", expected)
        request.InputResponse.InputRequest["data"]["sage_approval_context"] = actual
    else:
        request.InputResponse = _input_response_for_context("accept", actual)

    assert approval_response_matches(request, expected) is False


def test_approval_response_rejects_action_mutation_even_when_outer_ids_match():
    model = _HitlModel()
    request = build_chat_request("", channel_id=154, request_id=9)
    expected = _install_pending_approval_context(model, request)
    actual = {
        **expected,
        "actions": [
            {
                "name": "execute_capability",
                "args": {"target": "DC02"},
            }
        ],
    }
    request.InputResponse = _input_response_for_context("accept", actual)

    assert approval_response_matches(request, expected) is False


def test_single_action_approval_requires_exact_mythic_empty_choice_catalog():
    model = _HitlModel()
    request = build_chat_request("", channel_id=154, request_id=10)
    expected = _install_pending_approval_context(model, request)
    valid = _input_response_for_context("accept", expected)

    assert valid.InputRequest["choices"] == []
    request.InputResponse = valid
    assert approval_response_matches(request, expected) is True
    assert approved_action_ids_for_request(request, expected)

    malformed = []
    missing = copy.deepcopy(valid)
    del missing.InputRequest["choices"]
    malformed.append(missing)
    nonempty = copy.deepcopy(valid)
    nonempty.InputRequest["choices"] = [{
        "id": "f" * 64,
        "label": "not canonical",
        "description": "",
        "data": {},
    }]
    malformed.append(nonempty)
    unknown_key = copy.deepcopy(valid)
    unknown_key.InputRequest["unexpected"] = True
    malformed.append(unknown_key)

    for response in malformed:
        request.InputResponse = response
        assert approval_response_matches(request, expected) is False
        assert approved_action_ids_for_request(request, expected) == ()


def test_json_number_normalized_echo_matches_and_installs_one_exact_claim():
    model = _HitlModel()
    model._pending = True
    request = build_chat_request("", channel_id=157, request_id=11)
    raw_actions = [{
        "name": "execute_capability",
        "args": {
            "callback_id": "1",
            "identity": "samwell.tarly",
            "policy_decision": {
                "model_branch_coverage": 1.0,
                "nested": [{"count": 2.0}, -0.0],
            },
        },
    }]
    expected = _install_pending_approval_context(
        model,
        request,
        action_requests=raw_actions,
    )
    response = _input_response_for_context("accept", expected)
    encoded_card = json.dumps(
        response.InputRequest,
        sort_keys=True,
        separators=(",", ":"),
    )
    response.InputRequest = json.loads(encoded_card)
    request.InputResponse = response

    normalized_args = expected["actions"][0]["args"]
    assert normalized_args["callback_id"] == "1"
    assert normalized_args["identity"] == "samwell.tarly"
    assert normalized_args["policy_decision"] == {
        "model_branch_coverage": 1,
        "nested": [{"count": 2}, 0],
    }
    assert '"model_branch_coverage":1' in encoded_card
    assert approval_response_matches(request, expected) is True
    approved_ids = approved_action_ids_for_request(request, expected)
    assert approved_ids == (
        approval_action_fingerprint(expected["actions"][0]),
    )

    chat = _HitlDriverChat(model)
    _run(chat.chat(request))
    assert model.resumed_with == "approve"
    assert len(model.approval_claims) == 1
    assert model.approval_claims[0]["approved_action_ids"] == list(approved_ids)
    assert model.approval_claims[0]["approved_actions"] == expected["actions"]

    replay = build_chat_request("", channel_id=157, request_id=12)
    replay.InputResponse = _input_response_for_context("accept", expected)
    _run(chat.chat(replay))
    assert len(model.approval_claims) == 1


def test_json_number_normalized_echo_still_denies_authority_mutations():
    model = _HitlModel()
    request = build_chat_request("", channel_id=158, request_id=13)
    expected = _install_pending_approval_context(
        model,
        request,
        action_requests=[{
            "name": "execute_capability",
            "args": {
                "callback_id": "1",
                "identity": "samwell.tarly",
                "policy_decision": {"model_branch_coverage": 1.0},
            },
        }],
    )
    valid = _input_response_for_context("accept", expected)
    mutations = []
    for field, value in (
        ("callback_id", "2"),
        ("identity", "other.user"),
    ):
        mutated = copy.deepcopy(valid)
        mutated.InputRequest["data"]["sage_approval_context"]["actions"][0][
            "args"
        ][field] = value
        mutations.append(mutated)
    for field, value in (
        ("action_digest", "0" * 64),
        ("request_id", f"{expected['request_id']}-stale"),
    ):
        mutated = copy.deepcopy(valid)
        mutated.InputRequest["data"]["sage_approval_context"][field] = value
        mutations.append(mutated)
    changed_card = copy.deepcopy(valid)
    changed_card.InputRequest["description"] += " changed"
    mutations.append(changed_card)
    changed_choice = copy.deepcopy(valid)
    changed_choice.Choice = {"id": "f" * 64}
    mutations.append(changed_choice)

    for mutated in mutations:
        request.InputResponse = mutated
        assert approval_response_matches(request, expected) is False
        assert approved_action_ids_for_request(request, expected) == ()


def test_multi_action_approval_requires_one_exact_typed_choice():
    request = build_chat_request("", channel_id=155, request_id=10)
    model = _HitlModel()
    single = _install_pending_approval_context(model, request)
    actions = [
        {"name": "execute_capability", "args": {"target": "DC01"}},
        {"name": "add_credential", "args": {"credential": "example"}},
    ]
    action_digest = approval_action_digest(actions)
    expected = {
        **single,
        "actions": actions,
        "selection_mode": "exact_one",
        "action_digest": action_digest,
        "proposal_digest": approval_proposal_digest(
            single["request_contract_digest"],
            action_digest,
        ),
    }
    selected_id = approval_action_fingerprint(actions[1])

    request.InputResponse = _input_response_for_context(
        "select",
        expected,
        choice={"id": selected_id},
    )
    assert approved_action_ids_for_request(request, expected) == (selected_id,)

    for action, choice in (
        ("accept", None),
        ("reject", None),
        ("select", {"id": "0" * 64}),
        ("select", {"id": selected_id + "-stale"}),
    ):
        request.InputResponse = _input_response_for_context(
            action,
            expected,
            choice=choice,
        )
        assert approved_action_ids_for_request(request, expected) == ()


def test_multi_action_selection_rejects_every_malformed_typed_envelope():
    request = build_chat_request("", channel_id=156, request_id=10)
    model = _HitlModel()
    single = _install_pending_approval_context(model, request)
    actions = [
        {"name": "execute_capability", "args": {"target": "DC01"}},
        {"name": "add_credential", "args": {"credential": "example"}},
    ]
    action_digest = approval_action_digest(actions)
    expected = {
        **single,
        "actions": actions,
        "selection_mode": "exact_one",
        "action_digest": action_digest,
        "proposal_digest": approval_proposal_digest(
            single["request_contract_digest"],
            action_digest,
        ),
    }
    selected_id = approval_action_fingerprint(actions[0])
    valid = _input_response_for_context(
        "select",
        expected,
        choice={"id": selected_id},
    )
    request.InputResponse = valid
    assert approval_response_matches(request, expected) is True
    assert approved_action_ids_for_request(request, expected) == (selected_id,)

    malformed = []

    whitespace_id = copy.deepcopy(valid)
    whitespace_choice = dict(whitespace_id.Choice)
    whitespace_choice["id"] = f" {selected_id} "
    whitespace_id.Choice = whitespace_choice
    whitespace_id.InputRequest["response"]["choice"] = whitespace_choice
    malformed.append(whitespace_id)

    wrong_type = copy.deepcopy(valid)
    wrong_type.InputRequest["input_type"] = "approval"
    malformed.append(wrong_type)

    missing_catalog = copy.deepcopy(valid)
    del missing_catalog.InputRequest["choices"]
    malformed.append(missing_catalog)

    duplicate_catalog = copy.deepcopy(valid)
    duplicate_catalog.InputRequest["choices"] = [
        valid.InputRequest["choices"][0],
        valid.InputRequest["choices"][0],
    ]
    malformed.append(duplicate_catalog)

    reversed_catalog = copy.deepcopy(valid)
    reversed_catalog.InputRequest["choices"] = list(
        reversed(reversed_catalog.InputRequest["choices"])
    )
    malformed.append(reversed_catalog)

    conflicting_alias = copy.deepcopy(valid)
    conflicting_alias.Choice["ID"] = "0" * 64
    conflicting_alias.InputRequest["response"]["choice"] = conflicting_alias.Choice
    malformed.append(conflicting_alias)

    conflicting_data = copy.deepcopy(valid)
    conflicting_data.Choice["data"] = {
        "action_id": approval_action_fingerprint(actions[1]),
    }
    conflicting_data.InputRequest["response"]["choice"] = conflicting_data.Choice
    malformed.append(conflicting_data)

    extra_catalog_item = copy.deepcopy(valid)
    extra_catalog_item.InputRequest["choices"].append({
        "id": "f" * 64,
        "label": "extra",
        "description": "extra",
        "data": {"action_id": "f" * 64},
    })
    malformed.append(extra_catalog_item)

    for response in malformed:
        request.InputResponse = response
        assert approval_response_matches(request, expected) is False
        assert approved_action_ids_for_request(request, expected) == ()


# --------------------------------------------------------------------------------------
# Scope preflight gating
# --------------------------------------------------------------------------------------

def test_tools_missing_scope_unknown_gates_nothing():
    from ai.langgraph.mythic_tools import tools_missing_scope
    assert tools_missing_scope(None) == set()  # unknown scopes → don't gate (login fail-closed covers it)


def test_tools_missing_scope_partial_grant():
    from ai.langgraph.mythic_tools import tools_missing_scope
    disabled = tools_missing_scope({"task.write"})
    assert "execute_capability" not in disabled       # task.write granted → kept
    assert "create_payload" in disabled                # payload.write not granted → gated
    assert "add_credential" in disabled                # credential.write not granted → gated


def test_tools_missing_scope_full_grant_gates_nothing():
    from ai.langgraph.mythic_tools import tools_missing_scope, SCOPE_REQUIREMENTS
    assert tools_missing_scope(set(SCOPE_REQUIREMENTS.values())) == set()


def test_get_tools_skips_scope_gated():
    from ai.langgraph.mythic_tools import MythicTools
    mt = MythicTools(channel_id=5)
    mt.apply_scope_gating({"task.write"})
    names = {t.name for t in mt.get_tools(["execute_capability", "create_payload", "list_callbacks"])}
    assert "create_payload" not in names               # gated (no payload.write)
    assert {"execute_capability", "list_callbacks"} <= names


def test_tools_missing_scope_star_gates_nothing():
    from ai.langgraph.mythic_tools import tools_missing_scope
    assert tools_missing_scope({"*"}) == set()  # SCOPE_ALL grants everything


def test_tools_missing_scope_resource_wildcard():
    from ai.langgraph.mythic_tools import tools_missing_scope
    disabled = tools_missing_scope({"task.*"})       # wildcard grants all task.* tools
    assert "execute_capability" not in disabled       # task.write covered by task.*
    assert "create_payload" in disabled                # payload.write not covered


TASKING_TOOLS = (
    "issue_task_and_waitfor_task_output",
    "upload_file_by_file_uuid",
    "materialize_capability_inputs",
    "execute_capability",
    "collect_graph",
)


def test_tasking_tools_need_task_write_not_callback_write():
    """Mythic authorizes task creation (`create_task_webhook`) on task.write; callback.write covers callback routes."""
    from ai.langgraph.mythic_tools import tools_missing_scope
    assert set(TASKING_TOOLS).isdisjoint(tools_missing_scope({"task.write"}))
    assert set(TASKING_TOOLS) <= tools_missing_scope({"callback.write"})
    assert set(TASKING_TOOLS) <= tools_missing_scope({"task.read"})


@pytest.mark.parametrize(
    ("granted", "enabled"),
    (
        ({"file.read"}, True),
        ({"file.write"}, True),     # write includes read, as in Mythic's scope definitions
        ({"file.*"}, True),
        ({"callback.write"}, False),
        ({"task.write"}, False),
        ({"filebrowser.write"}, False),  # near-match resource must not count
    ),
)
def test_ingest_collection_needs_only_file_read(granted, enabled):
    from ai.langgraph.mythic_tools import tools_missing_scope
    assert ("ingest_collection" not in tools_missing_scope(granted)) is enabled


def test_write_never_satisfied_by_read():
    from ai.langgraph.mythic_tools import tools_missing_scope
    assert "create_payload" in tools_missing_scope({"payload.read"})
    assert "execute_capability" in tools_missing_scope({"task.read"})


@pytest.mark.parametrize("tool", ("sandbox_exec", "download_tool"))
def test_local_only_tools_are_not_scope_gated_but_stay_guarded(tool):
    """Neither tool calls Mythic, so no Mythic scope gates it; approval and turn authority still apply."""
    from ai.langgraph.mythic_tools import GUARDED_TOOLS, tools_missing_scope
    assert tool not in tools_missing_scope({"chat-ai.write", "apitoken.write"})
    assert tool in GUARDED_TOOLS
    assert "ensure_tool_uploaded" in tools_missing_scope({"chat-ai.write", "apitoken.write"})


def test_slash_sandbox_runs_without_a_scope_preflight(monkeypatch):
    import ai.langgraph.mythic_tools as mythic_tools
    from sage_chat import slash

    scope_lookups = []

    class _Tools:
        disabled_tools = {"sandbox_exec"}  # what an old scope preflight would have produced

        def __init__(self, **_kwargs):
            pass

        async def login(self):
            return None

        async def whoami_scopes(self):
            scope_lookups.append(True)
            return {"chat-ai.write", "apitoken.write"}

        def apply_scope_gating(self, _scopes):
            return None

        async def sandbox_exec(self, *, code_or_command, language):
            return json.dumps({"status": "ok", "exit_code": 0, "stdout": code_or_command, "stderr": ""})

    monkeypatch.setattr(mythic_tools, "MythicTools", _Tools)
    request = build_chat_request("/sandbox shell echo hi", channel_id=9, request_id=1)
    text = _run(slash._handle_sandbox(None, request, "shell echo hi"))
    assert "| Status | `ok` |" in text
    assert "echo hi" in text
    assert scope_lookups == []


def _declared_sage_scopes():
    sage = next(m for m in SAGE_MODELS if m.Name == "Sage")
    return set(sage.Metadata.RequiredChannelAPITokenScopes)


def test_declared_channel_scopes_enable_every_guarded_tool():
    from ai.langgraph.mythic_tools import tools_missing_scope
    assert tools_missing_scope(_declared_sage_scopes()) == set()


@pytest.mark.parametrize(
    "required",
    (
        # Mythic rejects any AI channel token without these two.
        "apitoken.write",
        "chat-ai.write",
        # Mythic 4.0.8 read scopes for the tables Sage's runtime queries (callback, response,
        # operation, operator, task, filemeta, payload, credential, operationeventlog).
        "callback.read",
        "response.read",
        "operation.read",
        "operator.read",
        "task.read",
        "file.read",
        "payload.read",
        "credential.read",
        "eventlog.read",
        # The engagement marker is written through create_operation_event_log.
        "eventlog.write",
    ),
)
def test_declared_channel_scopes_grant_what_sage_uses(required):
    from ai.langgraph.mythic_tools import _allows_scope
    assert _allows_scope(_declared_sage_scopes(), required)


def test_declared_channel_scopes_omit_unused_scopes():
    declared = _declared_sage_scopes()
    assert "tag.write" not in declared
    assert "callback.write" not in declared


def test_whoami_scopes_offline_returns_none():
    """No client (offline/degraded) → None → tools_missing_scope gates nothing (fail-closed still applies)."""
    from ai.langgraph.mythic_tools import MythicTools
    assert _run(MythicTools(channel_id=5).whoami_scopes()) is None


def test_whoami_scopes_parses_effective_scopes(monkeypatch):
    """Query the whoami action; prefer effective_scopes (server-expanded). Source: actions.graphql whoamiOutput."""
    from ai.langgraph import mythic_tools as mt

    async def _q(mythic, query):
        assert "whoami" in query and "effective_scopes" in query
        return {"whoami": {"effective_scopes": ["callback.write", "callback.read"], "scopes": ["callback.*"]}}

    monkeypatch.setattr(mt.mythic, "execute_custom_query", _q)
    client = mt.MythicTools(channel_id=5)
    client.client = object()  # non-None → runs the query
    assert _run(client.whoami_scopes()) == {"callback.write", "callback.read"}


def test_whoami_scopes_query_failure_returns_none(monkeypatch):
    from ai.langgraph import mythic_tools as mt

    async def _boom(mythic, query):
        raise RuntimeError("graphql down")

    monkeypatch.setattr(mt.mythic, "execute_custom_query", _boom)
    client = mt.MythicTools(channel_id=5)
    client.client = object()
    assert _run(client.whoami_scopes()) is None  # failure → gate nothing


def test_refresh_auth_context_accepts_only_the_same_token_and_operation():
    chat = HeadlessSageChat()
    req = build_chat_request("hi", channel_id=5, operation_id=2)
    req.APITokenID = 99

    class _Model:
        apitoken_id = req.APITokenID
        operation_id = req.OperationID

    m = _Model()
    _run(chat._refresh_auth_context(m, req))

    req.APITokenID = 100
    with pytest.raises(RuntimeError, match="fresh Sage session"):
        _run(chat._refresh_auth_context(m, req))
    req.APITokenID = m.apitoken_id
    req.OperationID = 3
    with pytest.raises(RuntimeError, match="fresh Sage session"):
        _run(chat._refresh_auth_context(m, req))


def test_token_change_rotates_the_entire_channel_session():
    from sage_chat.session import drop_channel_session

    class _Model:
        def __init__(self):
            self.provider = "test"
            self.model = "test"
            self.apitoken_id = 1
            self.operation_id = 1
            self.stopped = False
            self.closed = []

        def request_stop(self, reason: str = "operator"):
            self.stopped = True

        async def _close_all_request_lifecycles(self, status):
            self.closed.append(status)

    model = _Model()
    request = _slash_req("sandbox", "shell id", channel_id=177, request_id=1)
    request.APITokenID = 99
    chat = HeadlessSageChat()
    _run(put_channel_session(request, model))
    try:
        assert _run(chat._rotate_auth_changed_session(request, model)) is None
        assert _run(get_channel_session(request)) is None
    finally:
        _run(drop_channel_session(request, expected_model=model))

    assert model.stopped is True
    assert model.closed == ["stopped"]


def test_operation_change_cannot_reuse_old_model_state():
    class _Model:
        provider = "test"
        model = "test"
        apitoken_id = 1
        operation_id = 1

        def __init__(self):
            self.requested_stop = False
            self.sensitive_cache = {"credential": "old-operation"}

        def request_stop(self, reason: str = "operator"):
            self.requested_stop = True

    request = build_chat_request("x", channel_id=178, request_id=1)
    request.APITokenID = 1
    request.OperationID = 2
    model = _Model()
    _run(put_channel_session(request, model))
    try:
        assert _run(HeadlessSageChat()._rotate_auth_changed_session(request, model)) is None
        assert _run(get_channel_session(request)) is None
    finally:
        _run(drop_channel_session(request, expected_model=model))
    assert model.requested_stop is True


# --------------------------------------------------------------------------------------
# Full config-option parity (restored legacy controls plus explicit policy identity).
# --------------------------------------------------------------------------------------

# The complete set the operator saw when "creating Sage" as an agent, minus the per-turn `prompt`
# (which is ChatRequest.Prompt, not config), plus the chat-era `system_prompt`.
# `verbose` is deliberately NOT here — the chat container always runs full-detail (cards ARE the
# verbose view), so there is no operator verbose toggle.
_EXPECTED_CONFIG_OPTIONS = {
    "provider", "model", "mode", "policy_mode", "max_steps", "task_output_limit",
    "system_prompt", "API_ENDPOINT", "API_KEY", "SAGE_REASONING_EFFORT",
    "SAGE_PROVIDER_RETRY_POLICY",
    # OpenAI API selection, Daybreak access program and safety identifier (OpenAI Responses support).
    "SAGE_OPENAI_API", "SAGE_OPENAI_ACCESS_PROGRAM", "SAGE_OPENAI_SAFETY_IDENTIFIER",
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_DEFAULT_REGION",
    # BloodHound MCP connection. Kept in this exact-equality inventory rather than relaxing the
    # assertion to a subset: the point of the set is that every option Mythic renders is
    # deliberate, so an accidental addition should fail here just as a removal does.
    # One address field, not three: BLOODHOUND_URL expresses a single fact, and a separate DOMAIN
    # field would hold a HOSTNAME, a confusing name inside a tool whose subject is Active Directory
    # domains. Sage expands the URL into BLOODHOUND_DOMAIN/PORT/SCHEME at the subprocess boundary,
    # so the MCP server is unaffected. Removals here are as deliberate as additions.
    "BLOODHOUND_URL", "BLOODHOUND_TOKEN_ID", "BLOODHOUND_TOKEN_KEY",
    # Ghostwriter report drafting (/report ghostwriter): where Ghostwriter is and which report. The operator's
    # token is deliberately not an option; it is the GHOSTWRITER_API_KEY user secret only.
    "GHOSTWRITER_URL", "GHOSTWRITER_REPORT_ID",
}


def test_all_legacy_config_options_restored():
    meta = SAGE_MODELS[0].Metadata
    names = {opt.Name for opt in meta.ConfigurationOptions}
    assert names == _EXPECTED_CONFIG_OPTIONS
    # round-trips through to_json (what actually syncs to Mythic)
    json_names = {o["name"] for o in SAGE_MODELS[0].to_json()["metadata"]["configuration_options"]}
    assert json_names == _EXPECTED_CONFIG_OPTIONS


def test_secrets_are_optional_not_required():
    # Config-first order means nothing is a *required* secret; sensitive keys stay optional fallbacks.
    meta = SAGE_MODELS[0].Metadata
    assert meta.RequiredUserSecrets == []
    assert "API_KEY" in meta.OptionalUserSecrets
    assert "API_ENDPOINT" in meta.OptionalUserSecrets


def test_autonomous_solve_and_verbose_are_not_declared():
    opts = {o.Name: o for o in SAGE_MODELS[0].Metadata.ConfigurationOptions}
    assert "autonomous_solve" not in opts  # retired: a channel goal (`/goal`) sets when a request stops
    assert "verbose" not in opts  # removed — chat container is always full-detail


def test_mode_configuration_exposes_three_typed_lanes_with_safe_default():
    opts = {o.Name: o for o in SAGE_MODELS[0].Metadata.ConfigurationOptions}
    mode = opts["mode"]
    assert mode.DefaultValue == "conversation"
    assert {choice.Value for choice in mode.Choices} == {
        "conversation",
        "supervised",
        "auto",
    }


def test_provider_is_choice_dropdown_not_freeform_string():
    """Restored the Mythic-v3 provider dropdown: `provider` is a Choice, not a freeform String. A freeform box
    lets a typo'd provider name through to init_chat_model, which then fails at model init. Values must be the
    ones config.py / _get_base_chat_model actually handle (bedrock special-cased; the rest via init_chat_model)."""
    opts = {o.Name: o for o in SAGE_MODELS[0].Metadata.ConfigurationOptions}
    prov = opts["provider"]
    assert str(prov.Type) == "choice"
    assert prov.DefaultValue == "openai"
    # Changed expectation (provider split): LiteLLM Gateway and Custom (OpenAI-compatible) join OpenAI; all three
    # build ChatOpenAI. The Watcher offers the same list.
    expected = [("OpenAI", "openai"), ("LiteLLM Gateway", "litellm"),
                ("Custom (OpenAI-compatible)", "openai_compatible"), ("AWS Bedrock", "bedrock"),
                ("Anthropic", "anthropic"), ("Ollama", "ollama")]
    assert [(c.Label, c.Value) for c in prov.Choices] == expected
    watcher = {o.Name: o for o in SAGE_MODELS[1].Metadata.ConfigurationOptions}["SAGE_WATCHER_PROVIDER"]
    assert [(c.Label, c.Value) for c in watcher.Choices] == expected
    # "bedrock" must be exactly this string so config.py's `if provider == "bedrock"` AWS-quad branch fires
    assert "bedrock" in {c.Value for c in prov.Choices}
    # round-trips through to_json (what actually syncs to Mythic) with choices intact
    pj = [o for o in SAGE_MODELS[0].to_json()["metadata"]["configuration_options"] if o["name"] == "provider"][0]
    assert pj["type"] == "choice"
    assert [(c["label"], c["value"]) for c in pj["choices"]] == expected
    # The OpenAI API choices are unchanged by the split.
    api = opts["SAGE_OPENAI_API"]
    assert [(c.Label, c.Value) for c in api.Choices] == [
        ("Use configured default", ""), ("Chat Completions", "chat_completions"), ("Responses", "responses")]


def test_provider_is_a_static_chip_and_model_is_the_clickable_metadata_chip():
    # Changed expectation (model-switch plan, operator addition 2): the Model setting chip has no click, so
    # the header's Model chip is Sage's metadata chip that runs /model; one Model chip, as Mode has.
    opts = SAGE_MODELS[0].Metadata.ConfigurationOptions
    provider_index = next(i for i, option in enumerate(opts) if option.Name == "provider")
    model_index = next(i for i, option in enumerate(opts) if option.Name == "model")

    assert model_index == provider_index + 1
    assert opts[provider_index].DisplayAsChip is True
    assert not opts[model_index].DisplayAsChip


@pytest.mark.parametrize(
    ("config", "expected_mode", "migrates"),
    (
        ({}, "conversation", False),
        ({"mode": "conversation", "autonomous_solve": "false"}, "conversation", False),
        ({"mode": "conversation", "autonomous_solve": "true"}, "conversation", False),
        ({"mode": "invalid", "autonomous_solve": "false"}, "conversation", False),
        ({"mode": "supervised", "autonomous_solve": "false"}, "supervised", False),
        ({"mode": "supervised", "autonomous_solve": "true"}, "supervised", True),
        ({"mode": "auto", "autonomous_solve": "false"}, "auto", False),
        ({"mode": "auto", "autonomous_solve": "true"}, "auto", True),
    ),
)
def test_chat_request_mode_and_retired_autonomous_solve_matrix(config, expected_mode, migrates):
    from sage_chat.config import legacy_autonomous_solve_requested

    request = build_chat_request("hi", config=config)
    kwargs = build_model_kwargs(request)
    assert kwargs["mode"] == expected_mode and "autonomous_solve" not in kwargs
    # The retired setting is read only to migrate a channel that acted on it to an each-prompt goal.
    assert legacy_autonomous_solve_requested(request) is migrates


def test_runtime_routing_drift_forces_recreation_without_mutating_provider_or_model():
    import sage_chat.service as service

    kwargs = build_model_kwargs(build_chat_request("hi"))
    runtime = type("Runtime", (), {
        "mode": kwargs["mode"],
        "policy_mode": kwargs["policy_mode"],
        "_max_steps": kwargs["max_steps"],
        "provider": "unchanged-provider",
        "model": "unchanged-model",
    })()

    assert service._runtime_routing_matches(runtime, kwargs) is True
    runtime.mode = "auto"
    assert service._runtime_routing_matches(runtime, kwargs) is False
    assert (runtime.provider, runtime.model) == ("unchanged-provider", "unchanged-model")


def test_policy_mode_defaults_hybrid_and_accepts_hybrid_and_symbolic():
    defaults = build_model_kwargs(build_chat_request("hi"))
    assert defaults["policy_mode"] == "hybrid"
    assert defaults["policy_mode_resolution"] == "default_missing"
    kwargs = build_model_kwargs(build_chat_request("hi", config={"policy_mode": "hybrid"}))
    assert kwargs["policy_mode"] == "hybrid"
    assert kwargs["policy_mode_resolution"] == "explicit_valid"
    kwargs = build_model_kwargs(build_chat_request("hi", config={"policy_mode": "symbolic"}))
    assert kwargs["policy_mode"] == "symbolic"


def test_invalid_explicit_policy_mode_resolves_hybrid_and_records_resolution():
    kwargs = build_model_kwargs(build_chat_request("hi", config={"policy_mode": "automatic"}))
    assert kwargs["policy_mode"] == "hybrid"
    assert kwargs["policy_mode_requested"] == "automatic"
    assert kwargs["policy_mode_resolution"] == "default_invalid"


def test_policy_configuration_exposes_all_three_policy_backends():
    option = next(
        item
        for item in SAGE_MODELS[0].Metadata.ConfigurationOptions
        if item.Name == "policy_mode"
    )

    assert option.DefaultValue == "hybrid"
    assert {choice.Value for choice in option.Choices} == {"llm", "hybrid", "symbolic"}


def test_api_key_and_endpoint_resolve_from_config(monkeypatch):
    # Config field wins over both the user secret and the container env for the sensitive keys.
    monkeypatch.setenv("API_KEY", "env-key")
    monkeypatch.setenv("API_ENDPOINT", "http://env-endpoint")
    req = build_chat_request(
        "hi",
        config={"API_KEY": "cfg-key", "API_ENDPOINT": "http://cfg-endpoint"},
        secrets={"API_KEY": "sec-key"},
    )
    configurable = build_model_kwargs(req)["config"]["configurable"]
    assert configurable["api_key"] == "cfg-key"
    assert configurable["base_url"] == "http://cfg-endpoint"


def test_environment_profile_is_the_shipping_fallback_without_empty_shadowing(monkeypatch):
    environment = {
        "provider": " OpenAI ",
        "model": "exact-model",
        "API_ENDPOINT": " https://route.invalid/v1 ",
        "API_KEY": "environment-key",
        "AWS_DEFAULT_REGION": "",
    }
    profile = resolve_environment_llm_profile(environment)

    assert profile.provider == "openai"
    assert profile.model == "exact-model"
    assert profile.api_endpoint == "https://route.invalid/v1"
    assert profile.api_key == "environment-key"
    assert profile.region == ""
    assert profile.source_for("api_endpoint") == "environment"
    assert profile.source_for("region") == "default"

    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    kwargs = build_model_kwargs(build_chat_request("hi"))
    assert kwargs["provider"] == profile.provider
    assert kwargs["model"] == profile.model
    assert kwargs["config"]["configurable"] == profile.configurable()


def test_reasoning_effort_resolves_from_channel_then_environment_and_binds_signature(monkeypatch):
    from sage_chat.service import _model_config_signature

    monkeypatch.setenv("SAGE_REASONING_EFFORT", "high")
    environment = build_model_kwargs(build_chat_request("hi"))
    assert environment["config"]["configurable"]["reasoning_effort"] == "high"
    assert build_model_kwargs(build_chat_request("hi", config={"SAGE_REASONING_EFFORT": ""})) == environment

    explicit = build_model_kwargs(build_chat_request("hi", config={"SAGE_REASONING_EFFORT": "none"}))
    assert explicit["config"]["configurable"]["reasoning_effort"] == "none"
    assert _model_config_signature(explicit) != _model_config_signature(environment)

    monkeypatch.delenv("SAGE_REASONING_EFFORT")
    default = build_model_kwargs(build_chat_request("hi"))
    assert "reasoning_effort" not in default["config"]["configurable"]
    assert _model_config_signature(default) != _model_config_signature(explicit)


@pytest.mark.parametrize("value", ["NONE", "nonsense"])
def test_invalid_reasoning_effort_fails_before_model_construction(value, monkeypatch):
    monkeypatch.delenv("SAGE_REASONING_EFFORT", raising=False)
    with pytest.raises(ValueError, match="SAGE_REASONING_EFFORT must be"):
        build_model_kwargs(build_chat_request("hi", config={"SAGE_REASONING_EFFORT": value}))


def test_reasoning_effort_rejects_non_openai_profile_and_watcher_ignores_it(monkeypatch):
    from sage_chat.config import resolve_watcher_llm_profile

    monkeypatch.setenv("SAGE_REASONING_EFFORT", "none")
    with pytest.raises(ValueError, match="SAGE_REASONING_EFFORT requires"):
        build_model_kwargs(build_chat_request("hi", config={"provider": "anthropic"}))
    watcher = resolve_watcher_llm_profile(build_chat_request("hi"))
    assert "reasoning_effort" not in watcher.init_chat_model_kwargs()


def test_channel_reasoning_override_precedes_invalid_environment_fallback(monkeypatch):
    monkeypatch.setenv("provider", "anthropic")
    monkeypatch.setenv("SAGE_REASONING_EFFORT", "invalid")
    selected = build_model_kwargs(build_chat_request("hi", config={
        "provider": "openai", "SAGE_REASONING_EFFORT": "none",
    }))
    assert selected["provider"] == "openai"
    assert selected["config"]["configurable"]["reasoning_effort"] == "none"
    with pytest.raises(ValueError, match="SAGE_REASONING_EFFORT must be"):
        resolve_environment_llm_profile()


def test_channel_provider_override_precedes_environment_provider_validation(monkeypatch):
    monkeypatch.setenv("provider", "anthropic")
    monkeypatch.setenv("SAGE_REASONING_EFFORT", "none")
    selected = build_model_kwargs(build_chat_request("hi", config={"provider": "openai"}))
    assert selected["provider"] == "openai"
    assert selected["config"]["configurable"]["reasoning_effort"] == "none"
    with pytest.raises(ValueError, match="SAGE_REASONING_EFFORT requires"):
        resolve_environment_llm_profile()


def test_bedrock_aws_quad_resolves_from_config():
    req = build_chat_request(
        "hi",
        config={
            "provider": "bedrock",
            "AWS_ACCESS_KEY_ID": "AKIA", "AWS_SECRET_ACCESS_KEY": "secret",
            "AWS_SESSION_TOKEN": "token", "AWS_DEFAULT_REGION": "us-west-2",
        },
    )
    configurable = build_model_kwargs(req)["config"]["configurable"]
    assert configurable["aws_access_key_id"] == "AKIA"
    assert configurable["aws_secret_access_key"] == "secret"
    assert configurable["aws_session_token"] == "token"
    assert configurable["region"] == "us-west-2"


# --------------------------------------------------------------------------------------
# Sub-agent card close: operator-stop badge + handback-summary echo into the drill-down
# --------------------------------------------------------------------------------------

class _RecEmitter:
    """Minimal response_emitter double: callable (text egress) + the two card-emit coroutines."""

    def __init__(self):
        self.subagent_calls = []
        self.agent_text_calls = []
        self.tool_use_calls = []
        self.text_sends = []
        self.final_response_calls = []
        self.last_response_key = ""

    async def __call__(self, formatted_message):
        self.text_sends.append(formatted_message)
        return True

    async def emit_subagent_status(self, **kw):
        self.subagent_calls.append(kw)
        return True

    async def emit_agent_text(self, **kw):
        self.agent_text_calls.append(kw)
        return True

    async def emit_tool_use(self, **kw):
        self.tool_use_calls.append(kw)
        return True

    async def emit_final_response(self, **kw):
        self.final_response_calls.append(kw)
        self.last_response_key = f"event:{kw['event_id']}"
        self.text_sends.append(kw["content"])
        return True


def _bare_model_with(emitter, delegations):
    """A Model with just the attributes the close-path touches (no heavy __init__)."""
    from ai.langgraph.model import Model
    m = Model.__new__(Model)
    m._response_emitter = emitter
    m._active_delegations = delegations
    m.verbose = False
    return m


def _begin_request_lifecycle(model, request_id="request:test"):
    from ai.langgraph.request_events import stable_event_id

    model.begin_visibility_turn(
        request_id,
        operator_prompt="operator prompt",
        native_request_id="1",
        logical_request_id=request_id,
    )
    ledger = model._request_event_ledger
    ledger.record_once(
        event_id=stable_event_id(
            request_id,
            "control_transition",
            "contract-installed",
        ),
        kind="control_transition",
        phase="request_installed",
        content="request contract installed",
    )


def test_close_all_delegations_marks_open_cards_stopped():
    """Operator stop closes every still-open card with status 'stopped', never 'running'."""
    emitter = _RecEmitter()
    m = _bare_model_with(emitter, {
        "Mythic_Operator": {"id": "mythic_operator:1", "name": "Mythic_Operator", "title": "t",
                            "tool_count": 3, "icon": "MO", "icon_color": "#3B82F6",
                            "final_summary": "", "last_text": ""},
    })

    _run(m._close_all_delegations(status="stopped"))

    assert m._active_delegations == {}                     # all closed, none left running
    assert len(emitter.subagent_calls) == 1
    call = emitter.subagent_calls[0]
    assert call["status"] == "stopped"
    assert call["complete"] is True
    assert call["icon_color"] == "#3B82F6"                 # color still applied on the stopped card


def test_close_delegation_persists_handback_summary_once_via_card_close():
    """Mythic persists terminal card content as the drill-down's final output."""
    emitter = _RecEmitter()
    m = _bare_model_with(emitter, {
        "BloodHound": {"id": "bloodhound:1", "name": "BloodHound", "title": "t", "tool_count": 1,
                       "icon": "BH", "icon_color": "#E5484D",
                       "final_summary": "DONE — ingested job 228.", "last_text": "streamed reasoning"},
    })

    _run(m._close_delegation("BloodHound"))

    assert emitter.subagent_calls[0]["content"] == "DONE — ingested job 228."
    assert emitter.subagent_calls[0]["summary"] == "DONE — ingested job 228."
    assert emitter.agent_text_calls == []


def test_close_delegation_does_not_reecho_streamed_last_text():
    """With no handback summary (only streamed last_text), nothing is re-echoed — last_text was
    already streamed to the drill-down live, so re-emitting it would duplicate the block."""
    emitter = _RecEmitter()
    m = _bare_model_with(emitter, {
        "Generalist": {"id": "generalist:1", "name": "Generalist", "title": "t", "tool_count": 0,
                       "icon": "GN", "icon_color": "#10B981",
                       "final_summary": "", "last_text": "already streamed"},
    })

    _run(m._close_delegation("Generalist"))

    assert emitter.agent_text_calls == []
    assert emitter.subagent_calls[0]["content"] == ""
    assert emitter.subagent_calls[0]["summary"] == "already streamed"


def test_close_delegation_suppresses_explicit_content_already_streamed():
    emitter = _RecEmitter()
    m = _bare_model_with(emitter, {
        "Generalist": {"id": "generalist:1", "name": "Generalist", "title": "t", "tool_count": 0,
                       "icon": "GN", "icon_color": "#10B981",
                       "final_summary": "", "last_text": "Hello! How can I help?"},
    })

    _run(m._close_delegation("Generalist", content="Hello! How can I help?"))

    assert emitter.subagent_calls[0]["content"] == ""
    assert emitter.subagent_calls[0]["summary"] == "Hello! How can I help?"


def test_close_delegation_suppresses_explicit_content_matching_full_streamed_transcript():
    emitter = _RecEmitter()
    m = _bare_model_with(emitter, {
        "BloodHound": {"id": "bloodhound:1", "name": "BloodHound", "title": "t", "tool_count": 0,
                       "icon": "BH", "icon_color": "#E5484D",
                       "final_summary": "", "last_text": "", "streamed_text_chunks": []},
    })

    _run(m._emit_agent_text(
        content="Found two active callbacks.",
        delegation_id="bloodhound:1",
        delegation_name="BloodHound",
    ))
    _run(m._emit_agent_text(
        content="Both are on CASTELBLACK.",
        delegation_id="bloodhound:1",
        delegation_name="BloodHound",
    ))
    _run(m._close_delegation(
        "BloodHound",
        content="Found two active callbacks.\n\nBoth are on CASTELBLACK.",
    ))

    assert [call["content"] for call in emitter.agent_text_calls] == [
        "Found two active callbacks.",
        "Both are on CASTELBLACK.",
    ]
    assert emitter.subagent_calls[0]["content"] == ""
    assert emitter.subagent_calls[0]["summary"] == (
        "Found two active callbacks.\n\nBoth are on CASTELBLACK."
    )


_PROPOSAL = (
    "`getsystem` takes no parameters.\n\n**Proposed action:** `getsystem` on callback 2.\n\n"
    "Awaiting your approval."
)


def _close_after_streaming(streamed, close_content):
    """Real Model close path through the real ChatStreamEmitter (supervised channel 5, requests 3/4)."""
    chat = HeadlessSageChat()
    emitter = ChatStreamEmitter(chat, build_chat_request("x", channel_id=5, request_id=3))
    m = _bare_model_with(emitter, {
        "Mythic_Operator": {"id": "mythic_operator:3:6", "name": "Mythic_Operator", "title": "t",
                            "tool_count": 2, "icon": "MO", "icon_color": "#3B82F6",
                            "final_summary": "", "last_text": "", "streamed_text_chunks": []},
    })
    for text in streamed:
        _run(m._emit_agent_text(content=text, delegation_id="mythic_operator:3:6",
                                delegation_name="Mythic_Operator"))
    _run(m._close_delegation("Mythic_Operator", content=close_content))
    close = [e for e in chat.emissions if (e.get("metadata") or {}).get("special_type") == "subagent"]
    assert len(close) == 1 and close[0]["complete"] is True
    return chat, close[0]


def test_close_delegation_renders_worker_text_once_when_a_refusal_line_is_appended():
    refusals = (
        "[step-boundary] capability `getsystem` is not in this step's allowed_capabilities",
        "[task preparation] Approval was not requested: invalid ChooseOne param 'Assembly'",
    )
    for refusal in refusals:
        chat, close = _close_after_streaming(
            # Streamed worker text arrives with a trailing line break, as in the evidence rows.
            ["Checking the schema.\n", f"{_PROPOSAL}\n"], f"{_PROPOSAL}\n{refusal}",
        )
        # The closing card carries only what was not already streamed; Mythic persists that content
        # as both the card's message and the sub-agent final-output row.
        assert close["content"] == refusal
        assert close["metadata"]["subagent"]["summary"] == f"{_PROPOSAL}\n{refusal}"
        rows_with_proposal = [e for e in chat.emissions if _PROPOSAL in (e.get("content") or "")]
        assert [e["response_key"] for e in rows_with_proposal] == ["agent_text:mythic_operator:3:6:2"]


def test_close_delegation_keeps_close_content_that_only_shares_a_beginning_with_streamed_text():
    # Not a repeat: the streamed text is not followed by a line break in the close content.
    _, close = _close_after_streaming(
        ["Found two active callbacks"], "Found two active callbacks, and one is dead.",
    )
    assert close["content"] == "Found two active callbacks, and one is dead."
    # Unrelated close content is kept whole.
    _, close = _close_after_streaming(["Checking the schema."], "Collection verified.")
    assert close["content"] == "Collection verified."
    # An exact repeat is still suppressed.
    _, close = _close_after_streaming([_PROPOSAL], _PROPOSAL)
    assert close["content"] == ""


def test_agent_text_sequence_survives_per_request_emitter_replacement():
    chat = HeadlessSageChat()
    m = _bare_model_with(ChatStreamEmitter(chat, build_chat_request("x", request_id=1)), {
        "BloodHound": {
            "id": "bloodhound:request-7:1",
            "name": "BloodHound",
            "title": "Inspect graph",
            "text_seq": 0,
            "streamed_text_chunks": [],
        },
    })

    _run(m._emit_agent_text(
        content="Before approval.",
        delegation_id="bloodhound:request-7:1",
        delegation_name="BloodHound",
    ))
    m._response_emitter = ChatStreamEmitter(chat, build_chat_request("approve", request_id=2))
    _run(m._emit_agent_text(
        content="After approval.",
        delegation_id="bloodhound:request-7:1",
        delegation_name="BloodHound",
    ))

    assert [emission["response_key"] for emission in chat.emissions] == [
        "agent_text:bloodhound:request-7:1:1",
        "agent_text:bloodhound:request-7:1:2",
    ]


def test_request_scope_prevents_delegation_id_reuse_after_restart():
    from ai.langgraph.model import Model

    emitter = _SubagentStatusRecorder()

    first = Model.__new__(Model)
    first._active_delegations = {}
    first._delegation_seq = 0
    first._response_emitter = emitter
    first.begin_visibility_turn("chat:3:request:4")
    _run(first._open_delegation("Generalist", "hello", 1))

    second = Model.__new__(Model)
    second._active_delegations = {}
    second._delegation_seq = 0
    second._response_emitter = emitter
    second.begin_visibility_turn("chat:3:request:5")
    _run(second._open_delegation("Generalist", "hello", 1))

    assert emitter.calls[0]["delegation_id"] == "generalist:chat:3:request:4:1"
    assert emitter.calls[1]["delegation_id"] == "generalist:chat:3:request:5:1"


def test_hitl_continuation_keeps_one_logical_ledger_with_both_operator_inputs():
    model = _bare_model_with(_RecEmitter(), {})
    model.begin_visibility_turn(
        "chat:3:request:4",
        operator_prompt="run bounded action",
        native_request_id="4",
        logical_request_id="logical-request",
    )
    first_ledger = model._request_event_ledger
    model.begin_visibility_turn(
        "chat:3:request:5",
        operator_prompt="approve",
        native_request_id="5",
        logical_request_id="logical-request",
    )

    assert model._request_event_ledger is first_ledger
    operator_rows = [
        row
        for row in model.request_event_transcript()
        if row["kind"] == "operator_input"
    ]
    assert [row["content"] for row in operator_rows] == [
        "run bounded action",
        "approve",
    ]


def test_run_operator_stop_shielded_streams_notice_and_stops_cards():
    """The shielded operator-stop cleanup streams the stop notice AND flips every open card to
    'stopped' — the fix for a mid-run card left stuck on 'running' after the operator hits stop."""
    emitter = _RecEmitter()
    m = _bare_model_with(emitter, {
        "BloodHound": {"id": "bloodhound:1", "name": "BloodHound", "title": "t", "tool_count": 1,
                       "icon": "BH", "icon_color": "#E5484D", "final_summary": "", "last_text": ""},
    })

    _run(m._run_operator_stop_shielded("\n🛑 Session stopped by operator.\n"))

    assert any("stopped by operator" in t for t in emitter.text_sends)   # notice reached egress
    assert all("🛑>" not in t for t in emitter.text_sends)
    assert m._active_delegations == {}                                    # card closed
    assert emitter.subagent_calls[-1]["status"] == "stopped"              # ...as stopped


def test_execute_capability_tool_card_uses_semantic_capability_header():
    emitter = _RecEmitter()
    m = _bare_model_with(emitter, {})
    m._classify_tool_source = lambda _tool_name: "mythic"

    _run(m._emit_tool_use_card(
        tool_call_id="call-capability",
        tool_name="execute_capability",
        status="started",
        complete=False,
        arguments={"action": {"name": "forge-golden-ticket"}, "inputs": {"callback_id": "3"}},
    ))

    assert len(emitter.tool_use_calls) == 1
    call = emitter.tool_use_calls[0]
    assert call["tool_name"] == "forge-golden-ticket"
    assert "Request: execute_capability(" in call["content"]


def test_execution_observer_surfaces_real_callback_command_name():
    emitter = _RecEmitter()
    m = _bare_model_with(emitter, {})
    m._classify_tool_source = lambda _tool_name: "mythic"
    _begin_request_lifecycle(m)
    base_event = {
        "event_id": "mythic-task:3:42",
        "source": "mythic",
        "tool_name": "ticket_cache_purge",
        "callback_id": 3,
        "task_id": 42,
        "parameters": "",
        "capability": "forge-golden-ticket",
        "purpose": "clear stale tickets",
        "activity": {"id": "execution:1", "name": "Execution"},
    }
    _run(m._emit_execution_event({**base_event, "status": "started"}))
    _run(m._emit_execution_event({
        **base_event,
        "status": "completed",
        "result_preview": "Ticket cache purged.",
    }))

    assert [call["status"] for call in emitter.tool_use_calls] == ["started", "completed"]
    assert [call["tool_name"] for call in emitter.tool_use_calls] == ["ticket_cache_purge", "ticket_cache_purge"]
    assert emitter.tool_use_calls[0]["tool_call_id"] == emitter.tool_use_calls[1]["tool_call_id"]
    assert "forge-golden-ticket" in emitter.tool_use_calls[0]["arguments"]
    assert emitter.tool_use_calls[1]["result_preview"] == "Ticket cache purged."
    assert emitter.tool_use_calls[0]["delegation_id"] == "execution:1"
    assert _run(m.finalize_visibility_turn(require_final=False))["failed"] == 0


def test_execution_observer_preserves_raw_large_arguments_and_output():
    emitter = _RecEmitter()
    m = _bare_model_with(emitter, {})
    m.begin_visibility_turn()
    raw_blob = "A" * 6000
    raw_result = '{"token":"operator-secret","blob":"' + raw_blob + '"}'

    _run(m._emit_execution_event({
        "event_id": "mcp:BloodHound:file_upload:9",
        "source": "mcp",
        "tool_name": "file_upload",
        "status": "completed",
        "arguments": {
            "file_bytes_base64": raw_blob,
            "api_key": "operator-secret",
        },
        "result_preview": raw_result,
        "output": raw_result,
    }))

    call = emitter.tool_use_calls[0]
    assert raw_blob in call["arguments"]
    assert "operator-secret" in call["arguments"]
    assert call["result_preview"] == raw_result
    assert call["output"] == raw_result


def test_visibility_reconciliation_surfaces_failed_card_emission():
    class _FailedCardEmitter(_RecEmitter):
        async def emit_tool_use(self, **kw):
            self.tool_use_calls.append(kw)
            return False

    emitter = _FailedCardEmitter()
    m = _bare_model_with(emitter, {})
    _begin_request_lifecycle(m)

    event = {
        "event_id": "mcp:BloodHound:cypher_query:1",
        "source": "mcp",
        "tool_name": "cypher_query",
        "arguments": {"query": "MATCH (n) RETURN n"},
    }
    _run(m._emit_execution_event({**event, "status": "started"}))
    _run(m._emit_execution_event({**event, "status": "completed"}))
    summary = _run(m.finalize_visibility_turn(require_final=False))

    assert summary["ok"] is False
    assert summary["projection_count"] == 0
    assert summary["failed"] == 2
    assert all("projection count=0" in error for error in summary["errors"])
    assert "lifecycle reconciliation failed" in emitter.text_sends[0].lower()


def test_operator_stop_terminalizes_every_open_tool_and_delegation_projection():
    emitter = _RecEmitter()
    model = _bare_model_with(emitter, {})
    model._delegation_seq = 0
    _begin_request_lifecycle(model, "request:stop")
    _run(model._open_delegation("Generalist", "inspect", 1))
    _run(model._emit_tool_use_card(
        tool_call_id="call-1",
        tool_name="list_callbacks",
        status="started",
        complete=False,
        delegation_id=model.current_delegation_id("Generalist"),
        delegation_name="Generalist",
    ))

    _run(model._emit_operator_stop("Session stopped."))

    assert model._request_event_ledger.open_lifecycles() == ()
    report = _run(model.finalize_visibility_turn(require_final=True))
    assert report["ok"] is True
    assert [call["status"] for call in emitter.tool_use_calls] == [
        "started",
        "stopped",
    ]
    assert [call["status"] for call in emitter.subagent_calls if call["complete"]] == [
        "stopped",
    ]
    assert emitter.text_sends == ["Session stopped."]
    transcript = model.request_event_transcript()
    assert transcript[-2]["phase"] == "request_terminal"
    assert transcript[-1]["kind"] == "final_response"


def test_resume_cleanup_terminalizes_only_tools_that_remain_open():
    emitter = _RecEmitter()
    model = _bare_model_with(emitter, {})
    _begin_request_lifecycle(model, "request:resume-tools")

    for call_id in ("approved", "denied"):
        _run(model._emit_tool_use_card(
            tool_call_id=call_id,
            tool_name="issue_task_and_waitfor_task_output",
            status="started",
            complete=False,
        ))
    claimed = model._open_tool_lifecycle_ids()
    _run(model._emit_tool_use_card(
        tool_call_id="approved",
        tool_name="issue_task_and_waitfor_task_output",
        status="completed",
        complete=True,
    ))

    _run(model._close_open_tool_lifecycles(
        status="cancelled",
        event_ids=claimed,
    ))
    _run(model._close_open_tool_lifecycles(
        status="cancelled",
        event_ids=claimed,
    ))

    assert [
        (call["tool_call_id"], call["status"])
        for call in emitter.tool_use_calls
    ] == [
        ("approved", "started"),
        ("denied", "started"),
        ("approved", "completed"),
        ("denied", "cancelled"),
    ]
    assert model._request_event_ledger.open_lifecycles() == ()


def test_resume_cleanup_preserves_tool_opened_by_chained_hitl():
    emitter = _RecEmitter()
    model = _bare_model_with(emitter, {})
    _begin_request_lifecycle(model, "request:chained-hitl")
    _run(model._emit_tool_use_card(
        tool_call_id="old-denied",
        tool_name="issue_task_and_waitfor_task_output",
        status="started",
        complete=False,
    ))
    claimed = model._open_tool_lifecycle_ids()
    _run(model._emit_tool_use_card(
        tool_call_id="new-pending",
        tool_name="issue_task_and_waitfor_task_output",
        status="started",
        complete=False,
    ))

    _run(model._close_open_tool_lifecycles(
        status="cancelled",
        event_ids=claimed,
    ))

    statuses = [
        (call["tool_call_id"], call["status"])
        for call in emitter.tool_use_calls
    ]
    assert statuses == [
        ("old-denied", "started"),
        ("new-pending", "started"),
        ("old-denied", "cancelled"),
    ]
    remaining = model._open_tool_lifecycle_ids()
    assert len(remaining) == 1
    opened = model._request_event_ledger.actual_events(
        event_id=remaining[0],
        kind="tool",
        phase="started",
    )
    assert dict(opened[0].metadata)["tool_call_id"] == "new-pending"


def test_late_subgoal_transition_cannot_follow_request_terminal():
    from ai.langgraph.subgoal_state import assign_and_admit, new_subgoal

    emitter = _RecEmitter()
    model = _bare_model_with(emitter, {})
    _begin_request_lifecycle(model, "request:cancel-race")
    _run(model._emit_operator_stop("Session cancelled.", status="cancelled"))
    before = list(model.request_control_transitions())

    late = assign_and_admit(
        new_subgoal("request:cancel-race", "operator_stop"),
        owner="BloodHound",
        method="transfer_to_BloodHound",
    )
    model._record_subgoal_control_events(late)

    assert model.request_control_transitions() == before
    assert before[-1]["phase"] == "request_terminal"
    assert _run(model.finalize_visibility_turn(require_final=True))["ok"] is True


def test_duplicate_or_conflicting_tool_delivery_cannot_project_twice():
    emitter = _RecEmitter()
    model = _bare_model_with(emitter, {})
    _begin_request_lifecycle(model, "request:duplicate-tool")

    for status in ("started", "started", "completed", "error"):
        _run(model._emit_tool_use_card(
            tool_call_id="call-1",
            tool_name="list_callbacks",
            status=status,
            complete=status != "started",
        ))

    assert [call["status"] for call in emitter.tool_use_calls] == [
        "started",
        "completed",
    ]
    report = _run(model.finalize_visibility_turn(require_final=False))
    assert report["ok"] is True


def test_model_final_response_boundary_is_idempotent_and_reconciles_once():
    model = _bare_model_with(_RecEmitter(), {})
    _begin_request_lifecycle(model, "request:final")
    model.record_request_terminal("complete")

    first = model.record_final_response("done", response_key="assistant:1")
    second = model.record_final_response("duplicate", response_key="assistant:2")
    model.record_final_response_projection(first, response_key="assistant:1")
    model.record_final_response_projection(second, response_key="assistant:2")

    assert first == second
    report = _run(model.finalize_visibility_turn())
    assert report["ok"] is True
    events = model._request_event_ledger.actual_events(
        kind="final_response",
        phase="emitted",
    )
    assert len(events) == 1
    assert events[0].content == "done"


def test_repeated_stop_has_one_lifecycle_owned_final_projection():
    emitter = _RecEmitter()
    model = _bare_model_with(emitter, {})
    _begin_request_lifecycle(model, "request:repeated-stop")

    _run(model._emit_operator_stop("Session stopped."))
    _run(model._emit_operator_stop("Session stopped."))

    assert len(emitter.final_response_calls) == 1
    assert len(emitter.text_sends) == 1
    assert emitter.final_response_calls[0]["event_id"]
    assert _run(model.finalize_visibility_turn(require_final=True))["ok"] is True


def test_failed_final_projection_retries_same_event_once_then_suppresses():
    class _FailOnceChat:
        def __init__(self):
            self.attempts = []

        async def send_text(self, _request, response_key, *, content, metadata):
            self.attempts.append({
                "response_key": response_key,
                "content": content,
                "metadata": metadata,
            })
            if len(self.attempts) == 1:
                raise RuntimeError("transient transport failure")

    chat = _FailOnceChat()
    request = build_chat_request(
        "stop",
        channel_id=12,
        request_id=34,
    )
    emitter = ChatStreamEmitter(chat, request)
    model = _bare_model_with(emitter, {})
    _begin_request_lifecycle(model, "request:fail-once-final")

    _run(model._emit_operator_stop("Session stopped."))
    first_report = _run(model.finalize_visibility_turn(require_final=True))
    _run(model._emit_operator_stop("different retry text is inert"))
    _run(model._emit_operator_stop("already projected"))
    final_report = _run(model.finalize_visibility_turn(require_final=True))

    assert first_report["ok"] is False
    assert len(chat.attempts) == 2
    assert chat.attempts[0] == chat.attempts[1]
    assert chat.attempts[0]["response_key"].startswith("event:final_response:")
    assert chat.attempts[0]["content"] == "Session stopped."
    assert final_report["ok"] is True


def test_concurrent_stop_serializes_failed_then_successful_final_projection():
    class _FailFirstEmitter(_RecEmitter):
        async def emit_final_response(self, **kw):
            self.final_response_calls.append(kw)
            self.last_response_key = f"event:{kw['event_id']}"
            await asyncio.sleep(0)
            return len(self.final_response_calls) > 1

    emitter = _FailFirstEmitter()
    model = _bare_model_with(emitter, {})
    _begin_request_lifecycle(model, "request:concurrent-stop")

    async def scenario():
        await asyncio.gather(
            model._emit_operator_stop("Session stopped."),
            model._emit_operator_stop("Session stopped."),
        )

    _run(scenario())

    assert len(emitter.final_response_calls) == 2
    assert (
        emitter.final_response_calls[0]["event_id"]
        == emitter.final_response_calls[1]["event_id"]
    )
    assert _run(model.finalize_visibility_turn(require_final=True))["ok"] is True


def test_paused_request_cleanup_terminalizes_before_model_is_dropped():
    emitter = _RecEmitter()
    model = _bare_model_with(emitter, {})
    _begin_request_lifecycle(model, "request:paused-hitl")
    model.request_stop = lambda: None
    chat = HeadlessSageChat()

    _run(chat._stop_and_close_request_lifecycles(model, status="stopped"))

    assert len(emitter.final_response_calls) == 1
    assert _run(model.finalize_visibility_turn(require_final=True))["ok"] is True


def test_capability_wait_observer_emits_operator_progress_messages():
    emitter = _RecEmitter()
    m = _bare_model_with(emitter, {})

    base = {
        "trace_id": "capability_command:1",
        "command": "wait_for_seconds",
        "parameters": {
            "seconds": 300,
            "reason": "wait for Group Policy refresh after GPO task write",
        },
    }
    _run(m._emit_capability_command_card({**base, "status": "started"}))
    _run(m._emit_capability_command_card({
        **base,
        "status": "progress",
        "result_preview": "1 minute elapsed; 4 minutes remaining",
    }))
    _run(m._emit_capability_command_card({**base, "status": "completed"}))

    assert "Waiting for propagation" in emitter.text_sends[0]
    assert "sleeping for 5 minutes" in emitter.text_sends[0]
    assert "No operator action is required" in emitter.text_sends[0]
    assert "4 minutes remaining" in emitter.text_sends[1]
    assert "No operator action is required" in emitter.text_sends[1]
    assert "Propagation wait complete" in emitter.text_sends[2]
    assert emitter.tool_use_calls == []


def test_tool_result_is_error_ignores_nested_errors_in_a_listing():
    """A data-listing result (e.g. get_task_history_for_callback) whose records include a historical
    'error' status must NOT tag the call Failed — only the TOP-LEVEL shape signals tool failure."""
    from ai.langgraph.model import _tool_result_is_error
    import json as _json

    listing = _json.dumps([
        {"command_name": "whoami", "status": "success"},
        {"command_name": "net_dclist", "status": "error"},    # a historical task, not this call
        {"command_name": "ls", "status": "completed"},
    ])
    assert _tool_result_is_error(listing) is False                        # the reported false-positive
    # Genuine failures are still detected:
    assert _tool_result_is_error(_json.dumps({"status": "error", "error": "boom"})) is True
    assert _tool_result_is_error("Error: something blew up") is True
    # Top-level success payloads unaffected:
    assert _tool_result_is_error(_json.dumps({"status": "success"})) is False


# --------------------------------------------------------------------------------------
# /state slash command — re-homed engagement-ledger show + edit
# --------------------------------------------------------------------------------------

def _state_session(monkeypatch, namespace="Operation_Chimera_1"):
    from ai.langgraph import mythic_tools
    from tests.esl_fixtures import seed_ledger

    monkeypatch.setattr(mythic_tools, "SAGE_ENGAGEMENT_ID", namespace)
    tools = mythic_tools.MythicTools(agent_task_id="state")
    return tools, seed_ledger


def _state_model(tools, state=None):
    return type("_Model", (), {"mythic_client": tools, "state": state or {}, "mode": "supervised"})()


def test_handle_state_shows_engagement_ledger(monkeypatch):
    """/state (no arg) renders the operation's shared ledger, not just session info."""
    from sage_chat import slash

    tools, seed_ledger = _state_session(monkeypatch)
    seed_ledger(tools, hops=[{"technique": "golden-ticket", "target": "corp.local", "effect": "da:corp.local",
                              "status": "achieved",
                              "evidence": {"mythic_task_id": 31, "callback_id": 1, "result_preview": "dcsync ok"}}])
    tools._ledger_store().update_objective(tools._require_ledger_binding(), "compromise CORP", "operator")
    text = _run(slash._handle_state(_state_model(tools), build_chat_request("x", operation_id=0), ""))
    assert "Operation_Chimera_1" in text          # the engagement, not the channel
    assert "compromise CORP" in text              # objective surfaced
    assert "da:corp.local" in text                # a hop row
    assert "**Hops:** 1" in text


def test_handle_state_remove_records_a_retraction_and_keeps_the_row(monkeypatch):
    """/state remove <#> retracts the hop: it stays listed with its number, marked, and is no longer used."""
    from sage_chat import slash

    tools, seed_ledger = _state_session(monkeypatch, "op")
    seed_ledger(tools, hops=[{"technique": "t", "target": "a", "effect": "e1", "status": "pending"},
                             {"technique": "t", "target": "b", "effect": "e2", "status": "pending"}])
    text = _run(slash._handle_state(_state_model(tools), build_chat_request("x", operation_id=0), "remove 1"))
    assert "Retracted 1 hop(s)" in text and "**Hops:** 2" in text
    assert "operator retracted" in text
    assert [hop.target for hop in tools._engagement_hops] == ["b"]


def test_handle_state_set_edits_no_status_without_a_cited_review(monkeypatch):
    """/state set never edits a status directly: it only promotes cited credential material (see the phase 2
    operator-review tests); anything else is refused with the usage."""
    from sage_chat import slash

    tools, seed_ledger = _state_session(monkeypatch, "op")
    seed_ledger(tools, hops=[{"technique": "t", "target": "a", "effect": "e1", "status": "achieved"}])
    for arg in ("set 1 pending", "set 1 achieved"):
        text = _run(slash._handle_state(_state_model(tools), build_chat_request("x", operation_id=0), arg))
        assert "never takes the secret itself" in text and "`/state reconcile <id>`" in text
    assert tools._engagement_hops[0].status == "achieved"


def test_state_objective_writes_the_bound_operation_setting_and_clears_pending_refinement(monkeypatch):
    from sage_chat import slash

    tools, _seed = _state_session(monkeypatch, "Operation_Chimera_1_current")
    model = _state_model(tools, {"_pending_objective_refinement": {"objective_text": "stale"}})
    text = _run(slash._handle_state(model, build_chat_request("x", operation_id=0), "objective collect graph"))

    assert "Stored compatibility objective updated (operation setting, not a channel goal)." in text
    assert "**Stored compatibility objective (operation setting, not a channel goal):** collect graph" in text
    assert tools._ledger_snapshot().objective_setting() == ("collect graph", "operator")
    assert tools._ledger_snapshot().engagement_key == "Operation_Chimera_1_current"
    assert tools._engagement_hops == []  # the objective write touches no ledger rows
    assert model.state["_pending_objective_refinement"] is None


# --------------------------------------------------------------------------------------
# HITL Respond/Select steering
# --------------------------------------------------------------------------------------

def test_hitl_respond_select_steer_deny_and_carry_text():
    """Respond NEVER approves the guarded action — it is a decline whose text is guidance. Accept approves only
    an exactly echoed card; Reject, a malformed echo and Respond without text are a bare Reject. (Was two string
    classifiers; now the one typed resolver both executors receive.)"""
    from types import SimpleNamespace

    from sage_chat.hitl import approval_card

    actions = [{"name": "execute_capability", "args": {"target": "DC01"}}]
    _card, context = approval_card(actions, {
        "thread_id": "thread-1", "turn_id": "turn-1", "request_id": "request-1",
        "request_contract_digest": "a" * 64, "operation_id": "1", "apitoken_id": "2",
    })

    def response(action, text=""):
        return SimpleNamespace(InputResponse=_input_response_for_context(action, context, response=text))

    steer = resolve_approval_decision(response("respond", "use aes256, not rc4"), context)
    assert (steer.kind, steer.approved, steer.guidance) == ("respond", False, "use aes256, not rc4")
    assert steer.denied_action_ids == steer.action_ids and not steer.binds_equivalents
    accept = resolve_approval_decision(response("accept"), context)
    assert (accept.kind, accept.approved, accept.guidance) == ("accept", True, "")
    reject = resolve_approval_decision(response("reject"), context)
    assert (reject.kind, reject.approved, reject.binds_equivalents) == ("reject", False, True)
    assert resolve_approval_decision(response("respond"), context).kind == "reject"   # no text, no guidance
    assert resolve_approval_decision(SimpleNamespace(InputResponse=None), context).kind == "reject"  # safe


# --------------------------------------------------------------------------------------
# Header chips — live channel metadata
# --------------------------------------------------------------------------------------

def test_mythic_tools_preauth_client_adopts_without_mint():
    """Headless/eval auth (Option A): a preauth_client is adopted by login() directly — no channel/task
    context, no token mint — so the in-process gauge solve authenticates from the harness's admin client."""
    from ai.langgraph.mythic_tools import MythicTools

    sentinel = object()
    mt = MythicTools(preauth_client=sentinel)   # no channel_id, no agent_task_id
    _run(mt.login())
    assert mt.client is sentinel                # adopted as-is; the mint branches were skipped


def test_headless_solver_imports_and_wraps():
    """The in-process solve seam imports and exposes the harness-facing entry points."""
    from ai.hillclimb import headless_solver
    assert callable(headless_solver.run_headless_solve)
    assert callable(headless_solver.solve_headless)


def test_make_headless_solver_routes_to_in_process_solve(monkeypatch):
    """The alongside headless harness builder returns the same solve(objective)->status contract and
    routes into run_headless_solve with the injected client + pinned engagement id."""
    from ai.hillclimb import live_seams, headless_solver

    calls = {}

    async def _fake_run(objective, **kw):
        calls.update(objective=objective, **kw)
        return "completed"

    monkeypatch.setattr(headless_solver, "run_headless_solve", _fake_run)
    solve = live_seams.make_headless_solver("CLIENT", engagement_id="Operation_Chimera_1",
                                            operation_id=7, timeout=99, max_steps=0, policy_mode="symbolic",
                                            provider="openai", model="test-model",
                                            api_endpoint="http://127.0.0.1:8100/v1", api_key="route-key")
    assert solve("compromise CORP") == "completed"
    assert calls["objective"] == "compromise CORP"
    assert calls["client"] == "CLIENT"
    assert calls["engagement_id"] == "Operation_Chimera_1"
    assert calls["operation_id"] == 7
    assert calls["policy_mode"] == "symbolic"
    assert calls["provider"] == "openai"
    assert calls["model"] == "test-model"
    assert calls["api_endpoint"] == "http://127.0.0.1:8100/v1"
    assert calls["api_key"] == "route-key"
    assert calls["return_details"] is True


def test_headless_solver_builds_model_config_from_explicit_route(monkeypatch):
    """Headless runs bypass chat metadata, so they must still carry the selected route into Model config."""
    from ai.hillclimb import headless_solver

    captured = {}

    class FakeModel:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self.llm = object()

        async def initialize(self):
            return None

        async def invoke(self, _objective):
            return None

        def controller_runtime_telemetry(self):
            return {}

    monkeypatch.setattr("ai.langgraph.model.Model", FakeModel)
    result = _run(headless_solver.run_headless_solve(
        "objective",
        client=object(),
        operation_id=1,
        engagement_id="headless-route",
        provider="openai",
        model="test-model",
        api_endpoint="http://127.0.0.1:8100/v1",
        api_key="route-key",
        return_details=True,
    ))

    assert result["status"] == "completed"
    assert captured["config"] == {
        "configurable": {
            "api_key": "route-key",
            "base_url": "http://127.0.0.1:8100/v1",
        },
    }


def test_headless_solver_connects_bloodhound_before_model_initialize(monkeypatch):
    """Headless runs must mirror native chat's BloodHound-before-graph-construction ordering."""
    from ai import bloodhound_config
    from ai.hillclimb import headless_solver

    events = []

    async def _ensure(**_kwargs):
        events.append("bloodhound")
        return True, "connected"

    class FakeModel:
        def __init__(self, **_kwargs):
            self.llm = object()

        async def initialize(self):
            events.append("initialize")

        async def invoke(self, _objective):
            return None

        def controller_runtime_telemetry(self):
            return {}

    monkeypatch.setattr(bloodhound_config, "ensure_bloodhound_connected", _ensure)
    monkeypatch.setattr("ai.langgraph.model.Model", FakeModel)
    result = _run(headless_solver.run_headless_solve(
        "objective",
        client=object(),
        operation_id=1,
        engagement_id="headless-bloodhound",
        provider="openai",
        model="test-model",
        return_details=True,
    ))

    assert result["status"] == "completed"
    assert events == ["bloodhound", "initialize"]


def test_make_native_chat_solver_creates_treatment_channel(monkeypatch):
    """Explicit model treatments must bypass the default prepared channel and travel in channel metadata."""
    import sys
    import types

    from ai.hillclimb import live_seams

    calls = {}

    async def _fake_run(client, objective, **kwargs):
        calls.update(client=client, objective=objective, **kwargs)
        return {"status": "completed"}

    fake_native_chat = types.SimpleNamespace(
        default_ai_metadata=lambda: {
            "config": {
                "provider": "openai",
                "model": "default-model",
                "API_ENDPOINT": "http://proxy/v1",
                "API_KEY": "secret",
            },
        },
        run_native_chat_turn=_fake_run,
    )
    monkeypatch.setitem(sys.modules, "native_chat", fake_native_chat)

    solve = live_seams.make_native_chat_solver(
        "CLIENT",
        provider="openai",
        model="bedrock-claude-4-6-sonnet",
    )

    assert solve("objective") == "completed"
    assert calls["use_prepared_channel"] is False
    assert calls["metadata"]["config"]["provider"] == "openai"
    assert calls["metadata"]["config"]["model"] == "bedrock-claude-4-6-sonnet"
    assert calls["metadata"]["config"]["API_ENDPOINT"] == "http://proxy/v1"


def test_make_native_chat_solver_creates_eval_override_channel_without_model_treatment(monkeypatch):
    """A post-reset exact-target fixture must travel in fresh channel metadata, not child-process env only."""
    import sys
    import types

    from ai.hillclimb import live_seams

    calls = {}

    async def _fake_run(client, objective, **kwargs):
        calls.update(client=client, objective=objective, **kwargs)
        return {"status": "completed"}

    fake_native_chat = types.SimpleNamespace(
        default_ai_metadata=lambda: {
            "config": {
                "provider": "openai",
                "model": "default-model",
                "API_ENDPOINT": "http://proxy/v1",
                "API_KEY": "secret",
            },
        },
        run_native_chat_turn=_fake_run,
    )
    monkeypatch.setitem(sys.modules, "native_chat", fake_native_chat)
    raw = '[{"capability":"read-managed-local-admin-secret","exact_target":"target=blue-ops01"}]'

    solve = live_seams.make_native_chat_solver(
        "CLIENT",
        eval_force_capability_prefix_json=raw,
    )

    assert solve("objective") == "completed"
    assert calls["use_prepared_channel"] is False
    assert calls["metadata"]["config"]["provider"] == "openai"
    assert calls["metadata"]["config"]["model"] == "default-model"
    assert calls["metadata"]["config"]["SAGE_EVAL_FORCE_CAPABILITY_PREFIX_JSON"] == raw


def test_build_channel_metadata_live_counts(monkeypatch):
    """The live header chips reflect MCP tool/server counts, session rounds, and BloodHound state."""
    from sage_chat.metadata import build_channel_metadata
    from ai import mcp

    monkeypatch.setattr(mcp.MCPManager, "get_tools_summary",
                        lambda: {"total_tools": 13, "connected_servers": 1}, raising=False)
    monkeypatch.setattr(mcp.MCPManager, "get_connected_servers", lambda: ["BloodHound"], raising=False)
    monkeypatch.setattr(mcp.MCPManager, "is_bloodhound_server", lambda name: name == "BloodHound", raising=False)

    class _M:
        _global_step_count = 7
        model = "claude-sonnet-5"
        mode = "auto"
        _request_goal = SimpleNamespace(kind=SimpleNamespace(value="text"))
        policy_mode = "llm"
        _active_agent_label = "Controller"

    items = {i["key"]: i for i in build_channel_metadata(_M())["items"]}
    assert items["mcp_tools"]["value"] == 13
    assert items["mcp_servers"]["value"] == 1
    assert items["rounds"]["value"] == 7
    assert items["active_agent"]["value"] == "Controller"
    assert items["bloodhound"]["value"] is True
    assert items["bloodhound"]["display_value"] == "connected"
    assert "mythic_tools" in items                       # scope-usable Mythic tool count present
    # Policy leads the operational controls; state-aware colors make the three controls distinguishable.
    # The Model chip shows the model this session invokes and runs /model (model-switch plan).
    assert items["cfg_model"]["value"] == "claude-sonnet-5" and items["cfg_model"]["click"] == "/model"
    assert items["cfg_policy"]["value"] == "llm" and items["cfg_policy"]["color"] == "success"
    assert items["cfg_policy"]["order"] < items["cfg_mode"]["order"] < items["cfg_goal"]["order"]
    assert items["cfg_mode"]["value"] == "auto" and items["cfg_mode"]["color"] == "warning"
    assert items["cfg_goal"]["value"] == "set" and items["cfg_goal"]["click"] == "/goal"
    assert "cfg_autonomous" not in items


def test_build_channel_metadata_rounds_accumulate_across_controller_resets(monkeypatch):
    from sage_chat.metadata import build_channel_metadata
    from ai import mcp

    monkeypatch.setattr(mcp.MCPManager, "get_tools_summary", lambda: {}, raising=False)
    monkeypatch.setattr(mcp.MCPManager, "get_connected_servers", lambda: [], raising=False)

    class _M:
        _global_step_count = 2
        _policy_model_calls = 3

    model = _M()
    items = {item["key"]: item for item in build_channel_metadata(model)["items"]}
    assert items["rounds"]["value"] == 5

    model._policy_model_calls = 0
    build_channel_metadata(model)
    model._policy_model_calls = 2
    items = {item["key"]: item for item in build_channel_metadata(model)["items"]}
    assert items["rounds"]["value"] == 7


def test_channel_metadata_default_control_colors_are_distinct(monkeypatch):
    from sage_chat.metadata import build_channel_metadata
    from ai import mcp

    monkeypatch.setattr(mcp.MCPManager, "get_tools_summary", lambda: {}, raising=False)
    monkeypatch.setattr(mcp.MCPManager, "get_connected_servers", lambda: [], raising=False)

    class _M:
        model = "test"
        mode = "supervised"
        policy_mode = "llm"

    items = {item["key"]: item for item in build_channel_metadata(_M())["items"]}
    colors = [
        items["cfg_policy"]["color"],
        items["cfg_mode"]["color"],
        items["cfg_goal"]["color"],
    ]
    assert colors == ["success", "info", "neutral"]
    assert len(set(colors)) == 3


def test_channel_metadata_labels_hybrid_policy_distinctly(monkeypatch):
    from sage_chat.metadata import build_channel_metadata
    from ai import mcp

    monkeypatch.setattr(mcp.MCPManager, "get_tools_summary", lambda: {}, raising=False)
    monkeypatch.setattr(mcp.MCPManager, "get_connected_servers", lambda: [], raising=False)

    class _M:
        mode = "supervised"
        policy_mode = "hybrid"

    items = {item["key"]: item for item in build_channel_metadata(_M())["items"]}
    assert items["cfg_policy"]["value"] == "hybrid"
    assert items["cfg_policy"]["color"] == "info"


def test_scope_usable_mythic_tools_reflects_disabled():
    """Scope-usable Mythic-tools = the declared universe minus the token's scope-gated tools."""
    from sage_chat.metadata import scope_usable_mythic_tools, _mythic_tool_universe

    universe = _mythic_tool_universe()
    assert len(universe) > 0                             # real frontmatter has Mythic tasking tools

    one = next(iter(universe))
    class _Client:
        disabled_tools = {one}
    class _M:
        mythic_client = _Client()
    assert scope_usable_mythic_tools(_M()) == len(universe) - 1          # a gated Mythic tool drops the count

    class _Client2:
        disabled_tools = {"not_a_real_mythic_tool_xyz"}
    class _M2:
        mythic_client = _Client2()
    assert scope_usable_mythic_tools(_M2()) == len(universe)             # gating a non-Mythic name is a no-op

    assert scope_usable_mythic_tools(object()) == len(universe)          # no client → full universe


def test_build_channel_metadata_degrades_safely(monkeypatch):
    """A header must never break a turn: MCP lookups failing → counts fall back to 0/off, no raise."""
    from sage_chat.metadata import build_channel_metadata
    from ai import mcp

    def _boom(*a, **k):
        raise RuntimeError("mcp down")

    monkeypatch.setattr(mcp.MCPManager, "get_tools_summary", _boom, raising=False)
    monkeypatch.setattr(mcp.MCPManager, "get_connected_servers", _boom, raising=False)

    items = {i["key"]: i for i in build_channel_metadata(object())["items"]}
    assert items["mcp_tools"]["value"] == 0
    assert items["mcp_servers"]["value"] == 0
    assert items["rounds"]["value"] == 0
    assert items["bloodhound"]["value"] is False


class _StepBudgetHitlModel(_HitlModel):
    def __init__(self):
        super().__init__()
        self.step_budget_resets = 0

    def reset_step_budget(self):
        self.step_budget_resets += 1


def test_step_budget_resets_per_new_request_but_not_for_an_approval_resume():
    model = _StepBudgetHitlModel()
    chat = _HitlDriverChat(model)

    _run(chat.chat(build_chat_request("do risky thing", channel_id=5, request_id=1)))
    assert model.step_budget_resets == 1

    # The approval continues request 1 and keeps its budget.
    approval = build_chat_request("", channel_id=5, request_id=2)
    approval.InputResponse = _input_response_for_context("accept", model._pending_approval_context)
    _run(chat.chat(approval))
    assert model.resumed_with == "approve"
    assert model.step_budget_resets == 1

    # A new operator request starts a fresh budget.
    _run(chat.chat(build_chat_request("next thing", channel_id=5, request_id=3)))
    assert model.step_budget_resets == 2
