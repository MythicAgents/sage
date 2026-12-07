from __future__ import annotations

import sys
from pathlib import Path


SAGE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SAGE_ROOT))

from ssl_bootstrap import configure_sage_ssl_cert_file  # noqa: E402


def test_optional_ca_bootstrap_combines_system_and_custom_trust(tmp_path):
    certs_dir = tmp_path / "certs"
    certs_dir.mkdir()
    system_bundle = tmp_path / "system.pem"
    system_bundle.write_text("SYSTEM-CA", encoding="utf-8")
    (certs_dir / "bundle.pem").write_text("CUSTOM-CA\n", encoding="utf-8")
    environ: dict[str, str] = {}

    selected = configure_sage_ssl_cert_file(
        certs_dir=certs_dir,
        environ=environ,
        system_ca_path=system_bundle,
    )

    combined = certs_dir / "combined-bundle.pem"
    assert selected == str(combined.resolve())
    assert environ == {"SSL_CERT_FILE": str(combined.resolve())}
    assert combined.read_text(encoding="utf-8") == "SYSTEM-CA\nCUSTOM-CA\n"


def test_optional_ca_bootstrap_continues_with_system_defaults_when_custom_bundle_is_absent(tmp_path):
    certs_dir = tmp_path / "certs"
    certs_dir.mkdir()
    (certs_dir / "combined-bundle.pem").write_text("STALE", encoding="utf-8")
    environ: dict[str, str] = {}

    selected = configure_sage_ssl_cert_file(certs_dir=certs_dir, environ=environ)

    assert selected == ""
    assert environ == {}
    assert (certs_dir / "combined-bundle.pem").read_text(encoding="utf-8") == "STALE"


def test_optional_ca_bootstrap_preserves_explicit_operator_configuration(tmp_path):
    certs_dir = tmp_path / "certs"
    certs_dir.mkdir()
    (certs_dir / "bundle.pem").write_text("CUSTOM-CA", encoding="utf-8")
    environ = {"SSL_CERT_FILE": "/operator/explicit.pem"}

    selected = configure_sage_ssl_cert_file(certs_dir=certs_dir, environ=environ)

    assert selected == "/operator/explicit.pem"
    assert environ == {"SSL_CERT_FILE": "/operator/explicit.pem"}
    assert not (certs_dir / "combined-bundle.pem").exists()


# Concurrent and failed refreshes, and the offline suite's own trust. Inputs are distinct public certificates from
# certifi's Mozilla bundle; the reader is httpcore2's default context, the loader Sage's provider clients use.

import errno  # noqa: E402
import io  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
import ssl  # noqa: E402
import subprocess  # noqa: E402
import threading  # noqa: E402

import certifi  # noqa: E402
import pytest  # noqa: E402
from httpcore2._ssl import default_ssl_context  # noqa: E402

import ssl_bootstrap  # noqa: E402


def _public_certificates(count: int) -> list[bytes]:
    found = re.findall(
        rb"-----BEGIN CERTIFICATE-----\n.*?-----END CERTIFICATE-----\n",
        Path(certifi.where()).read_bytes(),
        re.S,
    )
    distinct = list(dict.fromkeys(found))[:count]
    assert len(distinct) == count
    return distinct


def _at_bundle_write(action):
    """Profile hook that runs ``action`` just before this thread's first text write: the bundle's bytes."""

    def hook(_frame, event, function):
        if (
            event == "c_call"
            and getattr(function, "__name__", "") == "write"
            and isinstance(getattr(function, "__self__", None), io.TextIOWrapper)
        ):
            sys.setprofile(None)
            action()

    return hook


def _loads_as_verified_trust(public: Path, expected: bytes) -> bool:
    if public.read_bytes() != expected:
        return False
    try:
        context = default_ssl_context()
    except ssl.SSLError:
        return False
    return context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname


