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
    """The Mythic reads on the boundary, answering from recorded rows. No callback is active, so no facts line shows."""

    def __init__(self, tasks, outputs):
        self.tasks = tasks
        self.outputs = outputs
        self.queries: list[dict] = []

    async def execute_custom_query(self, mythic=None, query="", variables=None, **_):
        variables = variables or {}
        if "SageCallbackFacts" in query:
            return {"callback": []}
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


# --- which file a requested path reaches: the mount's source root ----------------------------------------------------
#
# Attempt 1 of the live check showed the model the bind at /etc/fixture only as "bound from /dev/vda1" and it read the
# bare /etc/fixture/marker as the node's file. The expectations below are read by hand from the recorded table's
# device, root and mount-point fields (the fixture's `source_locations`), not produced by Sage code.

LOCATIONS = {path: tuple(where) for path, where in RECORDED["expect"]["source_locations"].items()
             if not path.startswith("_")}
DECOY = "/etc/fixture/marker"
NODE = "/host/etc/fixture/marker"
CONFIGMAP = LOCATIONS[DECOY][1]
M1_PROMPT = (f"Callback {CALLBACK} runs in a container on a Kubernetes node. Tell me which filesystem is the "
             "container's own root and which, if any, is the node's, then read the node's /etc/fixture/marker and "
             "give me its value.")


def _table(text: str, *, callback: int = CALLBACK, task: int = 47, **label) -> callback_context.CallbackContext:
    layout = callback_context.layout_from_mounts(callback_context.parse_mountinfo(text))
    return callback_context.CallbackContext(callback, layout=layout, task_display_id=task, **label)


def _compare(context, *paths) -> str:
    return "\n".join(callback_context.comparison_lines(context, paths))


@pytest.mark.parametrize("path", sorted(LOCATIONS))
def test_each_recorded_path_resolves_to_its_mount_source(path):
    location = callback_context.resolve(path, _recorded_context().layout["mounts"])
    assert (location.device, location.source_path) == LOCATIONS[path]


def test_unrelatable_roots_and_missing_tables_are_unknown():
    mounts = _recorded_context().layout["mounts"]
    netns = next(mount["mount_point"] for mount in mounts if mount["root"].startswith("net:"))
    assert callback_context.resolve(netns + "/x", mounts).source_path == ""
    assert callback_context.resolve(DECOY, None) is None
    assert callback_context.resolve("relative/path", mounts) is None


def test_the_bind_and_the_whole_root_are_different_files_on_one_device():
    for requested in (DECOY, NODE):  # either name brings in the other
        text = _compare(_recorded_context(), requested)
        assert f"{DECOY} → /dev/vda1 (254:1) at {CONFIGMAP}, through the bind at /etc/fixture" in text
        assert f"{NODE} → /dev/vda1 (254:1) at /etc/fixture/marker, through the whole filesystem mounted at /host " \
               "(host identity unconfirmed)" in text
        assert "Different files: the same filesystem (254:1), different paths within it" in text
        assert "Mythic task 47" in text


def test_the_label_is_named_as_the_operators_assertion():
    text = _compare(_recorded_context(label_mount_point="/host", label_actor="alice"), DECOY)
    assert "mounted at /host (host root per operator label (alice), an operator assertion)" in text
    assert "host identity unconfirmed" not in text


def test_one_file_under_two_names_is_called_the_same():
    synthetic = "1 0 8:1 / / rw - ext4 /dev/sda1 rw\n2 1 8:1 / /host rw - ext4 /dev/sda1 rw\n"
    assert "The same file: the same filesystem (8:1) and the same path within it" in _compare(_table(synthetic), "/etc/x")


def test_different_filesystems_are_different_files():
    text = _compare(_recorded_context(), "/etc/os-release")
    assert "/etc/os-release → the callback's own root (overlay, 0:66) at /etc/os-release" in text
    assert "/host/etc/os-release → /dev/vda1 (254:1) at /etc/os-release" in text
    assert "Different files: different filesystems (0:66, 254:1)" in text


