#!/usr/bin/env python3
"""Inspect, sign and verify Sage operator skill packages offline.

  skill_package.py inspect <package-dir>                        digest and the file inventory a signature covers
  skill_package.py public-key --key-file <ed25519.pem>          the base64 public key for trust.yaml
  skill_package.py sign <package-dir> --key-file <pem> --key-id <id>   write <package-dir>.sig beside the package
  skill_package.py verify <package-dir> [--trust <trust.yaml>] [--reviews <reviews.yaml>] [--source <label>]

The private key is an unencrypted PKCS#8 PEM Ed25519 key (`openssl genpkey -algorithm ed25519`), or an encrypted one
whose passphrase is in the environment variable named by --passphrase-env. It is read, used and never printed.
Nothing in a package is executed. Uses Sage's own loader, so a digest here equals the one `/skills` shows.
"""

from __future__ import annotations

import argparse
import base64
import os
import sys
from pathlib import Path

SAGE_ROOT = Path(__file__).resolve().parents[3] / "Payload_Type" / "sage"
sys.path.insert(0, str(SAGE_ROOT))

from ai.langgraph import skill_packages as sp  # noqa: E402


def _private_key(path: Path, passphrase_env: str):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    password = os.environ.get(passphrase_env, "").encode() if passphrase_env else None
    key = serialization.load_pem_private_key(path.read_bytes(), password=password or None)
    if not isinstance(key, Ed25519PrivateKey):
        raise SystemExit("ERR: the key file is not an Ed25519 private key")
    return key


def _raw_private(key) -> bytes:
    from cryptography.hazmat.primitives import serialization

    return key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                             serialization.NoEncryption())


def _snapshot(directory: Path) -> sp.Snapshot:
    try:
        return sp.inspect_package(directory)
    except ValueError as exc:
        raise SystemExit(f"ERR: {exc}")


def cmd_inspect(args) -> int:
    directory = Path(args.package).resolve()
    snapshot = _snapshot(directory)
    print(f"name     {snapshot.name}")
    print(f"digest   {snapshot.digest}")
    print(f"files    {len(snapshot.paths)}")
    for path in snapshot.paths:
        print(f"  {path}")
    print("\nInventory (the bytes a signature covers):")
    sys.stdout.write(snapshot.inventory.decode("utf-8"))
    return 0


def cmd_public_key(args) -> int:
    from cryptography.hazmat.primitives import serialization

    key = _private_key(Path(args.key_file), args.passphrase_env)
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    print(base64.b64encode(raw).decode("ascii"))
    return 0


def cmd_sign(args) -> int:
    directory = Path(args.package).resolve()
    snapshot = _snapshot(directory)
    if not sp._KEY_ID_RE.match(args.key_id):
        raise SystemExit("ERR: --key-id must be 1-64 letters, digits, '.', '_' or '-'")
    signature = sp.sign_inventory(_raw_private(_private_key(Path(args.key_file), args.passphrase_env)),
                                  snapshot.inventory)
    target = directory.parent / f"{snapshot.name}{sp.SIGNATURE_SUFFIX}"
    target.write_text(sp.signature_document(snapshot.name, args.key_id, signature), encoding="utf-8")
    print(f"signed {snapshot.digest} as key {args.key_id}: {target.name}")
    return 0


def cmd_verify(args) -> int:
    directory = Path(args.package).resolve()
    root = directory.parent
    trust = Path(args.trust) if args.trust else root / sp.TRUST_FILE_NAME
    reviews = Path(args.reviews) if args.reviews else root / sp.REVIEWS_FILE_NAME
    # The source label is the one Sage shows for the deployed folder (`skills` by default), not this folder's
    # name, so the verdict and the printed review line match `/skills` wherever the package sits here.
    config = sp.SkillConfig(sources=(sp.SkillSource(args.source, root),), trust_file=trust, reviews_file=reviews)
    catalog = sp.load_catalog(config, include_first_party=False)
    for package in catalog.packages:
        if package.name == directory.name:
            state = "available" if package.admitted else (package.reason or "not available")
            print(f"{package.name}  {package.digest}  provenance {package.provenance}  review {package.review}  "
                  f"{state}")
            if package.review == sp.REVIEW_REQUIRED:
                print("\nTo approve it after reading every file, add under reviews: in reviews.yaml:")
                print(sp.review_line(package))
            return 0 if package.admitted else 1
    for item in catalog.rejected:
        if item.display_name == directory.name:
            print(f"{item.display_name}  rejected: {item.reason}")
            return 1
    raise SystemExit("ERR: the package was not found among its folder's packages")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    inspect = sub.add_parser("inspect")
    inspect.add_argument("package")
    inspect.set_defaults(func=cmd_inspect)
    public = sub.add_parser("public-key")
    public.add_argument("--key-file", required=True)
    public.add_argument("--passphrase-env", default="")
    public.set_defaults(func=cmd_public_key)
    sign = sub.add_parser("sign")
    sign.add_argument("package")
    sign.add_argument("--key-file", required=True)
    sign.add_argument("--key-id", required=True)
    sign.add_argument("--passphrase-env", default="")
    sign.set_defaults(func=cmd_sign)
    verify = sub.add_parser("verify")
    verify.add_argument("package")
    verify.add_argument("--trust", default="")
    verify.add_argument("--reviews", default="")
    verify.add_argument("--source", default="skills",
                        help="the folder label Sage shows for the package (default: skills, the default folder)")
    verify.set_defaults(func=cmd_verify)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
