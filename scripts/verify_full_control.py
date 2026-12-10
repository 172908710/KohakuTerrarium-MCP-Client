"""Read-only acceptance of the full Studio adapter; never submit a mutation.

Run with the bundled runtime and an explicitly selected private control.json.
Only operation names, booleans/counts and static error codes enter the report.
No headers, credentials, session contents or complete MCP URLs are printed.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "control"))

from studio_full import StudioFull
from studio_streams import StudioStreams
from studio_io import StudioIO
from studio_delegation import StudioDelegation

READ_ROUTES = (
    "/api/auth/capabilities", "/api/sessions/open", "/api/sessions/active",
    "/api/runtime/graph", "/api/nodes", "/api/lab/status", "/api/configs/models",
    "/api/catalog/builtins/tools", "/api/catalog/builtins/plugins",
    "/api/catalog/packages", "/api/registry", "/api/extensions/ui",
    "/api/settings/backend-types", "/api/settings/models", "/api/settings/mcp",
    "/api/settings/profiles", "/api/persistence/saved", "/api/app/runtime",
)


def _ok(result):
    if result.isError:
        data = result.structuredContent or {}
        code = data.get("error", {}).get("code", "adapter_error")
        raise RuntimeError("Read-only acceptance failed: " + code)
    return result.structuredContent


async def verify(config):
    full = StudioFull(config)
    discovery = _ok(await full.call("studio_operations", {"limit": 1}))
    if discovery["total"] != 379:
        raise RuntimeError("Pinned registry has an unexpected operation count")
    operations = full.operations
    # All schema closures must remain discoverable without consulting the network.
    for operation in operations.values():
        _ok(await full.call("studio_operation_schema", {"operation_id": operation["id"]}))
    report = {"native_version": full.contract["native_version"],
              "contract_sha256": discovery["contract_sha256"],
              "business_operations": discovery["total"], "schema_discovery_checked": len(operations),
              "business_paths": len({o["path"] for o in operations.values()}),
              "categories": len(discovery["categories"]), "reads": [], "dry_runs": [],
              "native_mutations_sent": False, "model_calls_sent": False}
    for route in READ_ROUTES:
        operation = next((o for o in operations.values() if o["method"] == "GET" and o["path"] == route), None)
        if operation is None:
            raise RuntimeError("Read-only acceptance route missing from registry")
        started = time.monotonic()
        raw = await full.call("studio_read", {"operation_id": operation["id"]})
        # /nodes exists in the API contract but standalone Studio can deliberately
        # return404 when the optional cluster service has not been mounted.
        if raw.isError and route == "/api/nodes" and (raw.structuredContent or {}).get("error", {}).get("http_status") == 404:
            report["reads"].append({"operation_id": operation["id"], "http_status": 404,
                                    "optional_native_cluster_unavailable": True, "content_disclosed": False})
            continue
        data = _ok(raw)
        if data.get("http_status") != 200:
            raise RuntimeError("Read-only native probe did not return 200")
        report["reads"].append({"operation_id": operation["id"], "http_status": 200,
                                "seconds": round(time.monotonic() - started, 3), "content_disclosed": False})
    # Representative destructive actions can be validated without any HTTP send,
    # even when their synthetic identities intentionally do not exist natively.
    for op_id, params in (("replay_delivery", {"session_id": "acceptance-not-a-real-session", "delivery_id": "acceptance-not-a-real-delivery"}),):
        result = _ok(await full.call("studio_action", {"operation_id": op_id, "path": params,
                       "request_id": "acceptance_dryrun_0001"}))
        if result.get("dry_run") is not True or result.get("network_sent") is not False:
            raise RuntimeError("Dry run did not remain local")
        report["dry_runs"].append({"operation_id": op_id, "network_sent": False})
    for provider, tool in ((StudioStreams(config, sanitizer=full._sanitize), "studio_terminal"),
                           (StudioIO(config, sanitizer=full._sanitize), "studio_io")):
        try:
            result = _ok(await provider.call(tool, {"action": "open", "session_id": "acceptance-not-real",
                "creature_id": "acceptance-not-real", "request_id": "acceptance_dryrun_" + tool}))
            if result.get("dry_run") is not True:
                raise RuntimeError("Socket dry run did not remain local")
            report["dry_runs"].append({"tool": tool, "socket_opened": False})
        finally:
            await provider.aclose()
    # Passive graph observation only: no chat/input, terminal or memory build.
    observer = StudioStreams(config, sanitizer=full._sanitize)
    try:
        observed = _ok(await observer.call("studio_watch", {"feed": "runtime_graph", "duration_seconds": 2,
            "max_events": 1, "max_bytes": 65536}))
        report["websocket"] = {"feed": "runtime_graph", "events": len(observed.get("events", [])),
                                "input_sent": False, "closed_after_probe": True,
                                "stop_reason": observed.get("stop_reason")}
    finally:
        await observer.aclose()
    report["success"] = True
    report["live_mutation_validation"] = "Not executed: mutation behavior is fixture/mock tested; no real deletion, credential rotation, model run, memory build, terminal or chat input was sent"
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--control-config", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    args = parser.parse_args()
    try:
        data = asyncio.run(verify(args.control_config.resolve()))
    except Exception:
        # Never print repr/tracebacks from authentication or native API failures.
        print(json.dumps({"success": False, "error": "Read-only full-control acceptance failed; no native mutation was submitted"}))
        raise SystemExit(1) from None
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(data, ensure_ascii=False, indent=2))