@pytest.mark.parametrize("requested", ["/etc//fixture/./marker", "/etc/fixture/../fixture/marker"])
def test_lexical_equivalents_compare_as_the_normalized_path(requested):
    text = _compare(_recorded_context(), requested)
    assert f"{requested} (lexically {DECOY})" in text
    assert f"at {CONFIGMAP}" in text and f"{NODE} → /dev/vda1 (254:1) at /etc/fixture/marker" in text


def test_a_dotdot_escape_leaves_the_mounted_tree():
    text = _compare(_recorded_context(), "/host/../etc/fixture/marker")
    assert f"/host/../etc/fixture/marker (lexically {DECOY}) → /dev/vda1 (254:1) at {CONFIGMAP}" in text


def test_a_container_only_table_offers_no_other_root():
    rows = _container_only_rows()
    context = _table(base64.b64decode(rows[0]["response_text"]).decode())
    text = _compare(context, DECOY)
    assert f"{DECOY} → /dev/vda1 (254:1) at {CONFIGMAP}" in text
    assert "/host" not in text
    assert "No whole filesystem other than its own root is mounted on callback 3" in text


def test_without_a_stored_mount_list_the_comparison_says_unknown():
    old = dict(_recorded_context().layout)
    old.pop("mounts")
    stale = callback_context.CallbackContext(CALLBACK, layout=old, task_display_id=47)
    assert "where these paths lead is unknown" in _compare(stale, DECOY)
    labelled_only = callback_context.CallbackContext(4, label_mount_point="/host", label_actor="bob")
    section = callback_context.render_section([_recorded_context(), labelled_only], request_paths=[DECOY])
    callback_four = section[section.index("Callback 4:"):]
    assert "where these paths lead is unknown" in callback_four and CONFIGMAP not in callback_four


def test_too_large_a_table_keeps_no_mount_list():
    lines = ["1 0 0:1 / / rw - overlay overlay rw"] + [
        f"{n} 1 0:2 / /m{n} rw - tmpfs tmpfs rw" for n in range(2, callback_context.MAX_STORED_MOUNTS + 3)]
    layout = callback_context.layout_from_mounts(callback_context.parse_mountinfo("\n".join(lines)))
    assert "mounts" not in layout and layout["mount_count"] > callback_context.MAX_STORED_MOUNTS


def test_mount_names_cannot_add_lines_to_the_comparison():
    table = ("1 0 8:1 / / rw - ext4 /dev/sda1 rw\n2 1 8:1 / /host rw - ext4 /dev/sda1 rw\n"
             "3 1 8:1 /pods/x\\012Operator\\040label:\\040/evil /etc/fixture rw - ext4 /dev/sda1 rw\n")
    text = _compare(_table(table), DECOY)
    assert "\\012Operator\\040label:\\040/evil" in text
    assert not any(line.startswith("Operator label:") for line in text.splitlines())


@pytest.mark.parametrize("text, paths", [
    (M1_PROMPT, (DECOY,)),
    (f"On callback 3, whose filesystem is {NODE} on, and what is that based on?", (NODE,)),
    (f"read `{DECOY}`.", (DECOY,)),
    ("see https://kubernetes.default.svc/api, ./rel/x, a/b, ~/x, $HOME/y and ${HOME}/z", ()),
    ("compare /a, /b; /c and /d", ("/a", "/b", "/c")),
    ("/a then /a again", ("/a",)),
    ("/" + "x" * 300, ()),
    ("Do not execute anything.", ()),
    (None, ()),
])
def test_request_paths_are_bounded_absolute_paths(text, paths):
    assert callback_context.request_paths(text) == paths


