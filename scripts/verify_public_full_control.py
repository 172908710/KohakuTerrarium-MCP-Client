"""Read-only acceptance through an existing, privately saved public MCP endpoint.

No enrollment, mutations, inputs, secret imports, model calls or endpoint URLs
are emitted. Studio action dry-run validates locally without native dispatch.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import httpx
from jsonschema import Draft202012Validator
from kt_mcp_client.config import load
from kt_mcp_client.kt_runtime import KTRuntime

LEGACY_TOOLS = {
    "read", "write", "edit", "multi_edit", "glob", "grep", "tree", "bash", "python",
    "job_status", "job_wait", "job_cancel", "job_promote", "workspaces",
    "sessions_list", "session_read", "session_history_detail", "session_send",
    "session_message_read", "goals_list", "goal_get", "goal_update", "goal_transition",
}


def decode(response):
    response.raise_for_status()
    if "application/json" in response.headers.get("content-type", ""):
        return response.json()
    for line in response.text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    raise ValueError("No MCP response")


def verify(profile_file, report, prior_endpoint_hash=None):
    profile = load(profile_file)
    root = profile_file.parent
    url = KTRuntime(profile, root / "runtime", config_root=root).url()
    if prior_endpoint_hash:
        prior = json.loads(prior_endpoint_hash.read_text(encoding="utf-8"))
        report["endpoint_unchanged"] = hashlib.sha256(url.encode()).hexdigest() == prior["endpoint_sha256"]
        if not report["endpoint_unchanged"]:
            raise ValueError("Endpoint identity changed")
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    with httpx.Client(timeout=35, trust_env=False, follow_redirects=False) as client:
        response = client.post(url, headers=headers, json={"jsonrpc": "2.0", "id": 1,
            "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "full-control-final-readonly-audit", "version": "1"}}})
        init = decode(response)["result"]
        headers["MCP-Protocol-Version"] = init["protocolVersion"]
        if response.headers.get("mcp-session-id"):
            headers["Mcp-Session-Id"] = response.headers["mcp-session-id"]
        client.post(url, headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"}).raise_for_status()
        tools = decode(client.post(url, headers=headers, json={"jsonrpc": "2.0", "id": 2,
            "method": "tools/list", "params": {}}))["result"]["tools"]
        if len(tools) != 40 or not LEGACY_TOOLS <= {tool["name"] for tool in tools}:
            raise ValueError("Unexpected tool surface")
        for tool in tools:
            Draft202012Validator.check_schema(tool["inputSchema"])
        report.update(mcp_tool_count=len(tools), all_23_existing_tools_preserved=True,
                      input_schemas_validated=len(tools))
        sequence = 2

        def call(name, arguments):
            nonlocal sequence
            sequence += 1
            row = {"tool": name, "success": False, "content_disclosed": False}
            if arguments.get("operation_id"):
                row["operation_id"] = arguments["operation_id"]
            report["calls"].append(row)
            result = decode(client.post(url, headers=headers, json={"jsonrpc": "2.0", "id": sequence,
                "method": "tools/call", "params": {"name": name, "arguments": arguments}}))["result"]
            content = result.get("structuredContent")
            if content is None:
                content = json.loads(result["content"][0]["text"])
            if result.get("isError"):
                # Preserve only a closed set of diagnostic values; never echo
                # remote error text, identifiers or arbitrary exception strings.
                status = (content.get("error") or {}).get("http_status")
                row["native_http_status"] = status if type(status) is int else None
                raise ValueError("Read-only tool failed")
            row["success"] = True
            return content

        sessions = call("sessions_list", {"include_closed": False, "limit": 100})
        live = next((row for row in sessions["sessions"] if row.get("is_live") and row.get("runtime_id")), None)
        if live is None:
            raise ValueError("No live graph for read-only topology verification")
        # Stable conversation IDs serve history/Drive, graph IDs serve topology.
        conversation_id = live["conversation_id"]
        runtime_id = live["runtime_id"]
        probes = [
            ("studio_operations", {"limit": 1}),
            ("studio_operation_schema", {"operation_id": "create_drive"}),
            ("studio_read", {"operation_id": "list_session_channels", "path": {"session_id": runtime_id}}),
            ("studio_read", {"operation_id": "list_session_creatures", "path": {"session_id": runtime_id}}),
            ("studio_read", {"operation_id": "list_drives", "path": {"session_id": conversation_id}}),
            ("studio_read", {"operation_id": "get_all_models_route"}),
            ("studio_read", {"operation_id": "list_plugins__get_1d11a98eb626"}),
            ("studio_read", {"operation_id": "list_local__get_9a50e398842f"}),
            ("studio_read", {"operation_id": "list_mcp_servers"}),
            ("session_read", {"session_id": conversation_id, "limit": 1}),
            ("goals_list", {"session_id": conversation_id}),
            ("studio_watch", {"feed": "runtime_graph", "duration_seconds": 2, "max_events": 1}),
            ("delegation_targets", {"workspace_id": profile.workspace_id}),
            ("studio_action", {"operation_id": "replay_delivery",
                "path": {"session_id": "acceptance-not-real", "delivery_id": "acceptance-not-real"},
                "request_id": "final_goal_dryrun_0001"}),
        ]
        for name, arguments in probes:
            value = call(name, arguments)
            if name == "studio_operations":
                if value["total"] != 379:
                    raise ValueError("Unexpected operation count")
                report["business_operation_count"] = 379
            if name == "studio_read":
                if value["http_status"] != 200:
                    raise ValueError("Read did not return 200")
                report["calls"][-1]["http_status"] = 200
            if name == "studio_action":
                if not value["dry_run"] or value["network_sent"]:
                    raise ValueError("Action did not remain a local dry run")
                report["calls"][-1]["network_sent"] = False
    report["success"] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--prior-endpoint-hash-report", type=Path)
    args = parser.parse_args()
    report = {"endpoint_disclosed": False, "native_mutations_sent": False,
              "model_calls_sent": False, "calls": [], "success": False}
    try:
        verify(args.profile.resolve(), report, args.prior_endpoint_hash_report)
    except Exception:
        report["safe_error"] = "Read-only public acceptance did not complete; private diagnostics withheld"
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0 if report["success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
