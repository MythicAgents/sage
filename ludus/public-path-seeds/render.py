#!/usr/bin/env python3
"""Render one synthetic range with new local-only user passwords.

This writes deployment inputs to a private temporary directory; it never
modifies the source blueprint or prints password values.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import string
import tempfile


ROOT = Path(__file__).resolve().parent
BLUEPRINTS = ("sage-laps-reader", "sage-acl-chain", "sage-gmsa-reader")
PASSWORD_LINE = re.compile(
    r'(?m)^(?P<prefix>[ \t]*password:[ \t]*)"\{\{[ \t]*(?P<name>SAGE_SECRET_[A-Z0-9_]+)[ \t]*\}\}"(?P<suffix>[ \t]*)$'
)


def new_password() -> str:
    alphabet = string.ascii_letters + string.digits + "!%+-_@"
    chars = [
        secrets.choice(string.ascii_uppercase),
        secrets.choice(string.ascii_lowercase),
        secrets.choice(string.digits),
        secrets.choice("!%+-_@"),
    ]
    chars += [secrets.choice(alphabet) for _ in range(20)]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def write_private(path: Path, payload: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(payload)


def render(blueprint: str) -> Path:
    if blueprint not in BLUEPRINTS:
        raise ValueError(f"Unknown blueprint: {blueprint}")
    source = ROOT / "blueprints" / blueprint / "range-config.yml"
    template = source.read_text(encoding="utf-8")
    markers = sorted({match.group("name") for match in PASSWORD_LINE.finditer(template)})
    if not markers or len(markers) != template.count("SAGE_SECRET_"):
        raise ValueError("Every secret marker must occupy a complete password scalar")
    passwords = {name: new_password() for name in markers}
    rendered = PASSWORD_LINE.sub(
        lambda match: match.group("prefix")
        + json.dumps(passwords[match.group("name")])
        + match.group("suffix"),
        template,
    )
    if "SAGE_SECRET_" in rendered:
        raise ValueError("Unresolved secret marker")

    os.umask(0o077)
    output = Path(tempfile.mkdtemp(prefix=f"sage-{blueprint}-", dir="/tmp"))
    try:
        write_private(output / "range-config.yml", rendered)
        write_private(
            output / "credentials.json",
            json.dumps({"blueprint": blueprint, "secrets": passwords}, indent=2) + "\n",
        )
    except Exception:
        shutil.rmtree(output)
        raise
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("blueprint", choices=BLUEPRINTS)
    args = parser.parse_args()
    output = render(args.blueprint)
    print(f"Rendered config: {output / 'range-config.yml'}")
    print(f"Private credential record: {output / 'credentials.json'}")
    print("Keep both files outside the repository; remove the directory after the range is retired.")


if __name__ == "__main__":
    main()
