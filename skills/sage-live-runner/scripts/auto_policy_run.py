#!/usr/bin/env python3
"""Run one autonomous objective on a new channel under a chosen controller policy, and write its run log.

  run --autonomous --prompt TEXT --policy-mode {llm,symbolic,hybrid} --callback N --protocol NAME --log PATH
      [--timeout SECONDS] [--channel-name NAME]

`native_chat.py run` sets no `policy_mode`, so the runtime resolves it from `SAGE_POLICY_MODE` or the default. This
driver creates the channel with the full default config plus `policy_mode` (a partial `config` would replace the
defaults whole) and the BloodHound channel settings, sends the objective once, waits for the request to end, then
reads back the policy the runtime resolved: the `cfg_policy` item the runtime publishes into the channel's
`ai_metadata.channel_metadata`. The runner's request is never taken as the oracle.

As the supervised battery's `prepare` does, the channel carries no model-provider credential: the route's key stays
in the deployment's own `.env.local`. The provider, model and `API_ENDPOINT` come from the environment (or Sage's
`.env` files), and the request is refused if the channel Mythic stored names a different provider, model or route.

The run log is what `grade_auto_run.py` reads (JSON lines): `start` (`at`, `protocol`, `channel`, `callback`,
`task_baseline`, `policy_requested`), one `send` (`at`, `request`, `segment: auto`), and `end` (`at`, `result`,
`status`, `policy_resolved`). `task_baseline` is the highest task display ID before the run, so earlier tasks are
never graded. Prints names, IDs, statuses and the policy only; never a key or a message body.
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("native_chat_for_auto_policy_run", HERE / "native_chat.py")
nc = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = nc
_spec.loader.exec_module(nc)  # type: ignore[union-attr]
_cs_spec = importlib.util.spec_from_file_location(
    "chat_sessions_for_auto_policy_run", HERE.parents[1] / "sage-chat-sessions" / "scripts" / "chat_sessions.py")
cs = importlib.util.module_from_spec(_cs_spec)
sys.modules[_cs_spec.name] = cs
_cs_spec.loader.exec_module(cs)  # type: ignore[union-attr]

POLICY_MODES = ("llm", "symbolic", "hybrid")
BASELINE_Q = "query AutoRunBaseline { task(order_by: {display_id: desc}, limit: 1) { display_id } }"
CHANNEL_Q = "query AutoRunChannel($id: Int!) { chat_channel_by_pk(id: $id) { id ai_metadata } }"
MODEL_CREDENTIALS = ("API_KEY", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")


def _now() -> str:
    return datetime.now(UTC).isoformat()


def policy_metadata(policy_mode: str, base: dict[str, Any] | None = None,
                    extra_config: dict[str, str] | None = None) -> tuple[dict[str, Any], list[str]]:
    """The channel's ai_metadata (the full default config, `extra_config` and `policy_mode`, no model credential)
    and the names of the credentials it left out."""
    if policy_mode not in POLICY_MODES:
        raise ValueError(f"policy_mode must be one of {POLICY_MODES}")
    metadata = copy.deepcopy(base if base is not None else nc.default_ai_metadata())
    config = {**metadata["config"], **(extra_config or {}), "policy_mode": policy_mode}
    dropped = sorted(key for key in MODEL_CREDENTIALS if config.pop(key, None) is not None)
    if config.get("mode") != "auto" or config.get("autonomous_solve") is not True:
        raise ValueError("the base config is not an Auto channel's")
    metadata["config"] = config
    return metadata, dropped


def expected_identity(metadata: dict[str, Any]) -> dict[str, str]:
    """What the stored channel must name before the objective is sent, in native_chat's own normalized form."""
    return {key: str(value) for key, value in nc._chat_runtime_identity_from_metadata(metadata).items()}


def resolved_policy(ai_metadata: Any) -> str | None:
    """The policy the runtime published for the channel, or None when it published none."""
    metadata = json.loads(ai_metadata) if isinstance(ai_metadata, str) else ai_metadata
    items = ((metadata or {}).get("channel_metadata") or {}).get("items") if isinstance(metadata, dict) else None
    for item in items or []:
        if isinstance(item, dict) and item.get("key") == "cfg_policy":
            value = str(item.get("value") or "").strip()
            return value or None
    return None