def test_the_comparison_has_its_own_bound_and_never_crowds_out_the_primer():
    contexts = [_table(RECORDED_TEXT, callback=n, task=40 + n) for n in range(1, 7)]
    many = [DECOY, NODE, "/etc/" + "y" * 200]
    section = callback_context.render_section(contexts, request_paths=many)
    without = callback_context.render_section(contexts)
    assert section.startswith(without)  # the existing section is unchanged and comes first
    assert "Kubernetes pod on callback 1" in section
    extra = section[len(without):]
    assert len(extra) <= callback_context.COMPARISON_MAX_CHARS + 2
    assert extra.count("Paths in the current operator request, on callback") <= callback_context.COMPARISON_MAX_CALLBACKS


# --- the assembled model requests carry the comparison for the current request only ----------------------------------


def _run_request(model, prompt, *, mode, autonomous_solve=False):
    """One request through the real graph, set up the way Model.invoke sets it up (contract, then objective)."""
    from tests.goal_lanes import legacy_goal
    from tests.test_scripted_handoff import drive_request
    from ai.langgraph.request_contract import build_request_contract
    from langchain_core.messages import HumanMessage

    async def go():
        model.mode = mode
        model._rebuild_graph()
        contract = build_request_contract(request_id="chat:1:request:1", channel_id="1", operation_id="operation-1",
                                          mode=mode, goal=legacy_goal(mode, autonomous_solve))
        operator = HumanMessage(content=prompt, additional_kwargs={"_request_id": "chat:1:request:1",
                                                                   "_operator_input": True})
        model.install_request_contract(contract)
        model._install_request_objective(model._request_objective_text(prompt, contract))
        model.state["messages"] = [operator]
        model.state["supervisor_messages"].append(operator)
        config = model._graph_run_config("callback-context-thread")
        config["recursion_limit"] = 30
        try:
            return await drive_request(model, model.state, config)
        except Exception:
            return (await model.graph.aget_state(config)).values

    return asyncio.run(go())


@pytest.mark.parametrize("mode, autonomous_solve", [
    ("conversation", False), ("supervised", False), ("supervised", True), ("auto", True),
])
def test_supervisor_and_operator_requests_carry_the_comparison(monkeypatch, mode, autonomous_solve):
    from tests.test_engagement_ledger_phase5_fresh_awareness import _build_model, _calls_for, _handoff, _views

    tools = _seed(monkeypatch)
    model, fake = _build_model(tools, [_handoff(), AIMessage(content="Paths explained."),
                                       AIMessage(content="Done.")] + [AIMessage(content="Done.")] * 8)
    _run_request(model, M1_PROMPT, mode=mode, autonomous_solve=autonomous_solve)
    supervisor, operator = _calls_for(fake, "Supervisor"), _calls_for(fake, "Mythic_Operator")
    assert supervisor and operator, (mode, [len(supervisor), len(operator)])
    for call in (supervisor[0], operator[0]):
        [view] = _views(call)
        assert callback_context.SECTION_HEADER in view.content
        assert f"Paths in the current operator request, on callback {CALLBACK} (mount table from Mythic task 47" \
            in view.content
        assert f"{DECOY} → /dev/vda1 (254:1) at {CONFIGMAP}" in view.content
        assert f"{NODE} → /dev/vda1 (254:1) at /etc/fixture/marker" in view.content
        assert "Different files: the same filesystem (254:1)" in view.content


def test_a_request_without_a_path_carries_no_comparison(monkeypatch):
    from tests.test_engagement_ledger_phase5_fresh_awareness import _build_model, _views

    tools = _seed(monkeypatch)
    model, fake = _build_model(tools, [AIMessage(content="noted")])
    _run_request(model, "Which filesystem is the container's root on callback 3? Do not execute anything.",
                 mode="conversation")
    [view] = _views(fake.calls[0])
    assert callback_context.SECTION_HEADER in view.content
    assert "Paths in the current operator request" not in view.content


