"""Sage's Ghostwriter GraphQL client, through `httpx.MockTransport` serving `tests/ghostwriter_fake.py` (the
transport stub, built from Ghostwriter v7.3.8's source). The client, its operation documents, its report filter and
its refusal to touch the findings library are real.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from sage_chat import ghostwriter_client as gc
from tests.ghostwriter_fake import TOKEN, FakeGhostwriter

LIBRARY = [
    {"id": 11, "title": "Overly Permissive GPO ACL", "description": "lib gpo", "tags": ["ad"]},
    {"id": 14, "title": "Weak Group Policy Delegation", "description": "lib delegation"},
    {"id": 21, "title": "LAPS Password Readable by Non-Administrators", "description": "lib laps"},
    {"id": 30, "title": "Kerberoastable Service Account", "description": "lib roast"},
]


def _client(fake: FakeGhostwriter, token: str = TOKEN) -> gc.GhostwriterClient:
    return gc.GhostwriterClient("https://ghostwriter.example.test", token, transport=fake.transport())


def _run(coro):
    return asyncio.run(coro)


def test_requests_go_to_the_graphql_endpoint_with_the_bearer_token_and_named_operations():
    fake = FakeGhostwriter(library=LIBRARY)
    assert _run(_client(fake).whoami()) == {"username": "consultant", "role": "user"}

    request = fake.requests[-1]
    assert request["path"] == "/v1/graphql"
    assert request["auth"] == f"Bearer {TOKEN}"
    assert request["operationName"] == "SageWhoami"


def test_library_candidates_by_class_terms_sorted_by_id_and_bounded():
    fake = FakeGhostwriter(library=LIBRARY)
    candidates = _run(_client(fake).library_candidates(("GPO", "Group Policy"), limit=40))

    assert [(candidate.id, candidate.title) for candidate in candidates] == [
        (11, "Overly Permissive GPO ACL"), (14, "Weak Group Policy Delegation")]
    assert candidates[0].severity == "High" and candidates[0].finding_type == "Network"
    # One `_ilike` pattern per `_or` branch: a live Ghostwriter refused a list in `_ilike` (2026-12-09).
    assert fake.requests[-1]["variables"] == {"where": {"_or": [{"title": {"_ilike": "%GPO%"}},
                                                                {"title": {"_ilike": "%Group Policy%"}}]}, "limit": 40}


def test_tag_lookup_keeps_only_findings_in_the_configured_report():
    """Ghostwriter returns a tagged finding from every report the user can see; the client keeps the report's own."""
    fake = FakeGhostwriter(library=LIBRARY)
    client = _client(fake)
    in_demo = _run(client.insert_report_finding(1, {"title": "demo draft"}))
    in_check = _run(client.insert_report_finding(2, {"title": "check draft"}))
    for number in (in_demo, in_check):
        _run(client.set_tags(number, ["sage-weakness:gpo-acl"]))

    assert _run(client.report_findings_by_tag("sage-weakness:gpo-acl", report_id=2)) == [in_check]
    assert fake.sent("SageReportFindingsInReport")[-1]["variables"] == {"ids": [in_demo, in_check], "reportId": 2}
    assert _run(client.report_findings_by_tag("sage-weakness:laps-read", report_id=2)) == []


def test_attach_insert_update_and_tags():
    fake = FakeGhostwriter(library=LIBRARY)
    client = _client(fake)
    attached = _run(client.attach_finding(11, report_id=2))
    blank = _run(client.insert_report_finding(2, {"title": "t", "complete": False}))
    _run(client.update_report_finding(attached, {"affectedEntities": "<p>x</p>"}))

    assert fake.findings[attached]["description"] == "lib gpo" and fake.findings[attached]["reportId"] == 2
    assert fake.findings[blank]["addedAsBlank"] is True
    assert _run(client.report_finding(attached))["affectedEntities"] == "<p>x</p>"
    assert _run(client.tags(attached)) == ["ad"]
    assert _run(client.report_finding(9999)) is None


def test_the_client_never_sends_a_findings_library_mutation():
    fake = FakeGhostwriter(library=LIBRARY)
    client = _client(fake)
    for document in ("mutation SageX { insert_finding_one(object: {title: \"x\"}) { id } }",
                     "mutation SageX { update_finding_by_pk(pk_columns: {id: 11}, _set: {title: \"x\"}) { id } }",
                     "mutation SageX { delete_finding(where: {}) { affected_rows } }",
                     "mutation SageX { update_finding_many(updates: []) { affected_rows } }"):
        with pytest.raises(gc.GhostwriterRefused):
            _run(client._post("SageX", document, {}))
    with pytest.raises(gc.GhostwriterRefused):
        _run(client._post("SageSetTags", gc.SET_TAGS, {"model": "finding", "id": 11, "tags": ["x"]}))
    assert fake.requests == []
    assert fake.library[11]["title"] == "Overly Permissive GPO ACL"


def test_every_operation_document_is_free_of_library_mutations():
    for name, document in gc.OPERATIONS.items():
        assert not gc.LIBRARY_MUTATION.search(document), name


def test_errors_name_the_operation_and_status_never_the_token():
    fake = FakeGhostwriter(library=LIBRARY)
    with pytest.raises(gc.GhostwriterError) as unauthorized:
        _run(_client(fake, token="wrong-token").whoami())
    fake.fail_operation, fake.echo_auth = "SageReport", True
    with pytest.raises(gc.GhostwriterError) as failed:
        _run(_client(fake).report(2))

    assert "401" in str(unauthorized.value) and "wrong-token" not in str(unauthorized.value)
    assert "SageReport failed" in str(failed.value) and TOKEN not in str(failed.value)


def test_check_reports_role_report_library_and_schema_without_writing():
    fake = FakeGhostwriter(library=LIBRARY)
    status = _run(_client(fake).check(report_id=2))

    assert status.role == "user" and status.report_visible is True and status.library_count == 4
    assert status.missing_operations == ()
    assert not any(request["operationName"] in gc.WRITE_OPERATIONS for request in fake.requests)
    assert TOKEN not in json.dumps(status.as_dict())
    missing = _run(_client(fake).check(report_id=99))
    assert missing.report_visible is False


def test_without_a_test_transport_the_client_verifies_tls_with_sages_bundle(monkeypatch):
    fake = FakeGhostwriter(library=LIBRARY)
    seen = {}
    real_client = gc.httpx.AsyncClient

    def configure():
        seen["configured"] = True
        return ""

    def recording_client(**kwargs):
        seen.update(kwargs)
        return real_client(transport=fake.transport(), timeout=kwargs["timeout"])

    monkeypatch.setattr(gc, "configure_sage_ssl_cert_file", configure)
    monkeypatch.setattr(gc.httpx, "AsyncClient", recording_client)
    _run(gc.GhostwriterClient("https://ghostwriter.example.test", TOKEN).whoami())

    context = seen["verify"]
    assert seen["configured"] and context.verify_mode.name == "CERT_REQUIRED" and context.check_hostname
