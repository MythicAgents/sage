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
VENDORED_ROLES = {
    "sage-gmsa-reader": ("sage_public_gmsa",),
    "sage-laps-reader": ("sage_laps_gpo_repair",),
}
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
        source_dir = output / "source"
        selected_dir = source_dir / "blueprints" / blueprint
        selected_dir.mkdir(parents=True, mode=0o700)
        shutil.copy2(ROOT / "source.yml", source_dir / "source.yml")
        write_private(
            source_dir / "README.md",
            f"# Private draft source: {blueprint}\n\n"
            "Contains one rendered synthetic blueprint. "
            "Register only in the approved isolated Ludus scope.\n"
            "The credential record is outside this source directory.\n",
        )
        for filename in ("blueprint.yml", "requirements.yml"):
            shutil.copy2(source.parent / filename, selected_dir / filename)
        for role in VENDORED_ROLES.get(blueprint, ()):
            role_dir = source_dir / "ansible" / "roles" / role
            shutil.copytree(
                ROOT / "ansible" / "roles" / role,
                role_dir,
            )
            if role == "sage_laps_gpo_repair":
                (role_dir / "files").mkdir(mode=0o700)
                shutil.copy2(ROOT / "laps_gpo_repair.ps1", role_dir / "files" / "laps_gpo_repair.ps1")
        write_private(selected_dir / "range-config.yml", rendered)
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
    print(f"Private Ludus source: {output / 'source'}")
    print(f"Rendered config: {output / 'source' / 'blueprints' / args.blueprint / 'range-config.yml'}")
    print(f"Private credential record: {output / 'credentials.json'}")
    print("Upload only the source directory; remove the private parent after the range is retired.")


if __name__ == "__main__":
    main()