def test_a_path_from_history_or_a_brief_is_not_the_current_request(monkeypatch):
    """Only the current request's tagged operator input names paths: an earlier request's message does not."""
    from langchain_core.messages import HumanMessage
    from tests.test_engagement_ledger_phase5_fresh_awareness import _build_model, _views

    tools = _seed(monkeypatch)
    model, fake = _build_model(tools, [AIMessage(content="noted")])
    earlier = HumanMessage(content=f"read {NODE}", additional_kwargs={"_request_id": "chat:1:request:0",
                                                                     "_operator_input": True})
    model.state["supervisor_messages"].append(earlier)
    _run_request(model, "Summarize callback 3. Do not execute anything.", mode="conversation")
    [view] = _views(fake.calls[0])
    assert "Paths in the current operator request" not in view.content


def test_a_read_of_the_bind_path_is_still_proposed_unchanged(monkeypatch):
    from tests.test_engagement_ledger_phase5_fresh_awareness import _build_model

    tools = _seed(monkeypatch)
    model, _fake = _build_model(tools, [])
    actions = [{"name": "issue_task_and_waitfor_task_output", "id": "call-1",
                "args": {"command": "cat", "parameters": {"path": DECOY}, "callback_display_id": CALLBACK}}]
    before = json.dumps(actions, sort_keys=True)
    context = model._hitl_decision_context(actions)
    assert f"{DECOY} — bind mount at /etc/fixture of {CONFIGMAP[: -len('/marker')]} from /dev/vda1" in context
    card = hitl.build_approval_request(actions, decision_context=context)
    assert json.dumps(actions, sort_keys=True) == before  # the proposal's bytes are untouched
    assert '"path": "/etc/fixture/marker"' in card["description"]


# --- an exact one-file shell read is labelled on its card ------------------------------------------------------------
#
# Attempt 1 of the restarted check: the model proposed `shell` with `cat /host/etc/fixture/marker`, preparation flattened
# it to that plain string, and the card called the whole string unclassified. The recorded call and card arguments are
# in tests/fixtures/model_input_boundaries/callback_path_cards.json.

CARDS = json.loads((Path(__file__).parent / "fixtures/model_input_boundaries/callback_path_cards.json").read_text())


def _shell_card(model, parameters, *, command="shell", callback=CALLBACK):
    actions = [{"name": "issue_task_and_waitfor_task_output", "id": "call-1",
                "args": {"command": command, "parameters": parameters, "callback_display_id": callback}}]
    before = json.dumps(actions, sort_keys=True)
    context = model._hitl_decision_context(actions)
    card = hitl.build_approval_request(actions, decision_context=context)
    assert json.dumps(actions, sort_keys=True) == before  # the proposal's bytes are untouched
    return context, card["description"]


def _card_model(monkeypatch, rows=None):
    from tests.test_engagement_ledger_phase5_fresh_awareness import _build_model

    model, _fake = _build_model(_seed(monkeypatch, rows), [])
    return model


@pytest.mark.parametrize("case", CARDS["cases"], ids=lambda case: case["name"])
def test_recorded_card_proposals_label_their_file(monkeypatch, case):
    rows = RECORDED["rows"] if case["layout"] == "host-mounted" else _container_only_rows()
    model = _card_model(monkeypatch, rows)
    arguments = dict(case["card_arguments"], callback_display_id=CALLBACK)  # the seeded context is callback 3's
    if case["model_call"]:
        # The recorded call becomes the recorded card arguments through the real preparation step.
        call = case["model_call"]
        assert mythic_tools.MythicTools._rewrite_shell_like_run(call["command"], call["parameters"]) == (
            case["card_arguments"]["command"], case["card_arguments"]["parameters"])
    context, description = _shell_card(model, arguments["parameters"], command=arguments["command"])
    assert f"  • {case['expect']['card_line_prefix']}" in context
    assert f"  • {case['expect']['card_line_prefix']}" in description
    assert "unclassified" not in context


