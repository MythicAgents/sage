"""A Mythic operation for tests that drive Sage's chats over several requests and chats on the same callbacks.

``Lab`` is Mythic's side: callbacks, their loaded commands, tasks and output, answered at the Mythic SDK functions Sage
calls. ``Chat`` is one operator chat: the native chat request, the graph with every middleware, the approval card and its
decision, and ``MythicTools`` run for real. Only two things are stand-ins: Mythic's transport and the models' choices
(``Turn``), so a test built on this shows what Sage's code does with a call, never that a model would make it.

Recorded inputs: mount tables from ``callback_mount_tables.json``, callback rows and command schemas from
``callback_rows.json``. Display numbers, task numbers and times around them are synthetic.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ai.langgraph import command_parameter_schema, mythic_tools
from ai.langgraph import model as model_module
from ai.langgraph.mythic_tools import MythicTools
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import Field
from sage_chat.headless import HEADLESS_OPERATION_UUID, build_chat_request
from sage_chat.service import bind_channel_thread_id
from sage_chat.session import drop_channel_session
from tests.goal_lanes import legacy_goal, seed_legacy_goal
from tests.test_hitl_steer_current_intent import _cards, _input_response, _NativeDriverChat

# The suite's shared fixture replaces this read with a stub; the lab answers Mythic's own query instead.
_FETCH_TASK_RECORD = mythic_tools._fetch_task_record

ISSUE = "issue_task_and_waitfor_task_output"
OPERATION = 1
MOUNT_TABLE = "/proc/self/mountinfo"
_FIXTURES = Path(__file__).parent / "fixtures/model_input_boundaries"
TABLES = {
    case["name"]: case
    for case in json.loads((_FIXTURES / "callback_mount_tables.json").read_text())["cases"]
}
CALLBACK_ROWS = json.loads((_FIXTURES / "callback_rows.json").read_text())


def table_text(name: str) -> str:
    """One recorded mount table; ``container_only_pod`` is synthetic: the recorded pod without its /host mounts."""
    if name == "container_only_pod":
        return "".join(
            f"{line}\n"
            for line in table_text("host_mounted_pod").splitlines()
            if " /host" not in line
        )
    case = TABLES[name]
    if "mountinfo" in case:
        return "".join(f"{line}\n" for line in case["mountinfo"])
    return "".join(base64.b64decode(row["response_text"]).decode() for row in case["rows"])


@dataclass
class Reply:
    """What the agent answers to one task: its output, Mythic's final status, and whether the wait sees it finish."""

    text: str = ""
    status: str = "success"
    finished: bool = True


@dataclass
class Task:
    display_id: int
    callback: int
    command: str
    parameters: Any
    reply: Reply
    operation: int = OPERATION
    ours: bool = True

    @property
    def reads_mount_table(self) -> bool:
        return MOUNT_TABLE in json.dumps(self.parameters)

    def row(self) -> dict:
        done = self.reply.finished
        return {
            "id": 5000 + self.display_id,
            "display_id": self.display_id,
            "operation_id": self.operation,
            "completed": done,
            "status": self.reply.status if done else "processing",
            "status_timestamp_processing": "2026-12-22T22:52:44.779049",
            "status_timestamp_processed": "2026-12-22T22:52:49.802524" if done else None,
            "command_name": self.command,
            "command": {"cmd": self.command},
            "callback": {"display_id": self.callback},
            "responses": [{"id": 1}] if done and self.reply.text else [],
        }