def test_concurrent_refreshes_publish_only_complete_generations(tmp_path, monkeypatch):
    platform_ca, seed, first, second = _public_certificates(4)
    platform = tmp_path / "platform.pem"
    platform.write_bytes(platform_ca)
    customs = []
    for index, certificate in enumerate((seed, first, second)):
        customs.append(tmp_path / f"custom-{index}.pem")
        customs[-1].write_bytes(certificate)
    certs_dir = tmp_path / "certs"
    certs_dir.mkdir()
    public = Path(configure_sage_ssl_cert_file(
        certs_dir=certs_dir, custom_bundle_path=customs[0], system_ca_path=platform, environ={}))
    monkeypatch.setenv("SSL_CERT_FILE", str(public))
    assert _loads_as_verified_trust(public, platform_ca + seed)

    writers = []
    for custom in customs[1:]:
        ready, resume, outcome = threading.Event(), threading.Event(), {}

        def parked(ready=ready, resume=resume):
            ready.set()
            assert resume.wait(10)

        def refresh(custom=custom, parked=parked, outcome=outcome):
            environ: dict[str, str] = {}
            sys.setprofile(_at_bundle_write(parked))
            try:
                outcome["selected"] = configure_sage_ssl_cert_file(
                    certs_dir=certs_dir, custom_bundle_path=custom, system_ca_path=platform, environ=environ)
                outcome["environ"] = environ
            finally:
                sys.setprofile(None)

        thread = threading.Thread(target=refresh, daemon=True)
        writers.append((thread, ready, resume, outcome))
    try:
        for thread, ready, _resume, _outcome in writers:
            thread.start()
            assert ready.wait(10), "writer never reached its bundle write"
        observations = [_loads_as_verified_trust(public, platform_ca + seed)]
        for (thread, _ready, resume, outcome), custom in zip(writers, (first, second)):
            resume.set()
            thread.join(10)
            assert not thread.is_alive()
            assert outcome["selected"] == str(public) and outcome["environ"] == {"SSL_CERT_FILE": str(public)}
            observations.append(_loads_as_verified_trust(public, platform_ca + custom))
    finally:
        for thread, _ready, resume, _outcome in writers:
            resume.set()
            thread.join(10)

    assert observations == [True, True, True]
    assert sorted(path.name for path in certs_dir.iterdir()) == ["combined-bundle.pem"]


def test_failed_refresh_keeps_the_previous_complete_bundle(tmp_path):
    platform_ca, seed, replacement = _public_certificates(3)
    platform = tmp_path / "platform.pem"
    platform.write_bytes(platform_ca)
    certs_dir = tmp_path / "certs"
    certs_dir.mkdir()
    (certs_dir / "bundle.pem").write_bytes(seed)
    public = Path(configure_sage_ssl_cert_file(certs_dir=certs_dir, system_ca_path=platform, environ={}))
    (certs_dir / "bundle.pem").write_bytes(replacement)

    def disk_full():
        raise OSError(errno.ENOSPC, "No space left on device")

    environ: dict[str, str] = {}
    sys.setprofile(_at_bundle_write(disk_full))
    try:
        with pytest.raises(OSError, match="No space left"):
            configure_sage_ssl_cert_file(certs_dir=certs_dir, system_ca_path=platform, environ=environ)
    finally:
        sys.setprofile(None)

    assert environ == {}
    assert public.read_bytes() == platform_ca + seed
    assert sorted(path.name for path in certs_dir.iterdir()) == ["bundle.pem", "combined-bundle.pem"]


def test_published_bundle_has_the_mode_an_in_place_write_gave(tmp_path):
    platform_ca, seed = _public_certificates(2)
    platform = tmp_path / "platform.pem"
    platform.write_bytes(platform_ca)
    certs_dir = tmp_path / "certs"
    certs_dir.mkdir()
    (certs_dir / "bundle.pem").write_bytes(seed)

    reference = tmp_path / "reference.pem"
    reference.write_text("written in place", encoding="utf-8")

    public = Path(configure_sage_ssl_cert_file(certs_dir=certs_dir, system_ca_path=platform, environ={}))
    assert public.stat().st_mode & 0o777 == reference.stat().st_mode & 0o777
    public.chmod(0o640)
    configure_sage_ssl_cert_file(certs_dir=certs_dir, system_ca_path=platform, environ={})
    assert public.stat().st_mode & 0o777 == 0o640


_CHECKOUT_TRUST = {
    str(ssl_bootstrap.DEFAULT_SAGE_CUSTOM_CA_BUNDLE_PATH),
    str(ssl_bootstrap.DEFAULT_SAGE_COMBINED_CA_BUNDLE_PATH),
}
_checkout_opens: list[str] = []
_watching_checkout = threading.Event()


def _record_checkout_open(event, args):
    if event == "open" and _watching_checkout.is_set() and args and str(args[0]) in _CHECKOUT_TRUST:
        _checkout_opens.append(str(args[0]))


def test_offline_tests_use_test_owned_trust_not_the_checkout_certs():
    assert os.environ["SSL_CERT_FILE"] == certifi.where()
    sys.addaudithook(_record_checkout_open)
    _checkout_opens.clear()
    _watching_checkout.set()
    try:
        selected = configure_sage_ssl_cert_file()
        context = default_ssl_context()
    finally:
        _watching_checkout.clear()

    assert selected == certifi.where()
    assert _checkout_opens == []
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname

    child = subprocess.run(
        [sys.executable, "-c",
         "import sys; sys.path.insert(0, sys.argv[1]); import ssl_bootstrap; "
         "print(ssl_bootstrap.configure_sage_ssl_cert_file())", str(SAGE_ROOT)],
        capture_output=True, text=True, timeout=30, check=True,
    )
    assert child.stdout.strip() == certifi.where()