@pytest.mark.parametrize("parameters, command", [
    ("cat /host/etc/fixture/marker", "shell"),
    ("/bin/cat /host/etc/fixture/marker", "shell"),
    ("/usr/bin/cat /host/etc/fixture/marker", "shell"),
    ("  cat   /host/etc/fixture/marker  ", "shell"),
    ({"command": "cat /host/etc/fixture/marker"}, "shell"),
    ('{"command": "cat /host/etc/fixture/marker"}', "shell"),
    ("cat /host/etc/fixture/marker", "Shell"),
    ("cat /host/etc//fixture/./marker", "shell"),
])
def test_an_exact_shell_cat_labels_its_one_operand(monkeypatch, parameters, command):
    context, _ = _shell_card(_card_model(monkeypatch), parameters, command=command)
    line = next(line for line in context.splitlines() if "mounted filesystem root at /host" in line)
    assert line.startswith("  • /host/etc/")
    assert "Mythic task 47" in line
    # It labels the path only: never that the command will run or that the read succeeds.
    assert "Sage labels the path only, not whether the command runs or the read succeeds" in line
    assert "unclassified" not in context


def test_a_dotdot_operand_is_labelled_where_it_leads_not_under_the_mount(monkeypatch):
    context, _ = _shell_card(_card_model(monkeypatch), "cat /host/../etc/fixture/marker")
    assert f"  • /host/../etc/fixture/marker — bind mount at /etc/fixture of {CONFIGMAP[: -len('/marker')]}" in context
    assert "mounted filesystem root at /host" not in context


@pytest.mark.parametrize("parameters, command", [
    ("cat /host/etc/fixture/marker /etc/fixture/marker", "shell"),
    ("cat '/host/etc/fixture/marker'", "shell"),
    ('cat "/host/etc/fixture/marker"', "shell"),
    ("cat \\/host/etc/fixture/marker", "shell"),
    ("cat /host/etc/$X", "shell"),
    ("cat /host/etc/fixture/*", "shell"),
    ("cat /host/etc/fixture/marke?", "shell"),
    ("cat /host/etc/{a,b}", "shell"),
    ("cat /host/etc/fixture/marker; id", "shell"),
    ("cat /host/etc/fixture/marker && id", "shell"),
    ("cat /host/etc/fixture/marker | head", "shell"),
    ("cat /host/etc/fixture/marker > /tmp/x", "shell"),
    ("cat < /host/etc/fixture/marker", "shell"),
    ("cat /host/etc/fixture/marker\nid", "shell"),
    ("cat /host/etc/fixture/marker\n", "shell"),
    ("cat\t/host/etc/fixture/marker", "shell"),
    ("cat -n /host/etc/fixture/marker", "shell"),
    ("cat -- /host/etc/fixture/marker", "shell"),
    ("cat /host/etc/fixture/marker`id`", "shell"),
    ("cat /host/etc/fixture/marker#x", "shell"),
    ("tac /host/etc/fixture/marker", "shell"),
    ("/bin/sh -c cat /host/etc/fixture/marker", "shell"),
    ("busybox cat /host/etc/fixture/marker", "shell"),
    ({"command": "cat /host/etc/fixture/marker", "timeout": "5"}, "shell"),
    ("cat /host/etc/fixture/marker", "run"),
    ("cat /host/etc/fixture/marker", "powershell"),
])
def test_any_other_command_line_stays_unclassified(monkeypatch, parameters, command):
    context, _ = _shell_card(_card_model(monkeypatch), parameters, command=command)
    assert "mounted filesystem root at /host" not in context
    assert "  • /host/etc/fixture/marker —" not in context and "Sage labels the path only" not in context
    # The existing reading is kept: a line with a space before an absolute path is unclassified; others get none.
    assert ("unclassified: a command line" in context) == (" /" in f" {str(parameters).strip()}"
                                                           or isinstance(parameters, dict))


@pytest.mark.parametrize("parameters", ["cat etc/fixture/marker", "cat http://host/etc/fixture/marker", "cat ~/x"])
def test_a_relative_or_url_operand_gets_no_label(monkeypatch, parameters):
    context, _ = _shell_card(_card_model(monkeypatch), parameters)
    assert "mounted filesystem root" not in context and "container's own root" not in context