def run_log(*, start_at: str, protocol: str, callback: int, baseline: int, policy: str, channel: int | None,
            request: int | None, sent_at: str | None, end_at: str, status: str, resolved: str | None,
            result: str) -> list[dict[str, Any]]:
    log: list[dict[str, Any]] = [{"at": start_at, "event": "start", "protocol": protocol, "channel": channel,
                                  "callback": str(callback), "task_baseline": baseline, "policy_requested": policy}]
    if request is not None:
        log.append({"at": sent_at, "event": "send", "request": request, "segment": "auto"})
    log.append({"at": end_at, "event": "end", "result": result, "status": status, "policy_resolved": resolved})
    return log


async def run(args: argparse.Namespace) -> dict[str, Any]:
    client = await nc.login()
    baseline_rows = (await nc.mythic.execute_custom_query(client, BASELINE_Q)).get("task") or []
    baseline = int(baseline_rows[0]["display_id"]) if baseline_rows else 0
    seen: dict[str, Any] = {}

    def sink(event: dict[str, Any]) -> None:
        if event.get("event") == "request_started" and "request" not in seen:
            seen.update(request=int(event["chat_request_id"]), channel=int(event["chat_channel_id"]), sent_at=_now())

    bloodhound, bloodhound_report = cs.bloodhound_channel_config(env_file=args.bloodhound_env,
                                                                 disabled=args.no_bloodhound)
    metadata, dropped = policy_metadata(args.policy_mode, extra_config=bloodhound)
    start_at, status, result_kind, error = _now(), "", "completed", None
    try:
        result = await nc.run_native_chat_turn(
            client, args.prompt, timeout_seconds=args.timeout, channel_name=args.channel_name, metadata=metadata,
            use_prepared_channel=False, progress_sink=sink, expected_runtime_identity=expected_identity(metadata))
        status = str(result.get("status") or "")
        seen.setdefault("channel", int(result["chat_channel_id"]))
        seen.setdefault("request", int(result["chat_request_id"]))
    except Exception as exc:  # the log is written either way; the error is the run's outcome
        result_kind, error = "error", f"{type(exc).__name__}: {exc}"[:400]
    resolved = None
    if seen.get("channel") is not None:
        row = (await nc.mythic.execute_custom_query(client, CHANNEL_Q, variables={"id": seen["channel"]})).get(
            "chat_channel_by_pk") or {}
        resolved = resolved_policy(row.get("ai_metadata"))
    log = run_log(start_at=start_at, protocol=args.protocol, callback=args.callback, baseline=baseline,
                  policy=args.policy_mode, channel=seen.get("channel"), request=seen.get("request"),
                  sent_at=seen.get("sent_at"), end_at=_now(), status=status, resolved=resolved, result=result_kind)
    path = Path(args.log)
    if path.exists():
        raise SystemExit(f"ERR: {path} exists; one log per run")
    path.write_text("".join(json.dumps(e) + "\n" for e in log), encoding="utf-8")
    return {"channel": seen.get("channel"), "request": seen.get("request"), "status": status, "result": result_kind,
            "error": error, "policy_requested": args.policy_mode, "policy_resolved": resolved,
            "policy_identity": resolved == args.policy_mode, "task_baseline": baseline, "log": str(path),
            "identity": expected_identity(metadata), "model_credentials_dropped": dropped, **bloodhound_report}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="one autonomous objective under one policy")
    r.add_argument("--autonomous", action="store_true",
                   help="REQUIRED acknowledgement: the channel is Auto and executes without approval cards")
    r.add_argument("--prompt", required=True)
    r.add_argument("--policy-mode", required=True, choices=POLICY_MODES)
    r.add_argument("--callback", required=True, type=int, help="the foothold callback display ID the grade uses")
    r.add_argument("--protocol", required=True, help="the run series' protocol name, recorded in the log")
    r.add_argument("--log", required=True)
    r.add_argument("--timeout", type=float, default=21600)
    r.add_argument("--channel-name", default=None)
    r.add_argument("--bloodhound-env", default=None)
    r.add_argument("--no-bloodhound", action="store_true")
    args = parser.parse_args(argv)
    if not args.autonomous:
        print(json.dumps({"error": "refused", "reason": "an auto run executes without approval; pass --autonomous"}))
        return 2
    summary = asyncio.run(run(args))
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if summary["result"] == "completed" else 1


if __name__ == "__main__":
    sys.exit(main())