class Lab:
    """Mythic for one operation, answering at the SDK functions Sage calls."""

    def __init__(
        self, monkeypatch, callbacks: dict[int, dict], *, tables: dict[int, str] | None = None
    ):
        self.monkeypatch = monkeypatch
        self.callbacks = {
            number: {**copy.deepcopy(row), "display_id": number, "id": 100 + number}
            for number, row in callbacks.items()
        }
        self.commands = {
            name: copy.deepcopy(rows) for name, rows in CALLBACK_ROWS["commands"].items()
        }
        self.tables = dict(tables or {})
        self.replies: Callable[[int, str, Any], Reply | None] = (
            lambda callback, command, parameters: None
        )
        self.tasks: list[Task] = []
        self.queries: list[str] = []
        self.unanswered: list[str] = []
        self.failing: set[str] = set()  # query names Mythic refuses
        self.delays: dict[str, float] = {}  # seconds Mythic takes to answer a query name
        self.on_wait: Callable[[Task], Any] | None = None
        for name in (
            "execute_custom_query",
            "issue_task",
            "waitfor_for_task_output",
            "get_all_task_output_by_id",
            "get_all_active_callbacks",
            "get_command_parameter_options",
        ):
            monkeypatch.setattr(mythic_tools.mythic, name, getattr(self, name))
        monkeypatch.setattr(mythic_tools, "_fetch_task_record", _FETCH_TASK_RECORD)
        monkeypatch.setattr(
            command_parameter_schema,
            "DEFAULT_RESOLVER",
            type(command_parameter_schema.DEFAULT_RESOLVER)(),
        )

    # --- what a test asks ---

    @property
    def issued(self) -> list[Task]:
        return [task for task in self.tasks if task.ours]

    def mount_reads(self, callback: int | None = None) -> list[Task]:
        return [
            task
            for task in self.issued
            if task.reads_mount_table and callback in (None, task.callback)
        ]

    def own_commands(self, callback: int | None = None) -> list[Task]:
        return [
            task
            for task in self.issued
            if not task.reads_mount_table and callback in (None, task.callback)
        ]

    def add_earlier_task(
        self,
        callback: int,
        parameters: Any,
        text: str,
        *,
        command: str = "run",
        status: str = "success",
        operation: int = OPERATION,
    ) -> Task:
        """A task someone else in the operation already ran."""
        task = Task(
            len(self.tasks) + 1,
            callback,
            command,
            parameters,
            Reply(text, status),
            operation,
            ours=False,
        )
        self.tasks.append(task)
        return task

    def tools(self) -> MythicTools:
        """One chat's Mythic client. The credential store is empty; nothing else of the client is replaced."""
        tools = MythicTools(agent_task_id="callback-lab")
        tools.client = object()
        tools.operation_id = OPERATION

        async def no_credentials(now, force=False):
            return []

        tools._fetch_credentials_cached = no_credentials
        return tools

    # --- Mythic's transport ---

    def _task(self, display_id: int) -> Task | None:
        return next((task for task in self.tasks if task.display_id == int(display_id)), None)

    async def issue_task(
        self, mythic=None, command_name="", parameters=None, callback_display_id=0, **_
    ):
        reply = self.replies(callback_display_id, command_name, parameters)
        if reply is None:
            reads = MOUNT_TABLE in json.dumps(parameters)
            reply = Reply(
                table_text(self.tables[callback_display_id])
                if reads
                else f"output of {parameters}\n"
            )
        task = Task(len(self.tasks) + 1, callback_display_id, command_name, parameters, reply)
        self.tasks.append(task)
        return {"display_id": task.display_id, "id": 5000 + task.display_id}

    async def waitfor_for_task_output(self, mythic=None, task_display_id=0, timeout=None, **_):
        task = self._task(task_display_id)
        assert task is not None, f"Sage waited for task {task_display_id}, which it never issued"
        if self.on_wait is not None:
            result = self.on_wait(task)
            if hasattr(result, "__await__"):
                await result
        return task.reply.text.encode() if task.reply.finished else b""

    async def get_all_task_output_by_id(self, mythic=None, task_display_id=0, **_):
        if "output" in self.failing:
            raise ConnectionError("Mythic refused the output read")
        task = self._task(task_display_id)
        if task is None or not task.reply.finished or not task.reply.text:
            return []
        encoded = base64.b64encode(task.reply.text.encode()).decode()
        half = len(encoded) // 8 * 4
        return [
            {
                "id": 900 + index,
                "timestamp": "2026-12-22T22:52:49",
                "response_text": text,
                "task": {**task.row(), "agent_task_id": "fixture"},
            }
            for index, text in enumerate(part for part in (encoded[:half], encoded[half:]) if part)
        ]

    async def get_all_active_callbacks(self, mythic=None, **_):
        return [self._callback_row(number) for number in self.callbacks]

    def _callback_row(self, number: int) -> dict:
        return {
            **copy.deepcopy(self.callbacks[number]),
            "last_checkin": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        }

    async def get_command_parameter_options(
        self, mythic=None, command_name="", payload_type_name="", **_
    ):
        row = next(row for row in self.commands[payload_type_name] if row["cmd"] == command_name)
        groups: dict[str, dict] = (
            {} if row["commandparameters"] else {"Default": {"parameters": []}}
        )
        for parameter in copy.deepcopy(row["commandparameters"]):
            groups.setdefault(parameter["parameter_group_name"], {"parameters": []})[
                "parameters"
            ].append(parameter)
        return groups

    async def execute_custom_query(self, mythic=None, query="", variables=None, **_):
        variables = variables or {}
        name = next(
            (
                name
                for name in (
                    "SageCallbackContextTasks",
                    "SageTaskRecord",
                    "sageStepTaskRecords",
                    "supervisedTaskState",
                    "CallbackLoadedCommandSurface",
                    "SageCallbackFacts",
                    "SageOperationIdentity",
                    "SageOperationById",
                )
                if name in query
            ),
            "",
        )
        if query == mythic_tools._CALLBACK_LIVENESS_QUERY or (not name and "last_checkin" in query):
            name = "liveness"
        self.queries.append(name or query[:80])
        await asyncio.sleep(self.delays.get(name, 0))  # a real read lets other work run
        if name in self.failing:
            raise ConnectionError(f"Mythic refused {name}")
        if (
            name == "SageCallbackContextTasks"
        ):  # the server filters by operation, cursor, completion and "mount"
            rows = [
                task.row()
                for task in self.tasks
                if task.operation == variables["operation_id"]
                and task.reply.finished
                and "mount" in json.dumps(task.parameters)
            ]
            return {
                "task": [row for row in rows if row["id"] > variables["after"]][
                    : variables["limit"]
                ]
            }
        if name == "sageStepTaskRecords":
            return {
                "task": [
                    task.row() for task in self.tasks if task.display_id in variables["display_ids"]
                ]
            }
        if name in {"SageTaskRecord", "supervisedTaskState"}:
            task = self._task(variables["id"])
            return {"task": [task.row()] if task else []}
        if name == "SageOperationIdentity":
            return {
                "whoami": {
                    "status": "success",
                    "current_operation_id": OPERATION,
                    "active": True,
                    "deleted": False,
                },
                "operation": [{"id": OPERATION, "uuid": HEADLESS_OPERATION_UUID}],
            }
        if name == "SageOperationById":
            return {"operation_by_pk": {"id": OPERATION, "name": "Fixture"}}
        if name == "SageCallbackFacts":
            return {"callback": [self._callback_row(number) for number in self.callbacks]}
        if name == "CallbackLoadedCommandSurface":
            number = variables["display_id"]
            if number not in self.callbacks:
                return {"callback": []}
            payload = self.callbacks[number]["payload"]["payloadtype"]["name"]
            return {
                "callback": [
                    {
                        "payload": {"payloadtype": {"name": payload}},
                        "loadedcommands": [
                            {"command": copy.deepcopy(row)} for row in self.commands[payload]
                        ],
                    }
                ]
            }
        if name == "liveness":
            wanted = variables.get("ids") or list(self.callbacks)
            return {
                "callback": [
                    {**self._callback_row(number), "tasks": [], "c2profileparametersinstances": []}
                    for number in wanted
                    if number in self.callbacks
                ]
            }
        self.unanswered.append(query)
        return {}


