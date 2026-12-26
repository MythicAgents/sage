"""Sage checks once whether a Linux callback is a container, before the first raw command a worker runs there.

The check is one read of the callback's mount table as an ordinary Mythic task: a card in Supervised, the same task
without a card in Auto, never in Conversation. Its answer is kept for the operation, so a later request, or another
chat, never asks again.

Everything on the path runs for real except Mythic's transport and the models' choices (`tests/callback_lab.py`): the
native chat request, the graph and all its middleware, preparation, the approval card and its decision, the task sink,
the mount-table admission and the store. Scripted model answers show what the code does with a call, not that a model
would make it.
"""

from __future__ import annotations

import asyncio
import copy
import json

import pytest
from ai.langgraph import mythic_tools
from langchain_core.messages import AIMessage
from tests.callback_lab import (
    ISSUE,
    MOUNT_TABLE,
    OPERATION,
    Chat,
    Lab,
    Reply,
    Turn,
    callback_row,
    card_arguments,
    is_check,
    table_text,
)
from tests.test_hitl_steer_current_intent import _call, _cards, _input_response

CALLBACK = 7


def _handoff(callback: int = CALLBACK, *, command: str = "run", index: int = 1, **changes):
    return _call(
        "transfer_to_Mythic_Operator",
        {
            "handoff_title": "raw step",
            "handoff_instruction": "Run the requested command on the callback.",
            "callback_display_id": callback,
            "targets": ["fixture-linux-host"],
            "expected_result": "The command's output.",
            "allowed_tools": [ISSUE],
            "command": command,
            **changes,
        },
        index,
    )


def _run(path: str, *args: str, callback: int = CALLBACK, index: int = 2):
    return _call(
        ISSUE,
        {
            "command": "run",
            "parameters": {"path": path, "args": list(args), "env": []},
            "callback_display_id": callback,
        },
        index,
    )


def _turn(
    path: str, *args: str, callback: int = CALLBACK, decide=lambda card: "accept", **changes
) -> Turn:
    """One request whose step runs one raw command: the Supervisor's handoff, then the worker's call."""
    return Turn(
        prompt=f"On callback {callback} (fixture-linux-host) run {path} {' '.join(args)}.",
        supervisor=[_handoff(callback, **changes)],
        worker=[_run(path, *args, callback=callback)],
        decide=decide,
    )


def _lab(monkeypatch, table: str = "host_mounted_pod", **changes) -> Lab:
    return Lab(
        monkeypatch, {CALLBACK: callback_row("poseidon", **changes)}, tables={CALLBACK: table}
    )


async def _in_order(
    lab: Lab, *requests: tuple[int, Turn], mode: str = "supervised", **options
) -> list:
    """Send the requests one after another; the number is the chat's channel, so a new number is a new chat."""
    chats: dict[int, Chat] = {}
    results = []
    try:
        for channel, turn in requests:
            chat = chats.setdefault(channel, None) or Chat(
                lab, channel=channel, mode=mode, **options
            )
            chats[channel] = chat
            results.append(await chat.ask(turn))
    finally:
        for chat in chats.values():
            if chat is not None:
                await chat.close()
    return results


def _refuse_check(card):
    return "reject" if is_check(card) else "accept"


READ = {"path": "/bin/cat", "args": [MOUNT_TABLE], "env": []}


def _answer_check(lab: Lab, reply: Reply) -> None:
    """What the callback answers to a read of its mount table; every other command keeps its default output."""
    lab.replies = lambda callback, command, parameters: (
        copy.copy(reply) if MOUNT_TABLE in json.dumps(parameters) else None
    )


def _facts(result, call: int = -1) -> str:
    """The callback's facts line in one model input of a request (by default the last one)."""
    [line] = [
        line
        for line in result.calls[call].text.splitlines()
        if line.startswith(f"Callback {CALLBACK} facts")
    ]
    return line


def _records(chat_tools) -> list[tuple]:
    store, binding = chat_tools._callback_context_binding()
    return [
        (row["kind"], row["task_display_id"], row["actor"])
        for row in store.callback_check_records(binding)
    ]


def _checks(results) -> list[int]:
    return [sum(is_check(card["card"]) for card in result.cards) for result in results]


