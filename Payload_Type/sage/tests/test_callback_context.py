"""Callback filesystem context: which root a path on a callback names (container root or a mounted tree).

The mount table is the recorded Mythic `response` rows of `run /bin/cat /proc/self/mountinfo` on a Poseidon callback in
a host-mounted Kubernetes pod (tests/fixtures/model_input_boundaries/callback_mount_tables.json). The two Mythic SDK
reads on the boundary (the task query and the task-output read) are stubbed with those rows; the decoder, identity
checks, parser, store, view, card and slash command run for real. Task, callback and operation numbers around the
recorded rows are synthetic, as is the container-only table derived from the recorded one by dropping its host mounts.
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ai.langgraph import callback_context  # noqa: E402
from ai.langgraph import mythic_tools  # noqa: E402
from ai.langgraph import model as model_module  # noqa: E402
from sage_chat import hitl, slash  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures/model_input_boundaries/callback_mount_tables.json"
RECORDED = json.loads(FIXTURE.read_text())["cases"][0]
RECORDED_TEXT = "".join(base64.b64decode(row["response_text"]).decode() for row in RECORDED["rows"])
OPERATION = 1
CALLBACK = 3


def _container_only_rows() -> list[dict]:
    """Synthetic: the recorded table without its /host mounts (the container-only layout's shape)."""
    lines = [line for line in RECORDED_TEXT.splitlines() if " /host" not in line]
    return [{"response_text": base64.b64encode(("\n".join(lines) + "\n").encode()).decode()}]


def _task(display_id, *, task_id, callback=CALLBACK, operation=OPERATION, status="success"):
    return {"id": task_id, "display_id": display_id, "operation_id": operation, "completed": True, "status": status,
            "status_timestamp_processing": "2026-12-16T03:00:00", "status_timestamp_processed": "2026-12-16T03:00:01",
            "callback": {"display_id": callback}}


def _outputs(display_id, rows, *, callback=CALLBACK, operation=OPERATION):
    return [{"id": 900 + index, "timestamp": "2026-12-16T03:00:01", "response_text": row["response_text"],
             "task": {"id": display_id + 1000, "operation_id": operation, "display_id": display_id, "status": "success",
                      "completed": True, "callback": {"display_id": callback}}}
            for index, row in enumerate(rows)]


class _MythicReads:
    """The two Mythic GraphQL reads on the boundary, answering from recorded rows."""

    def __init__(self, tasks, outputs):
        self.tasks = tasks
        self.outputs = outputs
        self.queries: list[dict] = []

    async def execute_custom_query(self, mythic=None, query="", variables=None, **_):
        variables = variables or {}
        self.queries.append(variables)
        if "SageCallbackContextTasks" in query:
            # Mythic filters by operation server-side; the stub does not, so admission's own check is exercised.
            rows = [task for task in self.tasks if task["id"] > variables["after"]]
            return {"task": sorted(rows, key=lambda task: task["id"])[: variables["limit"]]}
        raise AssertionError(f"unexpected query {query[:60]}")

    async def get_all_task_output_by_id(self, mythic=None, task_display_id=None, **_):
        return json.loads(json.dumps(self.outputs.get(task_display_id, [])))


def _tools(monkeypatch, reads: _MythicReads | None = None, *, namespace="callback-context"):
    monkeypatch.setattr(mythic_tools, "SAGE_ENGAGEMENT_ID", namespace)
    tools = mythic_tools.MythicTools(agent_task_id=namespace)
    tools._require_ledger_binding()
    if reads is not None:
        tools.client = object()
        tools.operation_id = OPERATION
        monkeypatch.setattr(mythic_tools.mythic, "execute_custom_query", reads.execute_custom_query)
        monkeypatch.setattr(mythic_tools.mythic, "get_all_task_output_by_id", reads.get_all_task_output_by_id)
    return tools


def _scan(tools):
    asyncio.run(tools._refresh_callback_context())
    return {context.callback_display_id: context for context in tools._callback_contexts()}


# --- admission from Mythic task output -------------------------------------------------------------------------------


def test_recorded_mount_table_records_the_host_mount_with_its_task(monkeypatch):
    reads = _MythicReads([_task(47, task_id=5047)], {47: _outputs(47, RECORDED["rows"])})
    contexts = _scan(_tools(monkeypatch, reads))

    context = contexts[CALLBACK]
    assert context.task_display_id == 47
    roots = [tree["mount_point"] for tree in context.trees if tree["filesystem_root"]]
    assert roots == RECORDED["expect"]["mounted_roots"]
    assert context.layout["pod"] is RECORDED["expect"]["pod"]
    assert context.layout["container_root"]["fstype"] == RECORDED["expect"]["container_root_fstype"]
    assert callback_context.classify_path("/host/etc/hostname", context).scope == callback_context.SCOPE_MOUNTED
    assert callback_context.classify_path("/etc/os-release", context).scope == callback_context.SCOPE_CONTAINER


@pytest.mark.parametrize("case", ["other_callback_output", "other_operation_output", "other_operation_task",
                                  "failed_task", "not_a_mount_table"])
def test_output_that_cannot_set_this_callbacks_layout_is_not_admitted(monkeypatch, case):
    task = _task(47, task_id=5047, status="error" if case == "failed_task" else "success",
                 operation=OPERATION if case != "other_operation_task" else 2)
    rows = RECORDED["rows"] if case != "not_a_mount_table" else [
        {"response_text": base64.b64encode(b"uid=0(root) gid=0(root)\n").decode()}]
    outputs = _outputs(47, rows, callback=4 if case == "other_callback_output" else CALLBACK,
                       operation=2 if case == "other_operation_output" else OPERATION)
    reads = _MythicReads([task], {47: outputs})
    assert _scan(_tools(monkeypatch, reads)) == {}


def test_an_older_task_never_replaces_a_newer_layout(monkeypatch):
    reads = _MythicReads([_task(50, task_id=5050)], {50: _outputs(50, _container_only_rows())})
    tools = _tools(monkeypatch, reads)
    assert not _scan(tools)[CALLBACK].trees or not any(t["filesystem_root"] for t in _scan(tools)[CALLBACK].trees)
    # A task with a lower number, read later (its global id is higher), is not admitted over task 50.
    reads.tasks.append(_task(47, task_id=5060))
    reads.outputs[47] = _outputs(47, RECORDED["rows"])
    context = _scan(tools)[CALLBACK]
    assert context.task_display_id == 50
    assert not any(tree["filesystem_root"] for tree in context.trees)


def test_the_scan_is_incremental_and_bounded(monkeypatch):
    reads = _MythicReads([_task(47, task_id=5047)], {47: _outputs(47, RECORDED["rows"])})
    tools = _tools(monkeypatch, reads)
    _scan(tools)
    _scan(tools)
    assert [query["after"] for query in reads.queries] == [0, 5047]
    assert all(query["limit"] == mythic_tools._CALLBACK_CONTEXT_SCAN_LIMIT for query in reads.queries)


def test_a_failed_scan_keeps_the_stored_context_and_says_so(monkeypatch):
    reads = _MythicReads([_task(47, task_id=5047)], {47: _outputs(47, RECORDED["rows"])})
    tools = _tools(monkeypatch, reads)
    _scan(tools)

    async def broken(*_a, **_k):
        raise ConnectionError("mythic down")
    monkeypatch.setattr(mythic_tools.mythic, "execute_custom_query", broken)
    assert _scan(tools)[CALLBACK].task_display_id == 47
    assert "latest scan for new mount tables failed" in tools._callback_context_view()


# --- classification --------------------------------------------------------------------------------------------------


def _recorded_context(**label) -> callback_context.CallbackContext:
    layout = callback_context.layout_from_mounts(callback_context.parse_mountinfo(RECORDED_TEXT))
    return callback_context.CallbackContext(CALLBACK, layout=layout, task_display_id=47, **label)


@pytest.mark.parametrize("path, scope, mount_point", [
    ("/host/etc/sage-marker", "mounted", "/host"),
    ("/host//etc/./sage-marker", "mounted", "/host"),
    ("/etc/sage-marker", "container", "/"),
    ("/host/../etc/sage-marker", "container", "/"),
    ("/hostile/etc/x", "container", "/"),
])
def test_paths_name_the_root_they_belong_to(path, scope, mount_point):
    result = callback_context.classify_path(path, _recorded_context())
    assert (result.scope, result.mount_point) == (scope, mount_point)


def test_a_mounted_root_is_not_called_the_host_until_an_operator_says_so():
    unlabelled = callback_context.classify_path("/host/etc/x", _recorded_context()).text
    labelled = callback_context.classify_path(
        "/host/etc/x", _recorded_context(label_mount_point="/host", label_actor="alice")).text
    assert "host identity unconfirmed" in unlabelled and "Mythic task 47" in unlabelled
    assert "host root per operator label (alice)" in labelled and "Mythic task 47" in labelled


def test_unknown_layout_stays_unknown_and_a_label_alone_is_marked_as_one():
    bare = callback_context.CallbackContext(CALLBACK)
    assert callback_context.classify_path("/etc/x", bare).scope == callback_context.SCOPE_UNKNOWN
    labelled = callback_context.CallbackContext(CALLBACK, label_mount_point="/node", label_actor="bob")
    result = callback_context.classify_path("/node/etc/x", labelled)
    assert result.scope == callback_context.SCOPE_MOUNTED and "operator label (bob)" in result.text
    assert callback_context.classify_path("/etc/x", labelled).scope == callback_context.SCOPE_UNKNOWN


@pytest.mark.parametrize("parameters, paths, unclassified", [
    ("/host/etc/x", ["/host/etc/x"], []),
    ('{"path": "/bin/cat", "args": ["/host/etc/x"]}', ["/bin/cat", "/host/etc/x"], []),
    ({"path": "/bin/cat", "args": ["/host/etc/x"], "env": []}, ["/bin/cat", "/host/etc/x"], []),
    ("cat /host/etc/x | head", [], ["cat /host/etc/x | head"]),
    ("-path /etc/issue", [], ["-path /etc/issue"]),
    ("whoami", [], []),
    ("", [], []),
])
def test_path_values_take_only_whole_absolute_paths(parameters, paths, unclassified):
    assert callback_context.path_values(parameters) == (paths, unclassified)


def test_parse_mountinfo_rejects_partial_or_foreign_tables():
    assert callback_context.parse_mountinfo(RECORDED_TEXT) is not None
    lines = RECORDED_TEXT.splitlines()
    assert callback_context.parse_mountinfo("\n".join(line for line in lines if " / / " not in line)) is None
    assert callback_context.parse_mountinfo(RECORDED_TEXT + "\nFilesystem 1K-blocks Used\n") is None
    assert callback_context.parse_mountinfo("overlay / overlay rw,relatime 0 0\n") is None
    escaped = "1 0 8:1 / / rw - ext4 /dev/sda1 rw\n2 1 8:1 / /mnt/with\\040space rw - ext4 /dev/sdb1 rw\n"
    assert callback_context.parse_mountinfo(escaped)[1].mount_point == "/mnt/with space"


# --- the model's view and the approval card --------------------------------------------------------------------------


def _seed(monkeypatch, rows=None):
    reads = _MythicReads([_task(47, task_id=5047)], {47: _outputs(47, rows or RECORDED["rows"])})
    tools = _tools(monkeypatch, reads)
    _scan(tools)
    tools.client = None  # the graph below reads the store only
    return tools


def test_every_model_call_sees_the_callback_context(monkeypatch):
    from tests.test_engagement_ledger_phase5_fresh_awareness import _build_model, _run, _text

    tools = _seed(monkeypatch)
    model, fake = _build_model(tools, [AIMessage(content="noted")])
    _run(model, "Which root is /etc on callback 3? Do not execute anything.", mode="conversation")
    first = _text(fake.calls[0])
    assert callback_context.SECTION_HEADER in first
    assert "mounted filesystem root at /host (/dev/vda1, ext4, read-only); host identity unconfirmed; " \
           "Mythic task 47" in first
    assert "service-account token is normally /var/run/secrets/kubernetes.io/serviceaccount/token" in first


def test_no_context_leaves_the_view_unchanged(monkeypatch):
    from tests.test_engagement_ledger_phase5_fresh_awareness import _build_model, _run, _text

    tools = _tools(monkeypatch)
    model, fake = _build_model(tools, [AIMessage(content="noted")])
    _run(model, "Summarize. Do not execute anything.", mode="conversation")
    assert callback_context.SECTION_HEADER not in _text(fake.calls[0])


def test_the_view_middleware_refreshes_before_every_role_builds_its_view():
    order: list[str] = []

    class _Model:
        async def _refresh_catalog_footholds(self):
            order.append("footholds")

        async def _refresh_callback_context(self):
            order.append("callback-context")

        def _engagement_ledger_view_for_call(self, agent_name, request):
            order.append("view")
            return "[view]", 1

    class _Request:
        messages: list = []

        def override(self, **_):
            return self

    async def handler(_request):
        order.append("model")

    for role in ("Supervisor", "Mythic_Operator"):
        order.clear()
        middleware = model_module._EngagementLedgerViewMiddleware(_Model(), agent_name=role)
        asyncio.run(middleware.awrap_model_call(_Request(), handler))
        assert order[-3:] == ["callback-context", "view", "model"], role


def _issue(parameters, callback=CALLBACK):
    return {"name": "issue_task_and_waitfor_task_output", "id": "call-1",
            "args": {"command": "run", "parameters": parameters, "callback_display_id": callback}}


def test_the_card_labels_each_path_and_survives_the_echo_check(monkeypatch):
    from tests.test_engagement_ledger_phase5_fresh_awareness import _build_model

    tools = _seed(monkeypatch)
    model, _fake = _build_model(tools, [])
    actions = [_issue({"path": "/bin/cat", "args": ["/host/etc/sage-marker", "/etc/sage-marker"]})]
    context = model._hitl_decision_context(actions)
    assert "Path scope on callback 3" in context
    assert "/host/etc/sage-marker — mounted filesystem root at /host" in context
    assert "/etc/sage-marker — container's own root (overlay)" in context
    card = hitl.build_approval_request(actions, decision_context=context)
    assert "/host/etc/sage-marker — mounted filesystem root at /host" in card["description"]


def test_cards_for_callbacks_without_context_are_unchanged(monkeypatch):
    from tests.test_engagement_ledger_phase5_fresh_awareness import _build_model

    tools = _seed(monkeypatch)
    model, _fake = _build_model(tools, [])
    other = [_issue("C:\\Windows\\System32\\drivers\\etc\\hosts", callback=9)]
    without = model._hitl_decision_context(other)
    assert "Path scope" not in without
    monkeypatch.setattr(type(model), "_issue_task_card_path_scope", lambda self, args: "")
    assert model._hitl_decision_context(other) == without


# --- the operator's label --------------------------------------------------------------------------------------------


def _request(operator_id=7, username="alice"):
    return SimpleNamespace(OperatorID=operator_id, OperatorUsername=username, OperationID=OPERATION, ChannelID=1,
                           RequestID=11, RequestMessageID=12, APITokenID=0)


def _slash(monkeypatch, tools, arg, *, request=None, role_rows=None, role_error=None):
    async def resolve(_model, _request):
        return tools

    async def role_query(_client, query, variables):
        assert "SageCallbackRootRole" in query
        if role_error:
            raise role_error
        return role_rows

    monkeypatch.setattr(slash, "_resolve_chat_ledger", resolve)
    monkeypatch.setattr(slash.mythic, "execute_custom_query", role_query)
    tools.client = object()
    return asyncio.run(slash._handle_callback_root(None, request or _request(), arg))


OPERATOR_ROLE = {"operator": [{"id": 7, "admin": False}], "operatoroperation": [{"view_mode": "operator"}]}


@pytest.mark.parametrize("request_kwargs, rows, error, expect", [
    ({"operator_id": 0}, OPERATOR_ROLE, None, "carries no Mythic operator"),
    ({}, {"operator": [{"id": 7, "admin": False}], "operatoroperation": [{"view_mode": "spectator"}]}, None,
     "(spectator) cannot change"),
    ({}, {"operator": [{"id": 7, "admin": False}], "operatoroperation": []}, None, "not a member"),
    ({}, None, ConnectionError("down"), "could not be read"),
])
def test_label_refusals(monkeypatch, request_kwargs, rows, error, expect):
    tools = _seed(monkeypatch)
    reply = _slash(monkeypatch, tools, "3 /host", request=_request(**request_kwargs), role_rows=rows, role_error=error)
    assert reply.startswith("⛔ Not changed") and expect in reply
    assert not tools._callback_context_for(CALLBACK).label_mount_point


@pytest.mark.parametrize("rows", [
    OPERATOR_ROLE,
    {"operator": [{"id": 7, "admin": False}], "operatoroperation": [{"view_mode": "lead"}]},
    {"operator": [{"id": 7, "admin": True}], "operatoroperation": []},
])
def test_operators_leads_and_admins_can_label_and_clearing_keeps_the_mount(monkeypatch, rows):
    tools = _seed(monkeypatch)
    reply = _slash(monkeypatch, tools, "3 /host/", role_rows=rows)
    assert "Labelled `/host` as callback 3's host root, set by alice" in reply
    context = tools._callback_context_for(CALLBACK)
    assert context.label_mount_point == "/host" and context.label_actor == "alice"
    assert "host root per operator label (alice)" in callback_context.render_section([context])

    reply = _slash(monkeypatch, tools, "3 clear", role_rows=rows)
    assert "Cleared the host-root label on callback 3" in reply
    context = tools._callback_context_for(CALLBACK)
    assert not context.label_mount_point
    assert context.task_display_id == 47 and any(tree["mount_point"] == "/host" for tree in context.trees)


def test_show_and_usage_need_no_role(monkeypatch):
    tools = _seed(monkeypatch)
    shown = _slash(monkeypatch, tools, "", role_error=AssertionError("role read on show"))
    assert "| 3 | Mythic task 47 | `/host` | — |" in shown
    assert "Usage: `/callback-root`" in _slash(monkeypatch, tools, "3", role_error=AssertionError("no role read"))
    assert "one absolute path" in _slash(monkeypatch, tools, "3 host", role_error=AssertionError("no role read"))


def test_the_store_keeps_only_newer_mount_tables_and_real_label_changes(monkeypatch):
    tools = _tools(monkeypatch)
    store, binding = tools._callback_context_binding()
    assert store.record_callback_context(binding, CALLBACK, kind="mount_table", task_display_id=50, payload={})
    assert store.record_callback_context(binding, CALLBACK, kind="mount_table", task_display_id=47, payload={}) is None
    assert store.record_callback_context(binding, CALLBACK, kind="mount_table", task_display_id=50, payload={}) is None
    assert store.record_callback_context(binding, CALLBACK, kind="label_cleared") is None
    assert store.record_callback_context(binding, CALLBACK, kind="label", payload={"mount_point": "/host"})
    assert store.record_callback_context(binding, CALLBACK, kind="label", payload={"mount_point": "/host"}) is None
    with pytest.raises(ValueError):
        store.record_callback_context(binding, CALLBACK, kind="label", task_display_id=47)


def test_container_tradecraft_docs_are_payload_agnostic_and_retrievable():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai" / "langgraph"))
    import ttp_library

    slugs = ["container-foothold-awareness", "container-kubernetes-service-account",
             "container-host-filesystem-reach"]
    for slug in slugs:
        frontmatter, body = ttp_library.load_ttp(slug)
        assert frontmatter is not None, f"{slug} did not parse"
        # Payload-agnostic: no payload type is named as the one to use (mentions-as-examples are allowed).
        assert "poseidon" not in [tag.lower() for tag in frontmatter.get("tradecraft_tags", [])]
        assert frontmatter.get("binary_type") == "none"
        assert "binary_download" not in frontmatter  # no pinned tool to download
    # A generic container goal that names no payload reaches the awareness and host-reach docs.
    for goal in ["container foothold mounted host path /host versus /etc",
                 "reach the node filesystem mounted in the container",
                 "kubernetes pod service account token and api"]:
        top = [slug for slug, _ in ttp_library.match_goal(goal, limit=1)]
        assert top and top[0] in slugs, (goal, top)