def callback_row(name: str, **changes) -> dict:
    """A recorded callback row (``poseidon``, ``apollo``); ``changes`` replace fields and are synthetic."""
    return {**copy.deepcopy(CALLBACK_ROWS["callbacks"][name]), **changes}


# --- the operator's side -------------------------------------------------------------------------------------------


@dataclass
class Turn:
    """One operator request: what the Supervisor and the worker answer, in order, and the operator's decisions.

    An answer is a message or a function of the model input. When a role runs out of answers it ends its part in plain
    text. ``decide`` maps a pending card to ``accept``, ``reject``, ``("respond", text)`` or None (leave it waiting)."""

    prompt: str
    supervisor: list = field(default_factory=list)
    worker: list = field(default_factory=list)
    decide: Callable[[dict], Any] = lambda card: "accept"


@dataclass(frozen=True)
class ModelCall:
    role: str
    request: int
    messages: tuple

    @property
    def text(self) -> str:
        return "\n".join(str(message.content) for message in self.messages)


class _RoleModel(GenericFakeChatModel):
    """Answers for the role whose tools the graph bound."""

    calls: list[ModelCall] = Field(default_factory=list)
    turn: Any = None
    request: int = 0

    def bind_tools(self, tools, **kwargs):
        names = [
            getattr(tool, "name", "")
            or (tool.get("function", tool).get("name", "") if isinstance(tool, dict) else "")
            for tool in tools
        ]
        return self.bind(offered=tuple(names))

    def _generate(self, messages, stop=None, run_manager=None, offered=(), **kwargs):
        role = (
            "Supervisor"
            if any(name.startswith("transfer_to_Mythic") for name in offered)
            and "respond_to_user" in offered
            else "Mythic_Operator"
        )
        self.calls.append(ModelCall(role, self.request, tuple(messages)))
        queue = self.turn.supervisor if role == "Supervisor" else self.turn.worker
        answer = (
            queue.pop(0)
            if queue
            else AIMessage(content="Final answer." if role == "Supervisor" else "Done.")
        )
        if callable(answer):
            answer = answer(messages)
        return ChatResult(generations=[ChatGeneration(message=answer)])


