"""The shared secret redactor: the executor-preview and labelled-material redactors moved into one module unchanged,
and the report redactor and final screen that `/report ghostwriter` quotes task output through.

Recorded evidence (`fixtures/ghostwriter_proof_outputs.json`): the proving tasks' Mythic output and three tasks'
display parameters from the 2026-12-05 GOAD run, with every secret value replaced by a SYNTHETIC value of the same
alphabet and length, and the credential store's entries carrying the same synthetic values. On that evidence the two
existing redactors leave DES keys (`des_cbc_md5`), the managed local administrator password (`ms-mcs-admpwd=`) and
Certify's `--output-pass` in clear. PEM private-key blocks and plaintext password labels have no recorded source in
this run; their inputs below are SYNTHETIC, labelled, with near-matches that must survive.
"""

from __future__ import annotations

import html
import hashlib
import json
import re
from pathlib import Path

import pytest

from ai.langgraph import credential_artifacts as ca
from ai.langgraph import secret_redaction as sr
from ai.langgraph.mythic_tools import MythicTools

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "ghostwriter_proof_outputs.json").read_text())
ROWS = {f"{row['task_id']}:{row['part']}": row["text"] for row in FIXTURE["rows"]}
KNOWN = tuple(entry["credential_text"] for entry in FIXTURE["credential_store"])

# sha256[:16] of each redactor's output on each recorded row, taken on dev d9229c6 before the merge:
# (MythicTools._capability_executor_redact_text, credential_artifacts.redact_credential_material).
PINNED = {
    "16:output": ("6988eb922d8c788c", "374fc01258919a28"),
    "31:output": ("aad0e247d17a7353", "7dcf8377ed4398bc"),
    "39:output": ("3a434532838ad94d", "c315496d245d8467"),
    "47:output": ("08ed37ac11931687", "71f08583230f4fee"),
    "19:output": ("266fc2006104313c", "e92924ae52898ff3"),
    "37:output": ("ace009301318b51b", "848bea8d72e8fa1a"),
    "53:output": ("609c4687ed5c168d", "508b0e744cf5be1f"),
    "19:params": ("1aca2e138ed4dec0", "e09810a5f127fbe7"),
    "34:params": ("7125f53c7ff83ab6", "6bb07cbcb943cc18"),
    "52:params": ("5279cf409fa84f79", "4152ec38c45e6171"),
}
_KEY_LABEL = re.compile(r"(?i)hash ntlm|ntlm-|lm  -|random value|aes256_hmac|aes128_hmac|des_cbc_md5")
_HEX16 = re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]{16,}(?![0-9A-Za-z])")


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _clear(text: str) -> list[str]:
    """Known credential-store values still present (case-insensitive), by index only."""
    return [str(index) for index, value in enumerate(KNOWN) if value.casefold() in text.casefold()]


# --- the merge keeps both existing redactors byte-identical -------------------------------------------------------

@pytest.mark.parametrize("key", sorted(PINNED))
def test_moved_redactors_are_byte_identical_to_dev_on_recorded_output(key):
    executor_pin, labelled_pin = PINNED[key]
    text = ROWS[key]
    tools = MythicTools(agent_task_id="redaction")

    assert _digest(tools._capability_executor_redact_text(text)) == executor_pin
    assert _digest(ca.redact_credential_material(text)) == labelled_pin
    # Both old call sites now call the shared module.
    assert tools._capability_executor_redact_text(text) == sr.redact_executor_text(tools._capability_text(text))
    assert ca.redact_credential_material(text) == sr.redact_labelled_material(text)


# --- the report redactor on recorded output ---------------------------------------------------------------------------

@pytest.mark.parametrize("key", sorted(ROWS))
def test_report_redaction_leaves_no_credential_value_and_passes_the_screen(key):
    redacted = sr.redact_report_text(ROWS[key], known_values=KNOWN)

    assert _clear(redacted) == []
    assert sr.screen(redacted, known_values=KNOWN) == ()


@pytest.mark.parametrize("key", ["16:output", "31:output"])
def test_report_redaction_removes_every_replicated_key_including_des(key):
    redacted = sr.redact_report_text(ROWS[key], known_values=KNOWN)
    keyed = [line for line in redacted.splitlines() if _KEY_LABEL.search(line)]

    assert keyed and not any(_HEX16.search(line) for line in keyed)
    assert any("des_cbc_md5" in line and sr.REDACTED in line for line in keyed)
    # The existing redactors leave the DES keys: the gap is real in recorded output.
    legacy = sr.redact_labelled_material(sr.redact_executor_text(ROWS[key]))
    assert any("des_cbc_md5" in line and _HEX16.search(line) for line in legacy.splitlines())


def test_report_redaction_removes_the_managed_local_admin_password_and_keeps_its_expiry():
    text = ROWS["39:output"]
    redacted = sr.redact_report_text(text)  # by its label alone, without the store's values

    assert re.search(r"(?m)^ms-mcs-admpwd=\[REDACTED\]\r?$", redacted)
    expiry = re.search(r"(?m)^ms-mcs-admpwdexpirationtime=\d+\r?$", text).group(0)
    assert expiry in redacted                       # near-match: the expiry time is not a secret
    assert "dnshostname=fsrv01.foreign.test" in redacted
    assert _clear(sr.redact_labelled_material(sr.redact_executor_text(text)))  # the existing redactors leave it