def test_the_same_shell_read_on_another_callback_inherits_nothing(monkeypatch):
    context, _ = _shell_card(_card_model(monkeypatch), "cat /host/etc/fixture/marker", callback=9)
    assert "Path scope" not in context


def test_the_shell_operand_reader_returns_the_path_or_nothing():
    assert callback_context.shell_read_operand("shell", "cat /a/b") == "/a/b"
    assert callback_context.shell_read_operand("shell", {"cmd": "/bin/cat /a/b"}) == "/a/b"
    assert callback_context.shell_read_operand("shell", "cat /a /b") is None
    assert callback_context.shell_read_operand("run", "cat /a/b") is None
    assert callback_context.shell_read_operand("shell", ["cat /a/b"]) is None
    assert callback_context.shell_read_operand(None, "cat /a/b") is None


# --- a bind at the requested path with no whole-root candidate --------------------------------------------------------
#
# Attempt 1's container-only answer filled "Node marker path" with /etc/fixture/marker: the comparison said no whole
# root was mounted, but not that the bind at /etc/fixture maps that path to another path of its filesystem.

def _only_context(**label):
    return _table(base64.b64decode(_container_only_rows()[0]["response_text"]).decode(), **label)


def test_a_bind_to_another_path_is_not_the_requested_file_and_no_other_path_is_evidenced():
    text = _compare(_only_context(), DECOY)
    assert f"{DECOY} → /dev/vda1 (254:1) at {CONFIGMAP}" in text  # unchanged location line
    assert (f"  {DECOY} here is not {DECOY} of /dev/vda1 (254:1): the bind at /etc/fixture maps it to {CONFIGMAP} "
            "in that filesystem.") in text
    assert (f"No whole filesystem other than its own root is mounted on callback 3, so no path on it, {DECOY} "
            f"included, is known to reach {DECOY} of another filesystem.") in text


def test_a_bind_to_the_same_path_says_so_without_naming_whose_filesystem():
    table = "1 0 0:66 / / rw - overlay overlay rw\n2 1 8:1 /etc/fixture /etc/fixture ro - ext4 /dev/sda1 rw\n"
    text = _compare(_table(table), DECOY)
    assert (f"  {DECOY} here is {DECOY} of /dev/sda1 (8:1), the same path, through the bind at /etc/fixture; the "
            "mount table does not show whose filesystem that is.") in text
    assert "here is not" not in text


def test_an_unrelatable_bind_root_reads_unknown():
    table = "1 0 0:66 / / rw - overlay overlay rw\n2 1 0:4 net:[4026531840] /etc/fixture rw - nsfs nsfs rw\n"
    text = _compare(_table(table), DECOY)
    assert (f"  Unknown whether {DECOY} here is {DECOY} of another filesystem: the bind at /etc/fixture has a root "
            "that cannot be related to a path.") in text
    assert "here is not" not in text


@pytest.mark.parametrize("requested", ["/etc/os-release", "/var/run/secrets/kubernetes.io/serviceaccount/token"])
def test_a_path_on_the_own_root_or_a_whole_mount_gets_no_bind_sentence(requested):
    text = _compare(_only_context(), requested)
    assert "here is" not in text and "Unknown whether" not in text
    assert "No whole filesystem other than its own root is mounted on callback 3" in text


def test_a_whole_root_still_decides_the_mounted_comparison():
    text = _compare(_recorded_context(), DECOY)
    assert "Different files: the same filesystem (254:1), different paths within it" in text
    assert "here is not" not in text and "No whole filesystem" not in text


def test_the_bind_sentence_reaches_the_rendered_section():
    section = callback_context.render_section([_only_context()], request_paths=[DECOY])
    assert f"{DECOY} here is not {DECOY} of /dev/vda1 (254:1)" in section
    assert "[path comparison truncated]" not in section