class Chat:
    """One operator chat (its own channel, model and client) on the lab's operation."""

    def __init__(
        self,
        lab: Lab,
        *,
        channel: int = 1,
        mode: str = "supervised",
        autonomous_solve: bool = False,
    ):
        self.lab, self.channel, self.mode = lab, channel, mode
        self.model = model_module.Model(
            provider="openai",
            model="gpt-4o-mini",
            system_prompt="offline callback lab",
            config={
                "configurable": {"api_key": "offline-only", "API_ENDPOINT": "http://127.0.0.1:9/v1"}
            },
            task_id=0,
            agent_task_id="callback-lab",
            mode=mode,
            goal=legacy_goal(mode, autonomous_solve),
            operation_id=OPERATION,
            channel_id=channel,
            apitoken_id=0,
        )
        seed_legacy_goal(mode, autonomous_solve, channel_id=channel)
        self.tools = lab.tools()
        self.model.mythic_client = self.tools
        self.model._payload_names = []
        self.model.memory = InMemorySaver()
        self.llm = _RoleModel(messages=iter(()))
        self.model._get_base_chat_model = lambda *args, **kwargs: self.llm
        self.model._native_chat_explicit_hitl = True
        self.model.command_name = "chat"
        if mode == "auto":
            # The bounded controller owns an auto solve and issues its tasks inside its own tools. The worker graph, the
            # other place an auto request can issue a raw task from, is what these tests drive.
            self.model._should_use_controller = lambda *args, **kwargs: False
        self.model._rebuild_graph()
        self.driver = _NativeDriverChat(self.model)
        self.request = 0
        self.message = 0

    def _request(self, prompt: str):
        self.message += 1
        return build_chat_request(
            prompt,
            channel_id=self.channel,
            operation_id=OPERATION,
            request_id=self.message,
            config={"mode": self.mode},
        )

    def _pending(self, seen: int) -> list[dict]:
        return [
            card
            for card in _cards(self.driver)[seen:]
            if card.get("status") not in {"accepted", "rejected", "responded"}
        ]

    async def begin(self, turn: Turn) -> None:
        """Send one request and let Sage work until it ends or shows a card."""
        self.request += 1
        self.llm.turn, self.llm.request = turn, self.request
        await self.tools._ensure_engagement_key()  # what the client's login does in a deployment
        self._seen = len(_cards(self.driver))
        first = self._request(turn.prompt)
        bind_channel_thread_id(first, self.model)
        await self.driver.chat(first)

    def pending(self) -> dict | None:
        """The card this request is waiting on. Each card is returned once."""
        cards = self._pending(self._seen)
        self._seen = len(_cards(self.driver))
        return cards[-1] if cards else None

    async def answer(self, card: dict, action: str, text: str = "") -> None:
        """Give the operator's decision on a card and let Sage go on."""
        answer = self._request("")
        answer.InputResponse = _input_response(action, card, response=text)
        await self.driver.chat(answer)

    async def ask(self, turn: Turn) -> SimpleNamespace:
        """Send one request and decide every card it raises. Returns what this request showed and did."""
        emitted, called = len(self.driver.emissions), len(self.llm.calls)
        issued = len(self.lab.tasks)
        await self.begin(turn)
        cards: list[dict] = []
        for _ in range(12):
            card = self.pending()
            if card is None:
                break
            decision = turn.decide(card)
            cards.append({"card": card, "decision": decision})
            if decision is None:
                break
            action, text = decision if isinstance(decision, tuple) else (decision, "")
            await self.answer(card, action, text)
        return SimpleNamespace(
            cards=cards,
            tasks=self.lab.tasks[issued:],
            calls=self.llm.calls[called:],
            emissions=self.driver.emissions[emitted:],
        )

    async def close(self) -> None:
        await drop_channel_session(
            build_chat_request("", channel_id=self.channel, operation_id=OPERATION)
        )


def card_arguments(card: dict) -> dict:
    return card["data"]["arguments"]


def is_check(card: dict) -> bool:
    return MOUNT_TABLE in json.dumps(card_arguments(card).get("parameters"))
