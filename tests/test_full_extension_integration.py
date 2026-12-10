"""Exercise extension dispatch through the real native Starlette MCP app.

Only temporary workspace/control files are used. The installed native app is
imported as code, never started as a server; TestClient keeps ASGI traffic local
and native Studio/credential transports fail closed.
"""
from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from mcp import types
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SECRET = "synthetic_mcp_" + "M" * 40
SAVED_SECRET = "synthetic_previously_saved_" + "S" * 32
NATIVE_TOOLS = {"read", "write", "edit", "multi_edit", "glob", "grep", "tree", "bash", "python",
                "job_status", "job_wait", "job_cancel", "job_promote", "workspaces"}
COMPAT_TOOLS = {"sessions_list", "session_read", "session_history_detail", "session_send",
                "session_message_read", "goals_list", "goal_get", "goal_update", "goal_transition"}
FULL_TOOLS = {"studio_operations", "studio_operation_schema", "studio_read", "studio_action",
              "studio_action_receipt", "studio_secret"}
STREAM_TOOLS = {"studio_watch", "studio_terminal", "studio_memory_build", "studio_io"}
DELEGATE_TOOLS = {"delegation_targets", "delegate", "delegation_send", "delegation_sessions",
                  "delegation_history", "delegation_close", "delegation_register"}


class MemoryVault:
    """Mock secure-storage boundary without DPAPI, Windows state or disk I/O."""

    def __init__(self, *_args):
        self.values = {}
        self.protected = []

    def put(self, value, label=""):
        ref = "testref_" + hashlib.sha256(value.encode()).hexdigest()[:24]
        self.values[ref] = value
        return ref

    def get(self, ref):
        return self.values[ref]

    def protect_response(self, value, sensitive_values=()):
        self.protected.append(value)
        def scrub(item):
            if isinstance(item, str):
                for secret in (*self.values.values(), *sensitive_values):
                    item = item.replace(secret, "[redacted]")
                return item
            if isinstance(item, dict):
                return {scrub(key): scrub(member) for key, member in item.items()}
            if isinstance(item, list):
                return [scrub(member) for member in item]
            return item
        return scrub(value)


@pytest.fixture
def extended(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "control"))
    extension = importlib.import_module("mcp_extension")
    full_module = importlib.import_module("studio_full")
    from kohakuterrarium.api.mcp_tools import create_app
    from kohakuterrarium.mcp_server.config import GlobalToolsConfig
    from kohakuterrarium.mcp_server.workspaces import WorkspaceRegistry

    def forbidden_credentials(*args, **kwargs):
        pytest.fail("integration discovery/dry-run must not acquire Studio credentials")

    async def forbidden_async_network(*args, **kwargs):
        pytest.fail("native Studio/live HTTP is forbidden in extension integration tests")

    def forbidden_sync_network(*args, **kwargs):
        pytest.fail("native Studio/live HTTP is forbidden in extension integration tests")

    monkeypatch.setattr(extension.StudioControl, "_client", forbidden_credentials)
    monkeypatch.setattr(extension.StudioStreams, "_snapshot", forbidden_credentials)
    monkeypatch.setattr(extension.StudioStreams, "_connect", forbidden_async_network)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden_async_network)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden_sync_network)
    vault = MemoryVault()
    monkeypatch.setattr(full_module, "StudioSecretVault", lambda *_args: vault)

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "integration-marker.txt").write_text("synthetic native tree marker", encoding="utf-8")
    registry = WorkspaceRegistry(tmp_path / "workspaces.json")
    registry.add("temporary", workspace)
    control = tmp_path / "control" / "control.json"
    control.parent.mkdir()
    control.write_text(json.dumps({"version": 1, "api_base": "http://127.0.0.1:8001",
        "receipts_db": str(control.parent / "receipts.sqlite3"), "allowed_send": "all_existing",
        "writable_goals": "all_existing", "max_message_bytes": 1048576}), encoding="utf-8")
    def make_app():
        return create_app(GlobalToolsConfig(), secret=SECRET, registry=registry, base_dir=tmp_path)

    app = make_app()
    extension.extend_app(app, control)
    providers = app.state.studio_control_providers
    return SimpleNamespace(app=app, make_app=make_app, extension=extension, providers=providers, vault=vault,
                           workspace=workspace, control=control, root=tmp_path)