@pytest.fixture(autouse=True)
def _no_settle_wait(monkeypatch):
    """Mythic's rows are complete as soon as the lab writes them, so nothing has to wait for them to settle."""
    monkeypatch.setattr(mythic_tools, "_TASK_RECORD_SETTLE_SECONDS", 0)


# --- one check per callback, remembered across requests and chats ---------------------------------------------------


def test_three_requests_on_one_unread_callback_read_its_mount_table_once(monkeypatch):
    lab = _lab(monkeypatch)
    results = asyncio.run(
        _in_order(
            lab,
            (1, _turn("/bin/ls", "-la", "/etc")),
            (1, _turn("/bin/cat", "/etc/hostname")),
            (2, _turn("/bin/ls", "-la", "/tmp")),
        )
    )

    assert [sum(task.reads_mount_table for task in result.tasks) for result in results] == [1, 0, 0]
    # The check comes before the first request's own command, and every request's own command ran.
    assert [task.reads_mount_table for task in results[0].tasks] == [True, False]
    assert [task.parameters["args"] for task in lab.own_commands()] == [
        ["-la", "/etc"],
        ["/etc/hostname"],
        ["-la", "/tmp"],
    ]
    assert [sum(is_check(card["card"]) for card in result.cards) for result in results] == [1, 0, 0]


# --- the operator's Reject binds the check alone ---------------------------------------------------------------------


def test_a_rejected_check_leaves_the_steps_own_command_and_is_not_offered_again(monkeypatch):
    lab = _lab(monkeypatch)
    results = asyncio.run(
        _in_order(
            lab,
            (1, _turn("/bin/ls", "-la", "/etc", decide=_refuse_check)),
            (1, _turn("/bin/cat", "/etc/hostname")),
            (2, _turn("/bin/ls", "-la", "/tmp")),
        )
    )

    assert [[is_check(card["card"]) for card in result.cards] for result in results] == [
        [True, False],
        [False],
        [False],
    ]
    assert lab.mount_reads() == []
    assert [task.parameters["args"] for task in lab.own_commands()] == [
        ["-la", "/etc"],
        ["/etc/hostname"],
        ["-la", "/tmp"],
    ]


def test_a_reject_on_the_check_is_kept_with_the_operator_who_decided(monkeypatch):
    lab = _lab(monkeypatch)

    async def scenario():
        chat = Chat(lab)
        try:
            result = await chat.ask(_turn("/bin/ls", "-la", "/etc", decide=_refuse_check))
            return result, _records(chat.tools)
        finally:
            await chat.close()

    result, records = asyncio.run(scenario())
    assert records == [("declined", None, "offline operator")]
    assert _facts(result).endswith("container: unknown (check declined).")
    # The worker that runs the step never sees a denial that is not about its command.
    worker = [call for call in result.calls if call.role == "Mythic_Operator"]
    assert worker and not [
        call for call in worker if "DENIED" in call.text or MOUNT_TABLE in call.text
    ]


def test_a_respond_to_the_check_is_an_instruction_for_the_step_and_is_not_remembered(monkeypatch):
    lab = _lab(monkeypatch)
    steer = "Leave that callback alone for now."

    async def scenario():
        chat = Chat(lab)
        try:
            turn = _turn(
                "/bin/ls",
                "-la",
                "/etc",
                decide=lambda card: ("respond", steer) if is_check(card) else "accept",
            )
            turn.worker[:] = []  # told to leave the callback alone, the worker proposes nothing
            first = await chat.ask(turn)
            return first, _records(chat.tools), await chat.ask(_turn("/bin/cat", "/etc/hostname"))
        finally:
            await chat.close()

    first, records, second = asyncio.run(scenario())
    assert first.tasks == [] and records == []
    assert any(steer in call.text for call in first.calls if call.role == "Mythic_Operator")
    assert [task.reads_mount_table for task in second.tasks] == [True, False]


