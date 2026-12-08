"""One home for Sage's secret redaction.

Three redactors share these patterns:

- ``redact_executor_text``: capability-executor previews and safe parameters (model context, and the recorded
  supervised battery rows). Moved unchanged from ``MythicTools._capability_executor_redact_text``.
- ``redact_labelled_material``: label-anchored hashes and secretsdump lines. Moved unchanged from
  ``credential_artifacts.redact_credential_material``.
- ``redact_report_text``: task output quoted into a report a client reads. Applies the operation's known
  credential-store values, private-key blocks, the labelled material, DES keys, managed local administrator passwords,
  plaintext password labels and password arguments, then the executor shapes, and writes one marker.

``screen`` is the fail-closed check on any text leaving Sage for a report: it names what it found (a known value, or
a shape the report redactor would still change), never the value. Pure and dependency-free.
"""

from __future__ import annotations

import html
import re
from typing import Iterable

REDACTED = "[REDACTED]"

# --- labelled material (from credential_artifacts) -------------------------------------------------------------------

SECRET_LABEL_VALUE = re.compile(
    r"((?:hash\s+ntlm|\bntlm(?:-\s*\d+)?|aes256[_-]?hmac[^\n:]*|aes128[_-]?hmac[^\n:]*|"
    r"rc4[_-]?hmac[^\n:]*)\s*:\s*)([0-9a-fA-F]{8,64})(?:\s*\n\s*([0-9a-fA-F]{8,64}))?",
    re.IGNORECASE,
)

# secretsdump / impacket style:  DOMAIN\user:rid:lmhash:nthash:::   The NT hash (4th colon field) is the
# usable secret — the LM field is almost always the empty-LM constant in modern AD, so we validate the NT.
SECRETSDUMP_LINE = re.compile(
    r"^[^\s:]+:\d+:[0-9a-fA-F]{32}:([0-9a-fA-F]{32}):::", re.MULTILINE
)


def redact_labelled_material(text: str) -> str:
    """Redact label-anchored credential values from operator-visible previews."""

    def repl(match: re.Match) -> str:
        return f"{match.group(1)}<redacted>"

    redacted = SECRET_LABEL_VALUE.sub(repl, text)

    def secretsdump_repl(match: re.Match) -> str:
        # Redact by the captured span, NOT by value: in a `user:rid:LM:NT:::` line the LM field precedes
        # NT, so a value-based `.replace(NT, ..., 1)` would redact the FIRST equal hex (the LM) and leave
        # the real NT secret visible whenever LM == NT (or NT recurs left of its field).
        line = match.group(0)
        start, end = match.span(1)
        rel_start, rel_end = start - match.start(), end - match.start()
        return line[:rel_start] + "<redacted>" + line[rel_end:]

    return SECRETSDUMP_LINE.sub(secretsdump_repl, redacted)


# --- executor shapes (from MythicTools._capability_executor_redact_text) ----------------------------------------------

def redact_executor_text(text: str) -> str:
    if not text:
        return ""
    text = re.sub(
        r"(?is)(base64\(ticket\.kirbi\)\s*:\s*)([A-Za-z0-9+/=\s\\\/]{64,})",
        r"\1<kerberos_ticket_base64>",
        text,
    )
    text = re.sub(
        r"(?is)([\"']?(?:ticket|credential|base64ticket|ticket_base64)[\"']?\s*[:=]\s*[\"'])([A-Za-z0-9+/=\\\/]{80,})([\"'])",
        r"\1<kerberos_ticket_base64>\3",
        text,
    )
    text = re.sub(
        r"(?<![A-Za-z0-9+/=\\\/])(?:[A-Za-z0-9+/=\\\/]{160,})(?![A-Za-z0-9+/=\\\/])",
        "<base64_blob>",
        text,
    )
    text = re.sub(
        r"(?i)(/(?:aes256|aes128|rc4|ntlm|password):)([^\s\"']+)",
        r"\1<secret>",
        text,
    )
    text = re.sub(r"(?i)(\$pfxsecret\s*=\s*')((?:''|[^'])*)(')", r"\1<secret>\3", text)
    text = re.sub(r"(?i)\bsagepfx-v1-[a-z0-9_-]+\b", "<secret>", text)
    text = re.sub(r"(?i)\b[0-9a-f]{64}\b", "<hex64_secret>", text)
    text = re.sub(r"(?i)\b[0-9a-f]{32}\b", "<hex32_secret>", text)
    return text


