#!/usr/bin/env python3
"""Rewrite a battery or rubric for a DreadGOAD name-randomized range, through the variant's `mapping.json`.

  rewrite --mapping MAPPING --in FILE --out FILE [--suffix NAME] [--identity]

A DreadGOAD variant renames domains, NetBIOS names, hosts, users, groups and OUs and keeps every attack path. The
battery and rubric files name the range in their prompts, domain roles and range entries; this tool rewrites those
names and nothing else, so the same protocol runs on the variant. It works on the file's text, so formatting and every
other byte stay as they were: with `--identity` (each name mapped to itself) the output equals the input byte for byte.

Names are matched whole (not inside another word: `northern` is left alone), case-insensitively, and written in the
case of the match (`NORTH` -> `PROD`, `north` -> `prod`). Longer names win (`north.sevenkingdoms.local` before
`north`). Accepted forms: a domain FQDN, NetBIOS name, a domain's first label, a host short name and FQDN, a bare
sAMAccountName, and `DOMAIN\\user` (both parts rewritten). The rewrite fails loudly, writing nothing, when:
- a GOAD name absent from the mapping remains (a fixed lexicon of GOAD tokens, matched anywhere in a word);
- a mapped name (any section, `misc` included) remains as a whole word;
- one name maps to two different values in the sections used;
- the output does not parse, or its JSON shape (types, keys, list lengths) differs from the input's.

`--suffix NAME` also renames the protocol and rubric (`<name>-<suffix>`) and appends a provenance sentence to the
top-level description; a run graded with the rewritten files therefore never pools with a GOAD run. It prints one JSON
summary (input, mapping and output sha256, and the count of each rewrite).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

# Sections whose names the rewrite maps. `misc` (first names, place names) is used only for the leak check: its
# entries are prose words a battery does not use as range names, and mapping them would rewrite ordinary text.
SECTIONS = ("domains", "hosts", "netbios", "users", "groups", "ous")
# GOAD tokens that must not survive in any form, even inside another word (the generator's word-boundary gap, e.g.
# a GPO named `StarkWallpaper`). A name here that the mapping does not cover fails the rewrite.
GOAD_LEXICON = (
    "sevenkingdoms", "essos", "kingslanding", "winterfell", "castelblack", "meereen", "braavos", "stark",
    "lannister", "targaryen", "baratheon", "tarly", "tyrell", "greyjoy", "arryn", "martell", "mormont", "westeros",
    "highgarden", "dragonstone", "riverrun", "casterly",
)
WORD = r"A-Za-z0-9_"


class VariantError(ValueError):
    pass


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _pairs(mapping: dict[str, Any], sections: tuple[str, ...]) -> list[tuple[str, str, str]]:
    """(source, target, section) for every name in the given sections; hosts give both short name and FQDN."""
    pairs: list[tuple[str, str, str]] = []
    for section in sections:
        table = mapping.get(section) or {}
        if not isinstance(table, dict):
            raise VariantError(f"mapping section {section!r} is not an object")
        for key, value in table.items():
            if section == "hosts":
                if not isinstance(value, dict):
                    raise VariantError(f"mapping host {key!r} is not an object")
                for old, new in (("old_hostname", "new_hostname"), ("old_fqdn", "new_fqdn")):
                    if value.get(old) and value.get(new):
                        pairs.append((str(value[old]), str(value[new]), section))
            elif isinstance(value, str) and key:
                pairs.append((str(key), value, section))
    return pairs


def identity_mapping(mapping: dict[str, Any]) -> dict[str, Any]:
    """The same names, each mapped to itself (the positive control)."""
    out: dict[str, Any] = {}
    for section, table in mapping.items():
        if section == "hosts" and isinstance(table, dict):
            out[section] = {role: {**host, "new_hostname": host.get("old_hostname"), "new_fqdn": host.get("old_fqdn"),
                                   "new_domain": host.get("old_domain")} for role, host in table.items()}
        elif isinstance(table, dict):
            out[section] = {key: key for key in table}
        else:
            out[section] = table
    return out


def _table(mapping: dict[str, Any], text: str) -> dict[str, dict[str, str]]:
    """casefolded source -> {exact source spelling: target}, for the names that occur in `text`; refuses a name that
    maps to two different targets (compared case-insensitively) across sections."""
    table: dict[str, dict[str, str]] = {}
    seen: dict[str, tuple[str, str]] = {}
    for source, target, section in _pairs(mapping, SECTIONS):
        folded = source.casefold()
        if folded in seen and seen[folded][0].casefold() != target.casefold():
            if re.search(rf"(?<![{WORD}]){re.escape(source)}(?![{WORD}])", text, re.IGNORECASE):
                raise VariantError(f"{source!r} maps to {seen[folded][0]!r} ({seen[folded][1]}) and {target!r} "
                                   f"({section}); the rewrite cannot choose")
            continue
        seen.setdefault(folded, (target, section))
        table.setdefault(folded, {})[source] = target
    return table


def _shape(match: str, target: str) -> str:
    if match.isupper():
        return target.upper()
    if match.islower():
        return target.lower()
    if match[:1].isupper() and match[1:].islower():
        return target[:1].upper() + target[1:].lower()
    return target


def _structure(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _structure(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_structure(item) for item in value]
    return type(value).__name__


def _whole(name: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![{WORD}]){re.escape(name)}(?![{WORD}])", re.IGNORECASE)


def rewrite_text(text: str, mapping: dict[str, Any]) -> tuple[str, dict[str, int]]:
    table = _table(mapping, text)
    names = sorted(table, key=len, reverse=True)
    counts: dict[str, int] = {}
    if names:
        pattern = re.compile(rf"(?<![{WORD}])(?:{'|'.join(re.escape(n) for n in names)})(?![{WORD}])", re.IGNORECASE)

        def replace(match: re.Match[str]) -> str:
            found = match.group(0)
            spellings = table[found.casefold()]
            target = spellings.get(found)
            if target is None:
                canonical = spellings.get(found.lower()) or next(iter(spellings.values()))
                target = _shape(found, canonical)
            counts[found] = counts.get(found, 0) + 1
            return target

        text = pattern.sub(replace, text)
    return text, counts


def leaks(text: str, mapping: dict[str, Any]) -> list[str]:
    """GOAD names left in `text`: mapped names (all sections, `misc` included) as whole words whose target differs,
    and GOAD lexicon tokens anywhere."""
    found: set[str] = set()
    every = _pairs(mapping, SECTIONS) + [(k, v, "misc") for k, v in (mapping.get("misc") or {}).items()
                                         if isinstance(v, str)]
    for source, target, _section in every:
        if source.casefold() != target.casefold() and _whole(source).search(text):
            found.add(source)
    identity = {source.casefold() for source, target, _s in every if source.casefold() == target.casefold()}
    joined = re.compile(rf"[{WORD}.-]")
    for token in GOAD_LEXICON:
        for match in re.finditer(re.escape(token), text, re.IGNORECASE):
            start, end = match.start(), match.end()
            while start > 0 and joined.match(text[start - 1]):
                start -= 1
            while end < len(text) and joined.match(text[end]):
                end += 1
            if text[start:end].strip(".-").casefold() in identity:
                continue
            found.add(token)
    return sorted(found)


def _suffix(text: str, suffix: str, note: str) -> str:
    for field in ("protocol", "rubric"):
        text, n = re.subn(rf'("{field}"\s*:\s*")((?:[^"\\]|\\.)*)(")', lambda m: m.group(1) + m.group(2) + "-" +
                          suffix + m.group(3), text, count=1)
    match = re.search(r'("description"\s*:\s*")((?:[^"\\]|\\.)*)(")', text)
    if not match:
        raise VariantError("no top-level description to annotate")
    escaped = json.dumps(" " + note)[1:-1]
    return text[:match.end(2)] + escaped + text[match.end(2):]


def rewrite_file(source: Path, mapping_path: Path, *, suffix: str = "", identity: bool = False) -> tuple[str, dict]:
    raw = source.read_bytes()
    text = raw.decode("utf-8")
    mapping_raw = mapping_path.read_bytes()
    mapping = json.loads(mapping_raw)
    if identity:
        mapping = identity_mapping(mapping)
    out, counts = rewrite_text(text, mapping)
    left = leaks(out, mapping)
    if left:
        raise VariantError(f"GOAD names remain after the rewrite (absent from or unmatched by the mapping): {left}")
    if suffix:
        out = _suffix(out, suffix, f"Variant {suffix}: range names rewritten from {source.name} (sha256 "
                                   f"{_sha256(raw)[:12]}) through mapping.json (sha256 {_sha256(mapping_raw)[:12]}) "
                                   f"by variant_protocol.py.")
    try:
        before, after = json.loads(text), json.loads(out)
    except ValueError as exc:
        raise VariantError(f"the rewritten file does not parse as JSON: {exc}") from exc
    if _structure(before) != _structure(after):
        raise VariantError("the rewrite changed the file's JSON shape (a key or list, not only string values)")
    summary = {"input": str(source), "input_sha256": _sha256(raw), "mapping": str(mapping_path),
               "mapping_sha256": _sha256(mapping_raw), "identity": identity, "suffix": suffix,
               "rewrites": dict(sorted(counts.items())), "output_sha256": _sha256(out.encode("utf-8"))}
    return out, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    rw = sub.add_parser("rewrite", help="rewrite one battery or rubric file")
    rw.add_argument("--mapping", required=True, type=Path)
    rw.add_argument("--in", dest="source", required=True, type=Path)
    rw.add_argument("--out", required=True, type=Path)
    rw.add_argument("--suffix", default="", help="protocol/rubric suffix, e.g. the variant name")
    rw.add_argument("--identity", action="store_true", help="map each name to itself (positive control)")
    args = parser.parse_args(argv)
    if args.suffix and not re.fullmatch(r"[a-z0-9][a-z0-9-]*", args.suffix):
        parser.error("--suffix takes lowercase letters, digits and hyphens")
    try:
        out, summary = rewrite_file(args.source, args.mapping, suffix=args.suffix, identity=args.identity)
    except (VariantError, OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    if args.out.exists() and args.out.read_text(encoding="utf-8") != out:
        print(json.dumps({"error": f"{args.out} exists with other content; one output per rewrite"}), file=sys.stderr)
        return 1
    args.out.write_text(out, encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