def test_after_a_respond_the_check_waits_for_the_next_request(monkeypatch):
    """The check is offered once per callback in a request, also when the step goes on to run raw commands there."""
    lab = _lab(monkeypatch)
    turn = _turn(
        "/bin/ls",
        "-la",
        "/etc",
        decide=lambda card: ("respond", "Skip that read.") if is_check(card) else "accept",
    )
    turn.supervisor.append(_handoff(index=11))
    turn.worker += [
        AIMessage(content="Listed /etc."),
        _run("/bin/ls", "-la", "/tmp", index=12),
        AIMessage(content="Done."),
    ]
    same, later = asyncio.run(_in_order(lab, (1, turn), (1, _turn("/bin/cat", "/etc/hostname"))))
    assert [task.parameters["args"] for task in same.tasks] == [["-la", "/etc"], ["-la", "/tmp"]]
    assert [is_check(entry["card"]) for entry in same.cards] == [True, False, False]
    assert [is_check(entry["card"]) for entry in later.cards] == [True, False]


def test_a_models_own_read_of_the_mount_table_keeps_an_ordinary_card(monkeypatch):
    """The check and a model's read of the same file have the same fingerprint. Only Sage's own is a check."""
    lab = _lab(monkeypatch)

    async def scenario():
        chat = Chat(lab)
        try:
            await chat.ask(_turn("/bin/ls", "-la", "/etc", decide=_refuse_check))
            # An ordinary Reject also stops the same command on that callback for the rest of the request.
            twice = _turn(
                "/bin/cat",
                MOUNT_TABLE,
                decide=lambda card: "reject" if is_check(card) else "accept",
            )
            twice.supervisor.append(_handoff(index=5))
            twice.worker += [
                AIMessage(content="The operator rejected the read."),
                _run("/bin/ls", "/etc", index=6),
            ]
            second = await chat.ask(twice)
            after_reject = _records(chat.tools)
            third = await chat.ask(_turn("/bin/cat", MOUNT_TABLE))
            return second, after_reject, third, _records(chat.tools)
        finally:
            await chat.close()

    second, after_reject, third, records = asyncio.run(scenario())
    assert len(second.cards) == 1 and second.tasks == []
    assert after_reject == records == [("declined", None, "offline operator")]
    # Accepted, it is an ordinary task whose table Sage keeps, and it answers the question for good.
    assert len(third.cards) == 1 and [task.reads_mount_table for task in third.tasks] == [True]
    assert "Kubernetes" in _facts(third)


def test_a_check_refused_before_its_card_costs_the_step_nothing(monkeypatch):
    """The refusal is supplied here; what is tested is what Sage does with a check it may not show."""
    lab = _lab(monkeypatch)

    async def scenario():
        chat = Chat(lab)
        real = chat.tools._raw_task_precard_refusal

        async def refusal(prepared):
            return (
                "BLOCKED: not now" if MOUNT_TABLE in json.dumps(prepared) else await real(prepared)
            )

        chat.tools._raw_task_precard_refusal = refusal
        noted: list = []
        monkeypatch.setattr(
            chat.model, "_note_capability_outcome", lambda *args, **kwargs: noted.append(args)
        )
        try:
            return await chat.ask(_turn("/bin/ls", "-la", "/etc")), noted, _records(chat.tools)
        finally:
            await chat.close()

    result, noted, records = asyncio.run(scenario())
    assert [is_check(card["card"]) for card in result.cards] == [False]
    assert [task.parameters["args"] for task in result.tasks] == [["-la", "/etc"]]
    assert noted == [] and records == []
    assert not [call for call in result.calls if "BLOCKED: not now" in call.text]


# --- someone already read the mount table ----------------------------------------------------------------------------


@pytest.mark.parametrize("before", [0, 90], ids=["alone", "after-90-other-mount-tasks"])
def test_a_table_anyone_already_read_is_enough(monkeypatch, before):
    """One scan reads 20 finished tasks, and only a few scans run before a check is decided. A table further on must
    still be found first."""
    lab = _lab(monkeypatch)
    for index in range(before):
        lab.add_earlier_task(
            CALLBACK, {"path": "/bin/mount", "args": ["-l", str(index)], "env": []}, "nothing\n"
        )
    earlier = lab.add_earlier_task(CALLBACK, READ, table_text("host_mounted_pod"))
    [result] = asyncio.run(_in_order(lab, (1, _turn("/bin/ls", "-la", "/etc"))))

    assert lab.mount_reads() == [] and len(lab.own_commands()) == 1 and _checks([result]) == [0]
    assert f"task {earlier.display_id}" in _facts(result)