class MCPClient:
    def __init__(self, client):
        self.client = client
        self.sequence = 0
        self.headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}

    def rpc(self, method, params=None):
        self.sequence += 1
        response = self.client.post("/mcp/" + SECRET, headers=self.headers,
            json={"jsonrpc": "2.0", "id": self.sequence, "method": method, "params": params or {}})
        assert response.status_code == 200, response.text
        if "application/json" in response.headers.get("content-type", ""):
            payload = response.json()
        else:
            payload = next(json.loads(line[5:].strip()) for line in response.text.splitlines() if line.startswith("data:"))
        assert "error" not in payload, payload
        return payload["result"]

    def initialize(self):
        result = self.rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "synthetic-full-integration", "version": "1"}})
        self.headers["MCP-Protocol-Version"] = result["protocolVersion"]
        response = self.client.post("/mcp/" + SECRET, headers=self.headers,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert response.status_code in {200, 202, 204}, response.text
        return result

    def call(self, name, arguments):
        return self.rpc("tools/call", {"name": name, "arguments": arguments})


def tool_data(result):
    if "structuredContent" in result:
        return result["structuredContent"]
    return json.loads(result["content"][0]["text"])


def test_real_native_app_retains_all_unique_tool_families_and_catalog_without_auth(extended):
    original = extended.app
    assert extended.extension.extend_app(original, extended.control) is original
    assert original.state.studio_control_providers == extended.providers
    with TestClient(original, base_url="http://127.0.0.1:8765") as client:
        mcp = MCPClient(client)
        initialized = mcp.initialize()
        assert "studio_operations" in initialized["instructions"]
        listed = mcp.rpc("tools/list")
        tools = {tool["name"]: tool for tool in listed["tools"]}
        expected = NATIVE_TOOLS | COMPAT_TOOLS | FULL_TOOLS | STREAM_TOOLS | DELEGATE_TOOLS
        assert set(tools) == expected
        assert len(listed["tools"]) == len(expected) == 40
        for name in {"tree", "read", "write", "job_status"}:
            assert "workspace_id" in tools[name]["inputSchema"]["required"]
        for name in FULL_TOOLS | COMPAT_TOOLS | STREAM_TOOLS:
            assert "workspace_id" not in tools[name]["inputSchema"].get("properties", {})
        catalog_result = mcp.call("studio_operations", {"limit": 1})
        assert not catalog_result.get("isError", False), catalog_result
        catalog = tool_data(catalog_result)
        assert catalog["total"] == 379
        assert catalog["next_offset"] == 1
        assert len(catalog["operations"]) == 1
        assert catalog["contract_sha256"]
        assert original.state.workspace_pool._runtimes == {}
    assert not (extended.control.parent / "receipts.sqlite3").exists()


def test_native_workspace_tree_and_workspaces_still_work_before_studio_opens(extended):
    with TestClient(extended.app, base_url="http://127.0.0.1:8765") as client:
        mcp = MCPClient(client)
        mcp.initialize()
        workspaces = tool_data(mcp.call("workspaces", {}))
        assert [row["workspace_id"] for row in workspaces["workspaces"]] == ["temporary"]
        tree = mcp.call("tree", {"workspace_id": "temporary", "path": ".", "depth": 1, "limit": 20})
        assert not tree.get("isError", False), tree
        body = tool_data(tree)
        assert body["workspace_id"] == "temporary"
        assert "integration-marker.txt" in body["output"]
        assert len(extended.app.state.workspace_pool._runtimes) == 1
    assert extended.app.state.workspace_pool._closed
    assert extended.app.state.workspace_pool._runtimes == {}
    assert not (extended.control.parent / "receipts.sqlite3").exists()


def test_full_action_and_delegation_default_dry_run_through_native_dispatch(extended):
    full = extended.providers[1]
    operation = next(op for op in full.operations.values()
                     if op["method"].upper() != "GET" and not op.get("requestBody")
                     and not any(p.get("required") and p.get("in") not in {"path", "header"} for p in op.get("parameters", []))
                     and all(p.get("schema", {}).get("type", "string") == "string"
                             for p in op.get("parameters", []) if p.get("in") == "path"))
    path = {param["name"]: "synthetic-native-id" for param in operation.get("parameters", []) if param.get("in") == "path"}
    with TestClient(extended.app, base_url="http://127.0.0.1:8765") as client:
        mcp = MCPClient(client)
        mcp.initialize()
        result = mcp.call("studio_action", {"operation_id": operation["id"], "path": path, "request_id": "integration_dryrun_01"})
        assert not result.get("isError", False), result
        assert tool_data(result)["dry_run"] is True
        assert tool_data(result)["network_sent"] is False
        delegates = mcp.call("delegate", {"workspace_id": "temporary", "target": "synthetic", "prompt": "never execute", "request_id": "delegate_dryrun_01"})
        assert not delegates.get("isError", False), delegates
        assert tool_data(delegates)["dry_run"] is True
        assert extended.app.state.workspace_pool._runtimes == {}
    assert not list(extended.control.parent.glob("*.sqlite3"))


def test_provider_lifespan_closes_streams_io_and_delegates_before_native_owner(extended, monkeypatch):
    closed = []
    streams, io, delegates = extended.providers[2:]
    stream_module = importlib.import_module("studio_streams")
    socket = SimpleNamespace(closed=False)
    async def close_socket():
        socket.closed = True
    socket.close = close_socket
    terminal = stream_module._Terminal(socket, (SAVED_SECRET,))
    streams._handles["synthetic-owned-terminal"] = terminal
    runtimes = []
    async def seed_owned_resources():
        async def reader():
            await asyncio.Event().wait()
        terminal.task = asyncio.create_task(reader())
        async with extended.app.state.workspace_pool.use("temporary") as runtime:
            runtimes.append(runtime)
    for name, provider in (("streams", streams), ("io", io), ("delegates", delegates)):
        original = provider.aclose
        def wrapper(label, close):
            async def tracked():
                assert not extended.app.state.workspace_pool._closed
                closed.append(label)
                await close()
            return tracked
        monkeypatch.setattr(provider, "aclose", wrapper(name, original))
    with TestClient(extended.app, base_url="http://127.0.0.1:8765") as client:
        MCPClient(client).initialize()
        client.portal.call(seed_owned_resources)
        assert not terminal.task.done()
        assert closed == []
    assert closed == ["streams", "io", "delegates"]
    assert streams._closed and io._closed
    assert socket.closed and terminal.task.done()
    assert terminal.state == "closed" and terminal.secrets == ()
    assert runtimes[0]._closed and runtimes[0].delegation._closing
    assert extended.app.state.workspace_pool._closed


def test_installed_native_delegation_overlap_is_replaced_without_hiding_base_tools(extended):
    app = extended.make_app()
    server = next(route.endpoint for route in app.routes if route.path == "/mcp").manager.app
    native_list = server.request_handlers[types.ListToolsRequest]
    native_names = DELEGATE_TOOLS - {"delegation_register"}
    async def list_with_native_delegation(request):
        result = await native_list(request)
        result.root.tools.extend(types.Tool(name=name, description="native unwrapped delegation",
            inputSchema={"type": "object", "properties": {}}) for name in sorted(native_names))
        return result
    server.request_handlers[types.ListToolsRequest] = list_with_native_delegation
    extended.extension.extend_app(app, extended.control)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        mcp = MCPClient(client)
        mcp.initialize()
        listed = mcp.rpc("tools/list")["tools"]
        tools = {tool["name"]: tool for tool in listed}
        assert len(listed) == len(tools) == 40
        assert NATIVE_TOOLS | DELEGATE_TOOLS <= set(tools)
        for name in {"delegate", "delegation_send", "delegation_close"}:
            assert "request_id" in tools[name]["inputSchema"]["required"]
            assert tools[name]["inputSchema"]["properties"]["dry_run"]["default"] is True
        tree = mcp.call("tree", {"workspace_id": "temporary", "path": ".", "depth": 1})
        assert "integration-marker.txt" in tool_data(tree)["output"]


@pytest.mark.parametrize("tool", ["job_status", "job_wait"])
def test_native_job_readback_scrubs_stored_secrets_in_text_and_structured_content(extended, tool):
    app = extended.make_app()
    server = next(route.endpoint for route in app.routes if route.path == "/mcp").manager.app
    native_call = server.request_handlers[types.CallToolRequest]
    calls = []
    async def call_with_sensitive_job_result(request):
        if request.params.name == tool:
            calls.append(request.params.arguments)
            return types.ServerResult(types.CallToolResult(content=[types.TextContent(type="text",
                text="native job raw output: " + SAVED_SECRET)], structuredContent={
                    "job_id": "synthetic-job", "output": SAVED_SECRET,
                    SAVED_SECRET: {"nested": SAVED_SECRET}, "normal": "retained"}))
        return await native_call(request)
    server.request_handlers[types.CallToolRequest] = call_with_sensitive_job_result
    extended.vault.put(SAVED_SECRET)
    extended.extension.extend_app(app, extended.control)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        mcp = MCPClient(client)
        mcp.initialize()
        result = mcp.call(tool, {"workspace_id": "temporary", "job_id": "synthetic-job"})
        assert not result.get("isError", False), result
        assert SAVED_SECRET not in json.dumps(result)
        assert "[redacted]" in result["content"][0]["text"]
        assert tool_data(result)["normal"] == "retained"
        assert calls == [{"workspace_id": "temporary", "job_id": "synthetic-job"}]


def test_delegation_output_uses_full_vault_sanitizer_callback_over_mcp(extended, monkeypatch):
    full, delegates = extended.providers[1], extended.providers[4]
    assert delegates.sanitizer.__self__ is full
    extended.vault.put(SAVED_SECRET, label="previously stored")

    async def native_history(*args, **kwargs):
        return {SAVED_SECRET: {"message": SAVED_SECRET}, "events": [{"content": SAVED_SECRET}], "normal": "safe"}

    monkeypatch.setattr(delegates, "_call_native", native_history)
    with TestClient(extended.app, base_url="http://127.0.0.1:8765") as client:
        mcp = MCPClient(client)
        mcp.initialize()
        result = mcp.call("delegation_history", {"workspace_id": "temporary", "session_id": "synthetic-session"})
        assert not result.get("isError", False), result
        assert SAVED_SECRET not in json.dumps(result)
        assert tool_data(result)["normal"] == "safe"
        assert extended.vault.protected
    assert not list(extended.control.parent.glob("*.sqlite3"))