def test_report_redaction_removes_certificate_passwords_from_arguments():
    redacted = sr.redact_report_text(ROWS["52:params"])

    assert re.search(r"--ca-pass \[REDACTED\]", redacted) and re.search(r"--output-pass \[REDACTED\]", redacted)
    assert "--upn administrator@foreign.test" in redacted
    assert _HEX16.search(sr.redact_executor_text(ROWS["52:params"]))  # the existing redactor leaves --output-pass


def test_report_redaction_removes_tickets_and_keys_from_arguments_and_listings():
    for key in ("19:output", "37:output", "47:output", "19:params", "34:params"):
        redacted = sr.redact_report_text(ROWS[key], known_values=KNOWN)
        assert not re.search(r"[A-Za-z0-9+/]{64,}", redacted), key
        assert sr.REDACTED in redacted, key
    ca_proof = sr.redact_report_text(ROWS["47:output"])
    assert re.search(r"(?m)^CA_THUMBPRINT=[0-9A-F]{40}\r?$", ca_proof)  # a certificate's public identity is kept


def test_a_proof_without_secrets_is_quoted_unchanged():
    assert sr.redact_report_text(ROWS["53:output"], known_values=KNOWN) == ROWS["53:output"]


# --- constructed inputs (SYNTHETIC) for shapes this run did not record --------------------------------------------

PEM_BODY = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7\nSYNTHETICSYNTHETICSYNTHETICSYNTHETIC0123456789ab\n"


@pytest.mark.parametrize("kind", ["PRIVATE KEY", "RSA PRIVATE KEY", "EC PRIVATE KEY", "ENCRYPTED PRIVATE KEY"])
def test_pem_private_key_blocks_are_redacted(kind):
    text = f"exported:\n-----BEGIN {kind}-----\n{PEM_BODY}-----END {kind}-----\ndone"
    redacted = sr.redact_report_text(text)

    assert "SYNTHETIC" not in redacted and "MIIEvQIBADAN" not in redacted
    assert redacted.startswith("exported:\n") and redacted.endswith("done")
    assert sr.screen(text) and not sr.screen(redacted)


def test_a_certificate_block_is_not_a_secret():
    text = f"-----BEGIN CERTIFICATE-----\n{PEM_BODY}-----END CERTIFICATE-----"
    assert "MIIEvQIBADAN" in sr.redact_report_text(text)


@pytest.mark.parametrize("line,secret", [
    ("Password : Synthetic-Pass-0042", "Synthetic-Pass-0042"),
    ("  * Password : Synthetic-Pass-0042", "Synthetic-Pass-0042"),
    ("password=Synthetic-Pass-0042", "Synthetic-Pass-0042"),
    ('{"account": "alice", "password": "Synthetic-Pass-0042"}', "Synthetic-Pass-0042"),
    ("Password: Synthetic-Pass-0042", "Synthetic-Pass-0042"),
])
def test_plaintext_password_labels_are_redacted(line, secret):
    redacted = sr.redact_report_text(line)
    assert secret not in redacted and sr.REDACTED in redacted
    assert sr.screen(line) and not sr.screen(redacted)


@pytest.mark.parametrize("line", [
    "Password last change : 7/9/2026 7:08:41 PM",
    "PasswordLastSet      : 7/9/2026 7:08:41 PM",
    "Password must change : never",
    "  * Password : (null)",
    "ms-mcs-admpwdexpirationtime=133971234567890123",
])
def test_password_label_near_matches_are_kept(line):
    assert sr.redact_report_text(line) == line
    assert sr.screen(line) == ()


def test_known_store_values_are_redacted_wherever_they_appear():
    """A plaintext store value has no shape a pattern knows; only the store's own values find it."""
    value = next(entry["credential_text"] for entry in FIXTURE["credential_store"] if entry["type"] == "plaintext")
    text = f"logged on with {value.upper()} first, then again with {value}"
    redacted = sr.redact_report_text(text, known_values=KNOWN)

    assert value.casefold() not in redacted.casefold()
    assert redacted.count(sr.REDACTED) == 2


# --- the final screen ----------------------------------------------------------------------------------------------

def test_the_screen_names_what_it_found_never_the_value():
    value = next(entry["credential_text"] for entry in FIXTURE["credential_store"] if entry["type"] == "plaintext")
    hits = sr.screen(f"note: {value}", known_values=KNOWN)

    assert hits == ("credential-store value",)
    assert all(value not in hit for hit in hits)
    assert "secret shape" in sr.screen(ROWS["16:output"])  # raw dcsync output is refused
    assert sr.screen("Hash NTLM: [REDACTED] and nothing else") == ()


def test_the_screen_finds_a_store_value_the_redactor_missed():
    """SYNTHETIC: a store value a tool wrapped across two lines, and one HTML-escaped for the page. Neither half
    matches a shape or the exact value, so the redactor leaves them; the screen still refuses the text."""
    value = "CorrectHorse&Battery-Staple-2024"
    wrapped = f"  Credential : {value[:14]}\n               {value[14:]}"
    escaped = f"<pre>{html.escape(value)}</pre>"
    assert value not in wrapped and value not in escaped

    for text in (wrapped, escaped):
        assert sr.redact_report_text(text, known_values=[value]) == text
        assert sr.screen(text, known_values=[value]) == ("credential-store value",)
    assert sr.screen("Credential : CorrectHorse and more", known_values=[value]) == ()