def test_many_earlier_tasks_do_not_postpone_the_check(monkeypatch):
    """Sage decides only after it has seen every finished task, so it reads on instead of waiting for a later request."""
    lab = _lab(monkeypatch)
    for index in range(90):
        lab.add_earlier_task(
            CALLBACK, {"path": "/bin/mount", "args": ["-l", str(index)], "env": []}, "nothing\n"
        )
    [result] = asyncio.run(_in_order(lab, (1, _turn("/bin/ls", "-la", "/etc"))))
    assert [task.reads_mount_table for task in result.tasks] == [True, False]


@pytest.mark.parametrize(
    "earlier", [{"operation": 2}, {"callback": 8}], ids=["another-operation", "another-callback"]
)
def test_a_table_read_elsewhere_does_not_answer_for_this_callback(monkeypatch, earlier):
    lab = Lab(
        monkeypatch,
        {CALLBACK: callback_row("poseidon"), 8: callback_row("poseidon")},
        tables={CALLBACK: "docker_container"},
    )
    lab.add_earlier_task(
        earlier.get("callback", CALLBACK),
        READ,
        table_text("host_mounted_pod"),
        operation=earlier.get("operation", OPERATION),
    )
    [result] = asyncio.run(_in_order(lab, (1, _turn("/bin/ls", "-la", "/etc"))))
    assert len(lab.mount_reads(CALLBACK)) == 1 and "Docker" in _facts(result)


# --- a check that gives no answer ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reply",
    [
        Reply("/bin/cat: /proc/self/mountinfo: Permission denied\n"),
        Reply("exit status 1", status="error: exit status 1"),
        Reply(""),
    ],
    ids=["not-a-table", "errored-task", "no-output"],
)
def test_an_unreadable_answer_is_remembered_and_never_asked_again(monkeypatch, reply):
    lab = _lab(monkeypatch)
    _answer_check(lab, reply)
    results = asyncio.run(
        _in_order(
            lab, (1, _turn("/bin/ls", "-la", "/etc")), (2, _turn("/bin/cat", "/etc/hostname"))
        )
    )

    [check] = lab.mount_reads()
    assert [task.parameters["args"] for task in lab.own_commands()] == [
        ["-la", "/etc"],
        ["/etc/hostname"],
    ]
    for result in results:
        assert _facts(result).endswith(
            f"container: unknown (could not be read, task {check.display_id})."
        )


def test_a_failed_check_takes_nothing_from_the_steps_own_retries(monkeypatch):
    """Both run the payload's `run`, and the retry caps count failures by command and callback."""
    lab = _lab(monkeypatch)
    lab.replies = lambda callback, command, parameters: Reply(
        "error: exit status 2", status="error: exit status 2"
    )

    async def scenario():
        chat = Chat(lab)
        try:
            await chat.ask(_turn("/bin/ls", "-la", "/missing"))
            return dict(chat.tools._task_failure_counts), dict(chat.tools._request_shape_counts())
        finally:
            await chat.close()

    failures, shapes = asyncio.run(scenario())
    assert [task.reads_mount_table for task in lab.issued] == [True, False]  # both failed
    assert (
        list(failures.values()) == [1]
        and MOUNT_TABLE not in str(failures)
        and "/missing" in str(failures)
    )
    assert list(shapes.values()) == [1]


def test_a_check_mythic_never_accepted_is_not_remembered_and_waits_for_the_next_request(
    monkeypatch,
):
    lab = _lab(monkeypatch)

    def refuse_first_read(callback, command, parameters):
        if MOUNT_TABLE in json.dumps(parameters) and not refused:
            refused.append(parameters)
            raise ConnectionError("Mythic refused the task")
        return None

    refused: list = []
    lab.replies = refuse_first_read
    results = asyncio.run(
        _in_order(
            lab, (1, _turn("/bin/ls", "-la", "/etc")), (1, _turn("/bin/cat", "/etc/hostname"))
        )
    )
    assert len(refused) == 1 and _checks(results) == [1, 1]
    assert _facts(results[0]).endswith("container: unknown (not checked).")
    assert len(lab.mount_reads()) == 1 and "Kubernetes" in _facts(results[1])