# --- report additions ------------------------------------------------------------------------------------------------

_PRIVATE_KEY_BLOCK = re.compile(
    r"(-----BEGIN ((?:[A-Z0-9]+ )*PRIVATE KEY)-----)(.*?)(-----END \2-----)", re.DOTALL)
# mimikatz/secretsdump DES keys: `des_cbc_md5 (4096) : <16 hex>`; no other redactor matches 16 hex digits.
_DES_KEY = re.compile(r"(?i)(des[_-]?cbc[_-]?(?:md5|crc)[^\n:]*:\s*)([0-9a-f]{16})\b")
# Legacy LAPS attribute as an LDAP read prints it. `ms-mcs-admpwdexpirationtime` is a time, not a secret.
_LAPS_PASSWORD = re.compile(r"(?im)^(\s*ms-mcs-admpwd\s*[:=]\s*)(\S+)")
# A password label directly followed by its separator: `Password : x`, `password=x`, `"password": "x"`. Not
# `Password last change :`, `PasswordLastSet :` or mimikatz's `Password : (null)`.
_PASSWORD_LABEL = re.compile(
    r"(?im)((?:^|[\s*{,])[\"']?(?:password|passwd|pwd)[\"']?\s*[:=]\s*[\"']?)(?!\(null\))([^\s\"',}]+)")
# Password arguments: `--ca-pass x`, `--output-pass x`, `-password x`.
_PASSWORD_ARGUMENT = re.compile(r"(?i)((?:^|\s)--?(?:[a-z]+-)*pass(?:word)?\s+)(?!\[REDACTED\])(\S+)")
_MARKERS = re.compile(r"<(?:redacted|secret|hex32_secret|hex64_secret|kerberos_ticket_base64|base64_blob)>")
# Shorter store values would erase ordinary words; they are not matched.
KNOWN_VALUE_MIN_LENGTH = 4


def _known(values: Iterable[str]) -> list[str]:
    unique = {str(value) for value in values or () if value and len(str(value)) >= KNOWN_VALUE_MIN_LENGTH}
    return sorted(unique, key=lambda value: (-len(value), value))


def _redact_known(text: str, values: list[str]) -> str:
    for value in values:
        text = re.sub(re.escape(value), REDACTED, text, flags=re.IGNORECASE)
    return text


def redact_report_text(text: str, *, known_values: Iterable[str] = ()) -> str:
    """Task output as a report may quote it: every known store value and secret shape replaced by ``REDACTED``."""
    if not text:
        return ""
    text = _redact_known(text, _known(known_values))
    text = _PRIVATE_KEY_BLOCK.sub(lambda m: f"{m.group(1)}\n{REDACTED}\n{m.group(4)}", text)
    text = redact_labelled_material(text)
    text = _DES_KEY.sub(lambda m: m.group(1) + REDACTED, text)
    text = _LAPS_PASSWORD.sub(lambda m: m.group(1) + REDACTED, text)
    text = _PASSWORD_LABEL.sub(lambda m: m.group(1) + REDACTED, text)
    text = _PASSWORD_ARGUMENT.sub(lambda m: m.group(1) + REDACTED, text)
    text = redact_executor_text(text)
    return _MARKERS.sub(REDACTED, text)


def _squeezed(text: str) -> str:
    return re.sub(r"\s+", "", str(text)).casefold()


def screen(text: str, *, known_values: Iterable[str] = ()) -> tuple[str, ...]:
    """What makes ``text`` unfit for a report, by category only: ``()`` when it is clean."""
    hits = []
    # Compared without whitespace and HTML escapes, so a value a tool wrapped across lines, or one escaped for the
    # page, is still found where the redactor's exact match missed it.
    unmarked = _squeezed(html.unescape((text or "").replace(REDACTED, " ")))
    if any(_squeezed(value) in unmarked for value in _known(known_values)):
        hits.append("credential-store value")
    if redact_report_text(text or "") != (text or ""):
        hits.append("secret shape")
    return tuple(hits)
