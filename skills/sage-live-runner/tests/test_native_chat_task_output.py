"""Execute the collector's GraphQL projection before checking recorded task output.

Recorded: the existing reduced card emissions in task_result_request85.json.
Substituted: an in-memory GraphQL schema/store instead of Mythic transport, and
synthetic request/operator identities and task response rows. As in the existing
reader tests, Mythic's storage split moves tool_use.output to tool_output.
The actual query, GraphQL field selection, snapshot consumer and output reader
run unchanged. No model, server or range is contacted.
"""
from __future__ import annotations

import asyncio
import base64
import copy
import importlib.util
import json
from pathlib import Path

import pytest
from graphql import build_schema, graphql_sync, parse, print_ast, visit
from graphql.language.visitor import REMOVE, Visitor

ROOT = Path(__file__).resolve().parents[3]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


native = _load('native_chat_output', 'skills/sage-live-runner/scripts/native_chat.py')
readers = _load('native_output_readers', 'skills/sage-focused-capability-tests/scripts/task_result_readers.py')

SCHEMA = '''
scalar jsonb
input IntComparison { _eq: Int }
input RequestWhere { id: IntComparison }
input MessageWhere { id: IntComparison, chat_request_id: IntComparison }
enum Order { asc, desc }
input MessageOrder { id: Order }
type Request {
  id: Int, channel_id: Int, request_message_id: Int, status: String,
  error: String, created_by: Int, updated_at: String
}
type Message {
  id: Int, channel_id: Int, chat_request_id: Int, chat_response_key: String,
  author_type: String, sender_display_name: String, message: String,
  metadata: jsonb, edited: Boolean, deleted: Boolean, status: String,
  created_at: String, updated_at: String, tool_output: String
}
type Query {
  chat_request(where: RequestWhere, limit: Int): [Request!]!
  chat_message(where: MessageWhere, order_by: [MessageOrder!], limit: Int): [Message!]!
}
'''


class RecordedGraphQL:
    """Serve stored rows through GraphQL, returning only fields actually selected."""
    def __init__(self, request, messages):
        self.schema = build_schema(SCHEMA)
        self.queries = []
        self.schema.query_type.fields['chat_request'].resolve = (
            lambda _source, _info, where, limit=None:
            [request] if request['id'] == where['id']['_eq'] else []
        )

        def select_messages(_source, _info, where, order_by=None, limit=None):
            rows = [row for row in messages
                    if all(row.get(key) == value['_eq'] for key, value in where.items())]
            return sorted(rows, key=lambda row: row['id'])[:limit]

        self.schema.query_type.fields['chat_message'].resolve = select_messages

    async def execute(self, _client, query, variables=None):
        self.queries.append((query, variables))
        result = graphql_sync(self.schema, query, variable_values=variables)
        assert not result.errors, result.errors
        return result.data


def recorded_rows():
    fixture = json.loads((ROOT / 'skills/sage-focused-capability-tests/tests/fixtures/task_result_request85.json').read_text())
    request = {'id': fixture['request_id'], 'channel_id': fixture['channel_id'],
               'request_message_id': 1, 'status': 'complete', 'error': ''}
    messages = [{'id': 1, 'channel_id': request['channel_id'], 'chat_request_id': None,
                 'author_type': 'operator', 'message': 'Recorded output replay', 'metadata': {}}]
    for index, emission in enumerate(fixture['cards'], start=2):
        metadata = copy.deepcopy(emission['metadata'])
        output = metadata['tool_use'].pop('output', '')
        messages.append({'id': index, 'channel_id': request['channel_id'],
                         'chat_request_id': request['id'], 'author_type': 'ai',
                         'message': emission['content'], 'metadata': metadata,
                         'tool_output': output})
    raw = messages[1]['tool_output'].encode()
    # These task response bodies are synthetic; their raw value is recorded.
    task = {'display_id': fixture['task'], 'completed': True, 'status': 'success',
            'callback': {'display_id': fixture['callback']}, 'subtask_count': 0,
            'responses': [{'id': 101, 'response_text': base64.b64encode(raw[:30]).decode()},
                          {'id': 102, 'response_text': base64.b64encode(raw[30:]).decode()}]}
    return request, messages, task


def collect(monkeypatch, request, messages):
    store = RecordedGraphQL(request, messages)
    monkeypatch.setattr(native.mythic, 'execute_custom_query', store.execute)
    snapshot = asyncio.run(native.fetch_request_snapshot(object(), request['id']))
    assert len(store.queries) == 2
    return snapshot


def test_query_collects_stored_output_through_the_real_reader(monkeypatch):
    request, messages, task = recorded_rows()
    snapshot = collect(monkeypatch, request, messages)
    result = readers.transport_holds(task, snapshot, callback=task['callback']['display_id'])
    assert result['holds'], result
    exported = native.build_request_snapshot_export(snapshot)
    row = next(row for row in exported['messages'] if row['id'] == messages[1]['id'])
    assert row['tool_output'] == messages[1]['tool_output']


@pytest.mark.parametrize('output', [None, '', 'truncated', 'output belonging to another task'])
def test_query_does_not_replace_missing_or_wrong_output_with_preview(monkeypatch, output):
    request, messages, task = recorded_rows()
    messages[1]['tool_output'] = output
    snapshot = collect(monkeypatch, request, messages)
    result = readers.transport_holds(task, snapshot, callback=task['callback']['display_id'])
    assert not result['holds']
    assert any('stored output' in reason or 'differs' in reason for reason in result['reasons'])


def test_omitting_the_field_reproduces_the_collector_failure(monkeypatch):
    class WithoutOutput(Visitor):
        def enter_field(self, node, *_args):
            if node.name.value == 'tool_output':
                return REMOVE

    # Remove the selection from the real query, not from a handcrafted response.
    query = print_ast(visit(parse(native.REQUEST_QUERY), WithoutOutput()))
    monkeypatch.setattr(native, 'REQUEST_QUERY', query)
    request, messages, task = recorded_rows()
    snapshot = collect(monkeypatch, request, messages)
    result = readers.transport_holds(task, snapshot, callback=task['callback']['display_id'])
    assert result['reasons'] == ['the lifecycle card has no stored output']
    assert not result['holds']


def test_query_preserves_long_unicode_output_and_distinct_preview(monkeypatch):
    request, messages, task = recorded_rows()
    # Synthetic size/encoding mutation; a preview must never replace full output.
    full = ('Διακριτό output\r\n' * 500) + messages[1]['tool_output']
    messages[1]['tool_output'] = full
    messages[1]['metadata']['tool_use']['result_preview'] = full[:20]
    task['responses'] = [{'id': 101, 'response_text': base64.b64encode(full.encode()).decode()}]
    result = readers.transport_holds(task, collect(monkeypatch, request, messages),
                                     callback=task['callback']['display_id'])
    assert result['holds'], result
    assert result['card_preview_equal'] is False