def test_a_check_still_running_is_not_issued_twice_and_answers_when_it_finishes(monkeypatch):
    lab = _lab(monkeypatch)
    _answer_check(lab, Reply(table_text("docker_container"), finished=False))

    async def scenario():
        chats = [Chat(lab), Chat(lab, channel=2)]
        try:
            first = await chats[0].ask(_turn("/bin/ls", "-la", "/etc"))
            second = await chats[1].ask(_turn("/bin/cat", "/etc/hostname"))
            [check] = lab.mount_reads()
            check.reply.finished = True
            return first, second, await chats[1].ask(_turn("/bin/ls", "-la", "/tmp")), check
        finally:
            for chat in chats:
                await chat.close()

    first, second, third, check = asyncio.run(scenario())
    assert len(lab.mount_reads()) == 1 and _checks([first, second, third]) == [1, 0, 0]
    # Sage never stacks a second task on one whose result nobody has seen, in the request that deferred it.
    assert first.tasks == [check]
    assert [task.parameters["args"] for task in lab.own_commands()] == [
        ["/etc/hostname"],
        ["-la", "/tmp"],
    ]
    assert _facts(second).endswith(
        f"container: unknown (check still running, task {check.display_id})."
    )
    assert "Docker" in _facts(third)


@pytest.mark.parametrize("refused", ["SageCallbackFacts", "SageCallbackContextTasks"])
def test_no_check_is_decided_on_records_that_could_not_be_read(monkeypatch, refused):
    lab = _lab(monkeypatch)
    lab.failing = {refused}
    [result] = asyncio.run(_in_order(lab, (1, _turn("/bin/ls", "-la", "/etc"))))
    assert lab.mount_reads() == [] and len(lab.own_commands()) == 1 and _checks([result]) == [0]


def test_a_new_integrity_level_gets_its_own_check_only_after_one_that_gave_no_answer(monkeypatch):
    lab = _lab(monkeypatch)
    _answer_check(lab, Reply("Permission denied"))

    async def scenario():
        chat = Chat(lab)
        try:
            await chat.ask(_turn("/bin/ls", "-la", "/etc"))
            lab.callbacks[CALLBACK]["integrity_level"] = 3
            _answer_check(lab, Reply(table_text("host_mounted_pod")))
            await chat.ask(_turn("/bin/cat", "/etc/hostname"))
            lab.callbacks[CALLBACK]["integrity_level"] = 4
            await chat.ask(_turn("/bin/ls", "-la", "/tmp"))
        finally:
            await chat.close()

    asyncio.run(scenario())
    assert len(lab.mount_reads()) == 2 and len(lab.own_commands()) == 3


# --- lanes and steps that never check ----------------------------------------------------------------------------------


def test_conversation_issues_nothing_even_when_the_worker_asks_for_a_command(monkeypatch):
    lab = _lab(monkeypatch)
    [result] = asyncio.run(
        _in_order(lab, (1, _turn("/bin/ls", "-la", "/etc")), mode="conversation")
    )
    assert lab.tasks == [] and result.cards == []


def test_auto_checks_once_without_a_card_before_two_commands_of_one_message(monkeypatch):
    lab = _lab(monkeypatch)
    # Deciding on the check takes a moment, so a second command that did not wait for it would be issued first.
    lab.delays = {"SageCallbackFacts": 0.1}
    both = AIMessage(
        content="",
        tool_calls=[
            {
                "name": ISSUE,
                "id": f"call-{index}",
                "type": "tool_call",
                "args": {
                    "command": "run",
                    "callback_display_id": CALLBACK,
                    "parameters": {"path": "/bin/ls", "args": [path], "env": []},
                },
            }
            for index, path in enumerate(("/etc", "/tmp"))
        ],
    )

    def turn(*worker):
        return Turn(
            "List two directories.",
            supervisor=[_handoff(command="")],
            worker=[*worker, _call("handback_to_supervisor", {"summary": "listed"}, 9)],
        )

    first, second = asyncio.run(
        _in_order(lab, (1, turn(both)), (2, turn(_run("/bin/cat", "/etc/hostname"))), mode="auto")
    )
    assert [task.reads_mount_table for task in first.tasks] == [True, False, False]
    assert sorted(task.parameters["args"] for task in first.tasks[1:]) == [["/etc"], ["/tmp"]]
    assert [task.reads_mount_table for task in second.tasks] == [False]
    assert first.cards == second.cards == []
    # The check shows as its own tool card, which opens and closes like any other.
    states = [
        use["status"]
        for use in _tool_cards(first)
        if MOUNT_TABLE in json.dumps(use) or "sage_check" in json.dumps(use)
    ]
    assert states[0] == "started" and states[-1] == "completed"
    # The two results the worker proposed come back under its own two calls, without the check's.
    results = [
        message for message in first.calls[-2].messages if getattr(message, "tool_call_id", None)
    ]
    assert not [message for message in results if "sage_check" in message.tool_call_id]


def _tool_cards(result) -> list[dict]:
    return [
        emission["metadata"]["tool_use"]
        for emission in result.emissions
        if (emission.get("metadata") or {}).get("special_type") == "tool_use"
    ]


def test_a_step_that_runs_no_raw_command_is_not_checked(monkeypatch):
    lab = _lab(monkeypatch)
    question = Turn(
        "Which tasks ran on callback 7?",
        supervisor=[
            _call(
                "transfer_to_Mythic_Operator",
                {
                    "handoff_title": "read history",
                    "handoff_instruction": "Read the task history of callback 7.",
                    "callback_display_id": CALLBACK,
                    "targets": ["fixture-linux-host"],
                    "expected_result": "The tasks that ran.",
                    "allowed_capabilities": ["control_plane"],
                },
                1,
            )
        ],
    )
    [result] = asyncio.run(_in_order(lab, (1, question)))
    assert lab.tasks == [] and result.cards == []


def test_a_windows_callback_is_never_checked(monkeypatch):
    lab = Lab(monkeypatch, {CALLBACK: callback_row("apollo")})
    turn = Turn(
        "Run whoami on callback 7.",
        supervisor=[_handoff(command="whoami", targets=["fixture-windows-host"])],
        worker=[
            _call(
                ISSUE, {"command": "whoami", "parameters": "", "callback_display_id": CALLBACK}, 2
            )
        ],
    )
    turn.prompt = "On callback 7 (fixture-windows-host) run whoami."
    [result] = asyncio.run(_in_order(lab, (1, turn)))
    assert [task.command for task in lab.issued] == ["whoami"] and _checks([result]) == [0]


def test_without_an_operation_ledger_there_are_facts_but_no_check(monkeypatch):
    lab = _lab(monkeypatch)

    async def scenario():
        chat = Chat(lab)
        monkeypatch.setattr(chat.tools, "_callback_context_binding", lambda: (None, None))
        try:
            return await chat.ask(_turn("/bin/ls", "-la", "/etc"))
        finally:
            await chat.close()

    result = asyncio.run(scenario())
    assert lab.mount_reads() == [] and len(lab.own_commands()) == 1
    assert "system: Linux" in _facts(result) and _facts(result).endswith(
        "container: unknown (not checked)."
    )


# --- the command that reads the file ---------------------------------------------------------------------------------


def _cat_turn() -> Turn:
    """A step whose own command is the payload's `cat`, which takes one unnamed string."""
    return Turn(
        "On callback 7 (fixture-linux-host) read /etc/hostname.",
        supervisor=[_handoff(command="cat")],
        worker=[
            _call(
                ISSUE,
                {"command": "cat", "parameters": "/etc/hostname", "callback_display_id": CALLBACK},
                2,
            )
        ],
    )


def test_the_check_runs_through_the_one_command_that_takes_a_program_and_its_arguments(monkeypatch):
    lab = _lab(monkeypatch)
    [result] = asyncio.run(_in_order(lab, (1, _cat_turn())))
    [check] = lab.mount_reads()
    assert (check.command, check.parameters) == ("run", READ) or (
        check.command,
        check.parameters,
    ) == ("run", {"path": "/bin/cat", "args": [MOUNT_TABLE]})
    assert [task.command for task in lab.own_commands()] == ["cat"]
    assert card_arguments(result.cards[0]["card"])["command"] == "run"


def test_without_that_command_nothing_is_issued_through_a_lookalike(monkeypatch):
    lab = _lab(monkeypatch)
    lab.commands["poseidon"] = [row for row in lab.commands["poseidon"] if row["cmd"] != "run"]
    assert {"cp", "mv", "sudo", "persist_launchd"} <= {
        row["cmd"] for row in lab.commands["poseidon"]
    }
    [result] = asyncio.run(_in_order(lab, (1, _cat_turn())))
    assert [task.command for task in lab.issued] == ["cat"] and _checks([result]) == [0]


# --- a restart while the check's card waits --------------------------------------------------------------------------


def _decided_after_a_restart(monkeypatch, lab: Lab, decision: str, *turns: Turn):
    """The first turn raises a card, Sage restarts, the operator decides, then the other turns follow.

    The new process has its own models and clients on the same database, so it knows the waiting action only from its
    saved step. Returns the card, each later request's tasks and cards, and the recorded check outcomes."""
    from ai import observation_channel
    from ai.langgraph.model import Model
    from sage_chat import service, session
    from sage_chat.headless import HeadlessSageChat, build_chat_request
    from tests.callback_lab import _RoleModel

    channel = 61
    llm = _RoleModel(messages=iter(()))

    class Process(HeadlessSageChat):
        def __init__(self, name: str):
            super().__init__()
            self.models: list = []
            monkeypatch.setattr(observation_channel, "_process_uuid", name)

        async def _construct_model(self, kwargs):
            model = Model(
                **{
                    **kwargs,
                    "model": "gpt-4o-mini",
                    "system_prompt": "offline callback lab",
                    "config": {
                        "configurable": {
                            "api_key": "offline-only",
                            "API_ENDPOINT": "http://127.0.0.1:9/v1",
                        }
                    },
                }
            )
            model._get_base_chat_model = lambda *args, **options: llm
            self.models.append(model)
            return model

        async def _initialize_model(self, model):
            model.mythic_client = lab.tools()
            await model.mythic_client._ensure_engagement_key()
            model._payload_names = []
            model._rebuild_graph()

        async def _ensure_bloodhound_connected(self, **_options):
            return False

        async def stop(self):
            for model in self.models:
                conn = getattr(getattr(model, "memory", None), "conn", None)
                if conn is not None:
                    await conn.close()
            service._CHANNEL_TURN_LOCKS.clear()
            service._VERIFIED_OPERATION_UUIDS.clear()
            await session.remove_session(str(channel))

    def request(prompt: str, number: int, response=None):
        made = build_chat_request(
            prompt,
            channel_id=channel,
            operation_id=OPERATION,
            request_id=number,
            config={"mode": "supervised"},
        )
        if response is not None:
            made.InputResponse = response
        return made

    async def scenario():
        llm.turn = turns[0]
        first = Process("callback-lab-process-1")
        await first.chat(request(turns[0].prompt, 1))
        [card] = _cards(first)
        await first.stop()

        second = Process("callback-lab-process-2")
        after = []
        try:
            for number, turn in enumerate(turns, start=1):
                issued, seen = len(lab.issued), len(_cards(second))
                llm.turn = turn
                # Mythic sends a card's decision in the card's own request.
                await second.chat(
                    request("", number, _input_response(decision, card))
                    if number == 1
                    else request(turn.prompt, number)
                )
                cards = [
                    item
                    for item in _cards(second)[seen:]
                    if item.get("status") not in {"accepted", "rejected"}
                ]
                for item in cards:
                    await second.chat(request("", number, _input_response("accept", item)))
                after.append((lab.issued[issued:], cards))
            return card, after, _records(second.models[-1].mythic_client)
        finally:
            await second.stop()

    return asyncio.run(scenario())


@pytest.mark.parametrize(
    "decision, ran, record", [("accept", [True], "issued"), ("reject", [], "declined")]
)
def test_a_check_decided_after_a_restart_is_still_the_check(monkeypatch, decision, ran, record):
    """A saved step carries the mark that makes its call the check. In that request Sage admits no further guarded
    action, with or without a check; the next request runs the command, and its check is not offered again."""
    lab = _lab(monkeypatch)
    card, after, records = _decided_after_a_restart(
        monkeypatch,
        lab,
        decision,
        _turn("/bin/ls", "-la", "/etc"),
        _turn("/bin/cat", "/etc/hostname"),
    )
    assert is_check(card)
    assert [task.reads_mount_table for task in after[0][0]] == ran
    assert [kind for kind, *_rest in records] == [record]
    assert [task.parameters["args"] for task in after[1][0]] == [["/etc/hostname"]] and len(
        after[1][1]
    ) == 1
