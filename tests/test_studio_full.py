"""Full-surface adapter tests: synthetic contract, auth, vault and HTTP only.

No installed native contract, credential file, DPAPI state or running Studio is
needed.  Keep the import name normal: studio_full itself imports its sibling
studio_control by that name (other suites load isolated control modules too).
"""
from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import importlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
COOKIE = "synthetic_launch_" + "C" * 32
TOKEN = "synthetic_bearer_" + "T" * 32
ADMIN = "synthetic_admin_" + "A" * 32
PROVIDER = "synthetic_provider_" + "P" * 32
ISSUED = "synthetic_issued_" + "I" * 32


class FakeVault:
    """In-memory encrypted-vault boundary; never invokes Windows or writes files."""

    def __init__(self, config_path=None):
        self.values = {}
        self.labels = {}
        self.get_calls = []
        self.put_calls = []

    def put(self, value, label=""):
        if not isinstance(value, str) or not value or len(value.encode()) > 65536:
            raise ValueError("Invalid synthetic secret")
        ref = "testref_" + hashlib.sha256(value.encode()).hexdigest()[:24]
        self.values[ref] = value
        self.labels[ref] = label
        self.put_calls.append((ref, value))
        return ref

    def get(self, ref):
        self.get_calls.append(ref)
        if ref not in self.values:
            raise ValueError("Unknown synthetic reference")
        return self.values[ref]

    def list_metadata(self):
        return [{"secret_ref": ref, "label": self.labels[ref]} for ref in sorted(self.values)]

    def import_file(self, path, label=""):
        return self.put(Path(path).read_text(encoding="utf-8"), label=label)

    def delete(self, ref):
        self.values.pop(ref, None)
        self.labels.pop(ref, None)


@pytest.fixture
def contract():
    ref = lambda name: {"$ref": "#/components/schemas/" + name}
    path_id = {"in": "path", "name": "widget_id", "required": True, "schema": ref("Identity")}
    return {
        "native_version": "synthetic-test-version",
        "components": {"schemas": {
            "Identity": {"type": "string", "minLength": 1},
            "Enabled": {"type": "boolean"},
            "Limit": {"type": "integer", "minimum": 1, "maximum": 100},
            "Settings": {"type": "object", "properties": {"enabled": ref("Enabled")},
                         "required": ["enabled"], "additionalProperties": False},
            "Mutation": {"type": "object", "properties": {
                "name": {"type": "string", "minLength": 1},
                "revision": {"type": "integer", "minimum": 1},
                "settings": ref("Settings"), "api_key": {"type": "string", "minLength": 8}},
                "required": ["name", "revision", "settings"], "additionalProperties": False},
            "Unused": {"type": "null"},
        }, "requestBodies": {"MutationBody": {"required": True,
            "content": {"application/json": {"schema": ref("Mutation")}}}}},
        "operations": [
            {"id": "widgets_list", "method": "GET", "path": "/api/widgets", "category": "widgets",
             "summary": "Search synthetic widgets", "parameters": [
                 {"in": "query", "name": "limit", "schema": ref("Limit")},
                 {"in": "query", "name": "enabled", "schema": ref("Enabled")},
                 {"in": "query", "name": "tags", "schema": {"type": "array", "items": {"type": "string"}}},
                 {"in": "query", "name": "filter", "schema": {"type": "object"}},
                 {"in": "query", "name": "cursor", "schema": {"type": ["string", "null"]}},
                 {"in": "query", "name": "api_key", "schema": {"type": "string", "minLength": 8}},
             ]},
            {"id": "widgets_get", "method": "GET", "path": "/api/widgets/{widget_id}",
             "category": "widgets", "parameters": [path_id]},
            {"id": "widgets_update", "method": "PATCH", "path": "/api/widgets/{widget_id}",
             "category": "widgets", "parameters": [path_id], "requestBody": {"required": True,
                 "content": {"application/json": {"schema": ref("Mutation")}}}},
            {"id": "widgets_update_ref", "method": "PUT", "path": "/api/widgets/{widget_id}",
             "category": "widgets", "parameters": [path_id],
             "requestBody": {"$ref": "#/components/requestBodies/MutationBody"}},
            {"id": "widgets_delete", "method": "DELETE", "path": "/api/widgets/{widget_id}",
             "category": "widgets", "parameters": [path_id]},
            {"id": "artifacts_get", "method": "GET", "path": "/api/artifacts/{filepath}",
             "category": "artifacts", "parameters": [{"in": "path", "name": "filepath",
                 "required": True, "schema": {"type": "string"}}],
             "path_parameters_allow_slash": {"filepath": True}},
            {"id": "query_required", "method": "GET", "path": "/api/search", "category": "other",
             "parameters": [{"in": "query", "name": "limit", "required": True, "schema": ref("Limit")}]},
            {"id": "form_submit", "method": "POST", "path": "/api/form", "category": "other",
             "requestBody": {"required": True, "content": {"application/x-www-form-urlencoded": {"schema": {"type": "object"}}}}},
            {"id": "header_required", "method": "GET", "path": "/api/header", "category": "other",
             "parameters": [{"in": "header", "name": "X-Unsupported", "required": True, "schema": {"type": "string"}}]},
        ],
    }


@pytest.fixture
def full(tmp_path, monkeypatch, contract):
    # Temporary sys.path change is undone by pytest, unlike global path insertion.
    monkeypatch.syspath_prepend(str(ROOT / "control"))
    module = importlib.import_module("studio_full")
    path = tmp_path / "control" / "control.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"version": 1, "api_base": "http://127.0.0.1:8001",
        "receipts_db": str(path.parent / "receipts.sqlite3"), "allowed_send": "all_existing",
        "writable_goals": "all_existing", "max_message_bytes": 1048576}), encoding="utf-8")
    vault = FakeVault(path)
    snapshots = []
    requests = []
    env = SimpleNamespace(module=module, config_path=path, contract=contract, vault=vault,
                          snapshots=snapshots, requests=requests, handler=None)

    class Snapshot:
        def __init__(self):
            self.headers = {"Cookie": "kt_launch=" + COOKIE, "Authorization": "Bearer " + TOKEN}
            self._studio_secret_values = (COOKIE, TOKEN)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    def client(_control):
        snapshot = Snapshot()
        snapshots.append(snapshot)
        return snapshot

    async def handle(request):
        # Every request, including an accidental unsafe URL, stays in memory.
        requests.append(request)
        if env.handler is not None:
            response = env.handler(request)
            if hasattr(response, "__await__"):
                response = await response
            return response
        return httpx.Response(200, json={"ok": True})

    # A regression that bypasses the supplied MockTransport must fail closed,
    # not contact a user's already-running Studio or any external host.
    async def forbidden_async_network(*args, **kwargs):
        pytest.fail("real async HTTP transport is forbidden in full-surface tests")

    def forbidden_sync_network(*args, **kwargs):
        pytest.fail("real sync HTTP transport is forbidden in full-surface tests")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden_async_network)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden_sync_network)
    monkeypatch.setattr(module.StudioControl, "_client", client)
    # Also replace the constructor, so no future instantiation touches DPAPI.
    monkeypatch.setattr(module, "StudioSecretVault", lambda *_args, **_kwargs: vault)

    def make():
        return module.StudioFull(path, contract=contract, transport=httpx.MockTransport(handle))

    env.make = make
    env.value = make()
    return env


def action_args(**changes):
    args = {"operation_id": "widgets_update", "path": {"widget_id": "native-widget"},
            "body": {"name": "updated", "revision": 3, "settings": {"enabled": True}},
            "request_id": "stable_request_01", "dry_run": False}
    args.update(changes)
    return args


def data(result):
    value = result.structuredContent
    assert json.loads(result.content[0].text) == value
    return value


def call(full, tool, args):
    return asyncio.run(full.value.call(tool, args))


def assert_error(result, code):
    assert result.isError, data(result)
    assert data(result)["error"]["code"] == code


def assert_no_effects(full):
    assert full.requests == []
    assert full.snapshots == []
    assert full.vault.get_calls == []
    assert not full.value.db_path.exists()


def test_six_tools_have_closed_schemas_and_default_dry_run(full):
    tools = {tool.name: tool for tool in full.value.tools()}
    assert set(tools) == {"studio_operations", "studio_operation_schema", "studio_read", "studio_action",
                          "studio_action_receipt", "studio_secret"}
    assert full.value.tool_names == set(tools)
    assert all(tool.inputSchema["additionalProperties"] is False for tool in tools.values())
    assert tools["studio_action"].inputSchema["properties"]["dry_run"]["default"] is True
    assert tools["studio_read"].annotations.readOnlyHint is True
    assert tools["studio_action_receipt"].annotations.readOnlyHint is True
    assert tools["studio_action"].annotations.readOnlyHint is False
    assert all(tool.annotations.openWorldHint is False for tool in tools.values())
    assert_no_effects(full)


def test_discovery_search_category_pagination_and_stable_fingerprint(full):
    result = data(call(full, "studio_operations", {"limit": 2}))
    assert result["total"] == len(full.contract["operations"])
    assert result["native_version"] == "synthetic-test-version"
    assert result["next_offset"] == 2
    second = data(call(full, "studio_operations", {"offset": 2, "limit": 100}))
    assert second["next_offset"] is None
    assert not ({r["operation_id"] for r in result["operations"]} &
                {r["operation_id"] for r in second["operations"]})
    assert result["contract_sha256"] == second["contract_sha256"]
    assert len(result["contract_sha256"]) == 64
    found = data(call(full, "studio_operations", {"category": "widgets", "query": "UPDATE"}))
    assert [r["operation_id"] for r in found["operations"]] == ["widgets_update", "widgets_update_ref"]
    assert found["operations"][0]["mutation"] is True
    assert data(call(full, "studio_operations", {"query": "not-present"}))["total"] == 0
    assert_no_effects(full)


def test_schema_includes_transitive_refs_not_unrelated_components(full):
    result = data(call(full, "studio_operation_schema", {"operation_id": "widgets_update"}))
    assert result["operation"]["requestBody"]["required"] is True
    assert set(result["components"]["schemas"]) == {"Identity", "Mutation", "Settings", "Enabled"}
    assert "$secret_ref" in result["secret_input"]
    query_schema = data(call(full, "studio_operation_schema", {"operation_id": "widgets_list"}))
    assert set(query_schema["components"]["schemas"]) == {"Limit", "Enabled"}
    assert_no_effects(full)


def test_request_body_reference_is_resolved_and_validated(full):
    args = action_args(operation_id="widgets_update_ref", dry_run=True)
    valid = call(full, "studio_action", args)
    assert not valid.isError, data(valid)
    assert data(valid)["schema_valid"] is True
    assert_no_effects(full)
    args["body"]["settings"]["enabled"] = "not-a-boolean"
    assert_error(call(full, "studio_action", args), "invalid_arguments")
    assert_no_effects(full)
    args.pop("body")
    assert_error(call(full, "studio_action", args), "missing_body")
    assert_no_effects(full)


def test_schema_discovery_follows_request_body_reference(full):
    result = data(call(full, "studio_operation_schema", {"operation_id": "widgets_update_ref"}))
    # Either an inlined body or retained requestBodies is fine, but schema
    # discovery must include all native types hidden behind that body reference.
    assert {"Identity", "Mutation", "Settings", "Enabled"} <= set(result["components"]["schemas"])
    assert_no_effects(full)


@pytest.mark.parametrize("explicit", [False, True])
def test_dry_run_default_and_explicit_validate_without_network_or_receipt(full, explicit):
    args = action_args()
    if explicit:
        args["dry_run"] = True
    else:
        args.pop("dry_run")
    result = call(full, "studio_action", args)
    assert not result.isError
    assert data(result)["dry_run"] is True
    assert data(result)["schema_valid"] is True
    assert data(result)["network_sent"] is False
    assert_no_effects(full)
    args["dry_run"] = False
    executed = call(full, "studio_action", args)
    assert data(executed)["state"] == "responded"
    assert len(full.requests) == 1


@pytest.mark.parametrize("tool,args,code", [
    ("studio_read", {"operation_id": "widgets_delete", "path": {"widget_id": "x"}}, "wrong_tool"),
    ("studio_action", {"operation_id": "widgets_list", "request_id": "request_123"}, "wrong_tool"),
    ("studio_read", {"operation_id": "http://evil.invalid/api/widgets"}, "unknown_operation"),
    ("studio_operation_schema", {"operation_id": "/api/widgets"}, "unknown_operation"),
    ("studio_read", {"operation_id": "widgets_get"}, "missing_parameter"),
    ("studio_read", {"operation_id": "query_required"}, "missing_parameter"),
    ("studio_action", {"operation_id": "widgets_update", "path": {"widget_id": "x"}, "request_id": "request_123"}, "missing_body"),
    ("studio_action", {"operation_id": "widgets_delete", "path": {"widget_id": "x"}, "body": {}, "request_id": "request_123"}, "unexpected_body"),
    ("studio_action", {"operation_id": "form_submit", "body": {}, "request_id": "request_123"}, "unsupported_body_type"),
    ("studio_read", {"operation_id": "header_required"}, "unsupported_header"),
    ("studio_read", {"operation_id": "widgets_list", "path": {"extra": "x"}}, "unknown_parameter"),
    ("studio_read", {"operation_id": "widgets_list", "query": {"url": "http://evil.invalid"}}, "unknown_parameter"),
    ("studio_read", {"operation_id": "widgets_list", "url": "http://evil.invalid"}, "invalid_arguments"),
    ("studio_read", {"operation_id": "widgets_list", "headers": {"Cookie": COOKIE}}, "invalid_arguments"),
    ("not_a_tool", {}, "invalid_arguments"),
    ("studio_operations", [], "invalid_arguments"),
    ("studio_action", {"operation_id": "widgets_delete", "request_id": "short"}, "invalid_arguments"),
    ("studio_operations", {"limit": True}, "invalid_arguments"),
    ("studio_operations", {"offset": -1}, "invalid_arguments"),
    ("studio_operations", {"limit": 101}, "invalid_arguments"),
    ("studio_read", {"operation_id": "widgets_list", "max_bytes": 1}, "invalid_arguments"),
])
def test_invalid_calls_fail_before_auth_network_or_journal(full, tool, args, code):
    assert_error(call(full, tool, args), code)
    assert_no_effects(full)


@pytest.mark.parametrize("changes", [
    {"body": {"name": "x", "revision": True, "settings": {"enabled": True}}},
    {"body": {"name": "x", "revision": 1, "settings": {"enabled": "true"}}},
    {"body": {"name": "x", "revision": 1, "settings": {}}},
    {"body": {"name": "x", "revision": 1, "settings": {"enabled": True}, "extra": COOKIE}},
    {"body": {"name": "x", "revision": 0, "settings": {"enabled": True}}},
    {"body": {}}, {"body": None}, {"dry_run": "false"}, {"dry_run": 0},
])
def test_native_body_refs_required_fields_and_strict_boolean_types(full, changes):
    result = call(full, "studio_action", action_args(**changes))
    assert_error(result, "invalid_arguments")
    assert COOKIE not in json.dumps(result.model_dump())
    assert_no_effects(full)


@pytest.mark.parametrize("query", [{"limit": True}, {"limit": 101}, {"enabled": 1}, {"enabled": "false"}])
def test_native_query_refs_validate_before_network(full, query):
    assert_error(call(full, "studio_read", {"operation_id": "widgets_list", "query": query}), "invalid_arguments")
    assert_no_effects(full)


@pytest.mark.parametrize("identity", [".", "..", "../outside", "a/b", "a\\b", "a%2fb", "a?query", "a#fragment", "a\x00", "a\r", "a\n", "http://evil.invalid/x", "//evil.invalid/x"])
def test_single_segment_traversal_and_ssrf_rejected(full, identity):
    result = call(full, "studio_read", {"operation_id": "widgets_get", "path": {"widget_id": identity}})
    assert result.isError, data(result)
    assert_no_effects(full)


@pytest.mark.parametrize("filepath", ["../x", "a/../b", "/absolute", "a//b", "a/./b", "a/", "a/%2e%2e/b", "a\\b"])
def test_slash_enabled_artifacts_still_reject_traversal(full, filepath):
    result = call(full, "studio_read", {"operation_id": "artifacts_get", "path": {"filepath": filepath}})
    assert result.isError, data(result)
    assert_no_effects(full)


def test_fixed_origin_snapshot_and_safe_segment_encoding(full, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://evil.invalid:9999")
    monkeypatch.setenv("HTTPS_PROXY", "http://evil.invalid:9999")
    result = call(full, "studio_read", {"operation_id": "widgets_get", "path": {"widget_id": "snow 雪 +@"}})
    assert not result.isError
    request = full.requests[0]
    assert (request.url.scheme, request.url.host, request.url.port) == ("http", "127.0.0.1", 8001)
    assert request.url.raw_path == b"/api/widgets/snow%20%E9%9B%AA%20%2B%40"
    assert request.headers["cookie"] == "kt_launch=" + COOKIE
    assert request.headers["authorization"] == "Bearer " + TOKEN
    assert len(full.snapshots) == 1
    artifact = call(full, "studio_read", {"operation_id": "artifacts_get", "path": {"filepath": "folder one/雪.txt"}})
    assert not artifact.isError
    assert full.requests[1].url.raw_path == b"/api/artifacts/folder%20one/%E9%9B%AA.txt"
    assert not full.value.db_path.exists()


def test_typed_query_encoding_and_secret_reference_preserve_input(full):
    ref = full.vault.put(PROVIDER, label="provider")
    query = {"enabled": False, "limit": 2, "tags": ["one", "two words"], "filter": {"x": 1},
             "cursor": None, "api_key": {"$secret_ref": ref}}
    args = {"operation_id": "widgets_list", "query": query}
    original = copy.deepcopy(args)
    result = call(full, "studio_read", args)
    assert not result.isError
    assert args == original
    params = full.requests[0].url.params
    assert params["enabled"] == "false" and params["limit"] == "2"
    assert params.get_list("tags") == ["one", "two words"]
    assert json.loads(params["filter"]) == {"x": 1}
    assert "cursor" not in params
    assert params["api_key"] == PROVIDER
    assert PROVIDER not in json.dumps(result.model_dump())
    assert full.vault.get_calls == [ref]
    assert not full.value.db_path.exists()


def test_plaintext_secrets_and_invalid_references_fail_before_network(full):
    args = action_args()
    args["body"]["api_key"] = PROVIDER
    assert_error(call(full, "studio_action", args), "secret_reference_required")
    assert_no_effects(full)
    args["body"]["api_key"] = {"$secret_ref": 123}
    assert_error(call(full, "studio_action", args), "invalid_secret_reference")
    assert_no_effects(full)
    args["body"]["api_key"] = {"$secret_ref": "missing_ref"}
    assert_error(call(full, "studio_action", args), "invalid_arguments")
    assert full.requests == [] and full.snapshots == []
    assert not full.value.db_path.exists()


def test_reference_resolved_then_validated_against_native_string_schema(full):
    ref = full.vault.put("short")
    args = action_args()
    args["body"]["api_key"] = {"$secret_ref": ref}
    assert_error(call(full, "studio_action", args), "invalid_arguments")
    assert full.vault.get_calls == [ref]
    assert full.requests == [] and full.snapshots == []
    assert not full.value.db_path.exists()


def test_action_receipt_stable_dedup_across_instances_and_content_conflict(full):
    args = action_args()
    first = call(full, "studio_action", args)
    assert not first.isError
    receipt = data(first)
    assert receipt["state"] == "responded" and receipt["never_replayed"] is True
    assert receipt["result"]["data"] == {"ok": True}
    reopened = full.make()
    reordered = copy.deepcopy(args)
    reordered["body"] = dict(reversed(list(args["body"].items())))
    repeated = asyncio.run(reopened.call("studio_action", reordered))
    assert data(repeated)["replayed_receipt_only"] is True
    assert data(repeated)["created_at"] == receipt["created_at"]
    changed = copy.deepcopy(args)
    changed["body"]["revision"] = 4
    assert_error(asyncio.run(reopened.call("studio_action", changed)), "idempotency_conflict")
    changed_operation = {"operation_id": "widgets_delete", "path": args["path"],
                         "request_id": args["request_id"], "dry_run": False}
    assert_error(asyncio.run(reopened.call("studio_action", changed_operation)), "idempotency_conflict")
    assert len(full.requests) == len(full.snapshots) == 1
    before = full.value.db_path.read_bytes()
    readback = asyncio.run(reopened.call("studio_action_receipt", {"request_id": args["request_id"]}))
    assert data(readback) == receipt
    assert reopened.db_path.read_bytes() == before
    assert len(full.requests) == 1


def test_two_concurrent_instances_same_request_id_send_exactly_once(full):
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def handler(request):
            entered.set()
            await release.wait()
            return httpx.Response(200, json={"ok": True})

        full.handler = handler
        args = action_args()
        first = asyncio.create_task(full.value.call("studio_action", args))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            second = await asyncio.wait_for(full.make().call("studio_action", copy.deepcopy(args)), 5)
            assert data(second)["state"] == "pending"
            assert data(second)["replayed_receipt_only"] is True
        finally:
            release.set()
            final = await asyncio.wait_for(first, 5)
        assert data(final)["state"] == "responded"
        assert len(full.requests) == len(full.snapshots) == 1
    asyncio.run(run())


def test_timeout_records_uncertain_without_auto_resend_or_exception_leak(full):
    def timeout(request):
        raise httpx.ReadTimeout("Cookie " + COOKIE + " " + TOKEN, request=request)

    full.handler = timeout
    first = call(full, "studio_action", action_args())
    assert first.isError
    assert data(first)["state"] == "uncertain"
    assert data(first)["result"]["error"]["code"] == "native_outcome_unknown"
    assert COOKIE not in json.dumps(first.model_dump()) and TOKEN not in json.dumps(first.model_dump())
    repeated = asyncio.run(full.make().call("studio_action", action_args()))
    assert data(repeated)["state"] == "uncertain"
    assert data(repeated)["replayed_receipt_only"] is True
    assert len(full.requests) == 1


def test_cancelled_action_persists_uncertain_and_receipt_never_resends(full):
    async def run():
        entered = asyncio.Event()
        block = asyncio.Event()

        async def handler(request):
            entered.set()
            await block.wait()
            return httpx.Response(200, json={"ok": True})

        full.handler = handler
        task = asyncio.create_task(full.value.call("studio_action", action_args()))
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        reopened = full.make()
        receipt = await reopened.call("studio_action_receipt", {"request_id": "stable_request_01"})
        assert data(receipt)["state"] == "uncertain"
        assert data(receipt)["result"]["error"]["code"] == "cancelled"
        replay = await reopened.call("studio_action", action_args())
        assert data(replay)["state"] == "uncertain"
        assert data(replay)["replayed_receipt_only"] is True
        assert len(full.requests) == 1
    asyncio.run(run())


@pytest.mark.parametrize("status,admin,code,state", [
    (401, False, "studio_auth_required", "rejected"),
    (403, False, "studio_auth_required", "rejected"),
    (401, True, "studio_admin_required", "rejected"),
    (403, True, "studio_admin_required", "rejected"),
    (409, False, "native_http_error", "rejected"),
    (500, False, "native_http_error", "uncertain"),
    (302, False, "native_http_error", "uncertain"),
])
def test_static_http_errors_scrub_bodies_headers_and_keys_without_retry(full, status, admin, code, state):
    full.handler = lambda request: httpx.Response(status,
        headers={"X-Auth-Required": "admin" if admin else "launch", "Set-Cookie": "kt_launch=" + COOKIE,
                 "Location": "https://evil.invalid/" + TOKEN},
        json={COOKIE: {"message": TOKEN, "api_key": ISSUED}})
    read = call(full, "studio_read", {"operation_id": "widgets_list"})
    assert_error(read, code)
    assert not full.value.db_path.exists()
    mutation = call(full, "studio_action", action_args())
    assert mutation.isError and data(mutation)["state"] == state
    assert data(mutation)["result"]["error"]["code"] == code
    for result in (read, mutation):
        raw = json.dumps(result.model_dump())
        assert all(secret not in raw for secret in (COOKIE, TOKEN, ISSUED))
        assert "evil.invalid" not in raw and "Set-Cookie" not in raw
    repeated = call(full, "studio_action", action_args())
    assert data(repeated)["replayed_receipt_only"] is True
    assert len(full.requests) == 2  # one GET and one mutation, never a redirect/retry
    assert full.vault.put_calls == []


def test_admin_reference_header_only_and_native_gate_remains_authoritative(full):
    ref = full.vault.put(ADMIN, label="admin")
    full.handler = lambda request: httpx.Response(401, headers={"X-Auth-Required": "admin"}, text=ADMIN)
    result = call(full, "studio_action", action_args(admin_secret_ref=ref))
    assert data(result)["state"] == "rejected"
    assert data(result)["result"]["error"]["code"] == "studio_admin_required"
    assert full.requests[0].headers["x-admin-token"] == ADMIN
    assert full.requests[0].headers["authorization"] == "Bearer " + TOKEN
    assert ADMIN not in json.dumps(result.model_dump())
    assert ADMIN.encode() not in full.value.db_path.read_bytes()


def test_per_call_bearer_and_session_refs_replace_not_duplicate_snapshot_headers(full):
    bearer = full.vault.put(ISSUED, label="native bearer")
    session = full.vault.put(PROVIDER, label="native session")
    # HTTPX snapshots normalize names to lowercase; test replacement against
    # this real Headers shape instead of only the fixture's uppercase dict.
    async def run():
        full.handler = lambda request: httpx.Response(200, json={"echo": [ISSUED, PROVIDER]})
        original_client = full.value.control._client
        def normalized():
            snapshot = original_client()
            snapshot.headers = httpx.Headers(snapshot.headers)
            snapshot.headers["cookie"] += "; kt_session=old-synthetic-session"
            return snapshot
        full.value.control._client = normalized
        result = await full.value.call("studio_read", {"operation_id": "widgets_list",
            "bearer_secret_ref": bearer, "session_secret_ref": session})
        assert not result.isError, data(result)
        request = full.requests[0]
        assert request.headers.get_list("authorization") == ["Bearer " + ISSUED]
        assert request.headers.get_list("cookie") == ["kt_launch=" + COOKIE + "; kt_session=" + PROVIDER]
        assert full.snapshots[0].headers["authorization"] == "Bearer " + TOKEN
        assert full.snapshots[0].headers["cookie"].endswith("kt_session=old-synthetic-session")
        assert ISSUED not in json.dumps(result.model_dump()) and PROVIDER not in json.dumps(result.model_dump())
        # Overrides belong only to one call, never to desktop credentials.
        restored = await full.value.call("studio_read", {"operation_id": "widgets_list"})
        assert not restored.isError
        assert full.requests[1].headers["authorization"] == "Bearer " + TOKEN
    asyncio.run(run())
    assert not full.value.db_path.exists()


@pytest.mark.parametrize("argument,value", [
    ("bearer_secret_ref", "bad\rheader"), ("bearer_secret_ref", "bad\nheader"),
    ("session_secret_ref", "bad;cookie"), ("session_secret_ref", "bad,cookie"),
    ("session_secret_ref", "bad cookie"), ("session_secret_ref", "bad\x00cookie"),
])
def test_invalid_auth_reference_values_never_reach_transport(full, argument, value):
    ref = full.vault.put(value)
    result = call(full, "studio_read", {"operation_id": "widgets_list", argument: ref})
    assert_error(result, "invalid_secret_reference")
    assert value not in json.dumps(result.model_dump())
    assert full.requests == []
    assert not full.value.db_path.exists()


def test_login_set_cookie_becomes_local_reference_and_can_be_reused(full):
    session_value = "synthetic-session-" + "S" * 32
    async def run():
        full.handler = lambda request: httpx.Response(200, json={"logged_in": True, "message": session_value,
            session_value: {"nested": session_value}}, headers=[
            ("Set-Cookie", "kt_session=" + session_value + "; HttpOnly; SameSite=strict; Path=/"),
            ("Set-Cookie", "unrelated=not-an-auth-cookie; Path=/"),
        ])
        login = await full.value.call("studio_action", action_args())
        assert not login.isError, data(login)
        output = data(login)["result"]
        assert set(output["response_cookie_refs"]) == {"kt_session"}
        ref = output["response_cookie_refs"]["kt_session"]["$secret_ref"]
        assert full.vault.get(ref) == session_value
        assert session_value not in json.dumps(login.model_dump())
        assert session_value.encode() not in full.value.db_path.read_bytes()
        full.handler = lambda request: httpx.Response(200, json={"echo": session_value})
        followup = await full.value.call("studio_read", {"operation_id": "widgets_list", "session_secret_ref": ref})
        assert not followup.isError, data(followup)
        assert full.requests[1].headers.get_list("cookie") == ["kt_launch=" + COOKIE + "; kt_session=" + session_value]
        assert data(followup)["data"]["echo"] == "[redacted]"
        assert full.snapshots[1].headers["Cookie"] == "kt_launch=" + COOKIE
    asyncio.run(run())


def test_generated_response_token_reference_reused_as_bearer_then_receipt_stays_reference(full):
    full.handler = lambda request: httpx.Response(200, json={"access_token": ISSUED})
    generated = call(full, "studio_action", action_args())
    ref = data(generated)["result"]["data"]["access_token"]["$secret_ref"]
    assert full.vault.get(ref) == ISSUED
    full.handler = lambda request: httpx.Response(200, json={"echo": ISSUED})
    reused = call(full, "studio_read", {"operation_id": "widgets_list", "bearer_secret_ref": ref})
    assert not reused.isError, data(reused)
    assert full.requests[1].headers["authorization"] == "Bearer " + ISSUED
    assert data(reused)["data"]["echo"] == "[redacted]"
    receipt = call(full, "studio_action_receipt", {"request_id": "stable_request_01"})
    assert data(receipt)["result"]["data"]["access_token"]["$secret_ref"] == ref
    assert ISSUED not in json.dumps(receipt.model_dump())
    assert ISSUED.encode() not in full.value.db_path.read_bytes()


def test_success_scrubs_credentials_even_as_keys_and_vaults_new_token(full):
    provider_ref = full.vault.put(PROVIDER, label="provider")
    admin_ref = full.vault.put(ADMIN, label="admin")
    full.handler = lambda request: httpx.Response(200, json={
        COOKIE: {"value": TOKEN}, "echo": [PROVIDER, ADMIN], "access_token": ISSUED,
        "normal": "safe content", "nested": {"token_id": "public-id", "has_token": True},
        "note": "Bearer " + ISSUED,
    }, headers={"Set-Cookie": "kt_launch=" + COOKIE})
    args = action_args(admin_secret_ref=admin_ref)
    args["body"]["api_key"] = {"$secret_ref": provider_ref}
    original = copy.deepcopy(args)
    result = call(full, "studio_action", args)
    assert not result.isError
    assert args == original
    payload = data(result)["result"]["data"]
    issued_ref = payload["access_token"]["$secret_ref"]
    assert full.vault.get(issued_ref) == ISSUED
    assert payload["access_token"]["redacted"] is True
    assert payload["normal"] == "safe content"
    assert payload["nested"] == {"token_id": "public-id", "has_token": True}
    assert json.loads(full.requests[0].content)["api_key"] == PROVIDER
    for raw in (json.dumps(result.model_dump()), full.value.db_path.read_bytes().decode("latin1")):
        assert all(secret not in raw for secret in (COOKIE, TOKEN, PROVIDER, ADMIN, ISSUED))
    with sqlite3.connect(full.value.db_path) as db:
        stored = db.execute("SELECT result_json FROM studio_api_receipts").fetchone()[0]
    assert json.loads(stored)["data"]["access_token"]["$secret_ref"] == issued_ref
    again = call(full, "studio_action_receipt", {"request_id": args["request_id"]})
    assert data(again) == data(result)
    assert len(full.requests) == 1


@pytest.mark.parametrize("secret", [COOKIE, TOKEN])
@pytest.mark.parametrize("mutation", [False, True])
def test_image_label_does_not_allow_active_credentials_into_base64_or_receipts(full, secret, mutation):
    raw_image = b"\x89PNG\r\n\x1a\nsynthetic metadata:" + secret.encode()
    full.handler = lambda request: httpx.Response(200, content=raw_image, headers={"Content-Type": "image/png"})
    result = call(full, "studio_action" if mutation else "studio_read",
                  action_args() if mutation else {"operation_id": "widgets_list"})
    if mutation:
        assert result.isError and data(result)["state"] == "uncertain"
        assert data(result)["result"]["error"]["code"] == "sensitive_binary_response"
        assert secret.encode() not in full.value.db_path.read_bytes()
        assert base64.b64encode(raw_image) not in full.value.db_path.read_bytes()
        replay = call(full, "studio_action", action_args())
        assert data(replay)["replayed_receipt_only"] is True
    else:
        assert_error(result, "sensitive_binary_response")
        assert not full.value.db_path.exists()
    assert secret not in json.dumps(result.model_dump())
    assert base64.b64encode(raw_image).decode() not in json.dumps(result.model_dump())
    assert len(full.requests) == 1


def test_image_screening_uses_vault_protector_for_previously_saved_secret(full, monkeypatch):
    full.vault.put(PROVIDER)
    def protector(value, sensitive_values=()):
        for secret in (*full.vault.values.values(), *sensitive_values):
            value = value.replace(secret, "[redacted]")
        return value
    monkeypatch.setattr(full.vault, "protect_response", protector, raising=False)
    raw_image = b"\x89PNG-metadata:" + PROVIDER.encode()
    full.handler = lambda request: httpx.Response(200, content=raw_image, headers={"Content-Type": "image/png"})
    result = call(full, "studio_read", {"operation_id": "widgets_list"})
    assert_error(result, "sensitive_binary_response")
    assert PROVIDER not in json.dumps(result.model_dump())
    assert not full.value.db_path.exists()


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "utf-16-be", "latin-1"])
@pytest.mark.parametrize("mutation", [False, True])
def test_image_screens_nonascii_secret_bytes_before_inline_or_receipt(full, monkeypatch, encoding, mutation):
    secret = "pässwörd-123"
    full.vault.put(secret)
    # Exercise the production vault byte-screening seam with synthetic entries;
    # never open real DPAPI storage or private client state.
    from studio_secret_vault import StudioSecretVault
    vault = object.__new__(StudioSecretVault)
    from contextlib import nullcontext
    monkeypatch.setattr(vault, "_locked", nullcontext)
    monkeypatch.setattr(vault, "_load", lambda: {"synthetic": {"value": secret}})
    monkeypatch.setattr(full.vault, "contains_secret_bytes", vault.contains_secret_bytes, raising=False)
    raw_image = b"\x89PNG-odd-byte-metadata:" + secret.encode(encoding)
    full.handler = lambda request: httpx.Response(200, content=raw_image, headers={"Content-Type": "image/png"})
    args = action_args() if mutation else {"operation_id": "widgets_list"}
    result = call(full, "studio_action" if mutation else "studio_read", args)
    if mutation:
        assert result.isError and data(result)["state"] == "uncertain"
        assert data(result)["result"]["error"]["code"] == "sensitive_binary_response"
        raw_receipts = full.value.db_path.read_bytes()
        assert secret.encode(encoding) not in raw_receipts
        assert base64.b64encode(raw_image) not in raw_receipts
        assert data(call(full, "studio_action", args))["replayed_receipt_only"] is True
    else:
        assert_error(result, "sensitive_binary_response")
        assert not full.value.db_path.exists()
    assert base64.b64encode(raw_image).decode() not in json.dumps(result.model_dump())
    assert len(full.requests) == 1


def test_nonsecret_image_still_returns_exact_bounded_base64(full):
    raw_image = b"\x89PNG\r\n\x1a\nsynthetic harmless bytes"
    full.handler = lambda request: httpx.Response(200, content=raw_image, headers={"Content-Type": "image/png"})
    result = call(full, "studio_read", {"operation_id": "widgets_list"})
    assert not result.isError
    assert base64.b64decode(data(result)["data"]["image_base64"]) == raw_image
    assert not full.value.db_path.exists()


def test_env_and_headers_allow_nonsecrets_but_require_refs_for_sensitive_descendants(full):
    op = {"id": "environment_update", "method": "PUT", "path": "/api/environment", "category": "settings",
          "requestBody": {"required": True, "content": {"application/json": {"schema": {
              "type": "object", "properties": {"env": {"type": "object", "additionalProperties": {"type": "string"}},
                  "headers": {"type": "object", "additionalProperties": {"type": "string"}}},
              "required": ["env", "headers"], "additionalProperties": False}}}}}
    full.value.operations[op["id"]] = op
    ref = full.vault.put(PROVIDER)
    args = {"operation_id": op["id"], "request_id": "environment_request_01", "dry_run": False,
            "body": {"env": {"LANG": "C.UTF-8", "API_TOKEN": {"$secret_ref": ref}},
                     "headers": {"Accept": "application/json", "Authorization": {"$secret_ref": ref}}}}
    full.handler = lambda request: httpx.Response(200, json={"env": {"LANG": "C.UTF-8", "API_TOKEN": ISSUED},
        "headers": {"Accept": "application/json", "Authorization": ISSUED}})
    result = call(full, "studio_action", args)
    assert not result.isError, data(result)
    sent = json.loads(full.requests[0].content)
    assert sent["env"] == {"LANG": "C.UTF-8", "API_TOKEN": PROVIDER}
    assert sent["headers"] == {"Accept": "application/json", "Authorization": PROVIDER}
    received = data(result)["result"]["data"]
    assert received["env"]["LANG"] == "C.UTF-8"
    assert received["headers"]["Accept"] == "application/json"
    assert full.vault.get(received["env"]["API_TOKEN"]["$secret_ref"]) == ISSUED
    assert full.vault.get(received["headers"]["Authorization"]["$secret_ref"]) == ISSUED
    assert PROVIDER not in json.dumps(result.model_dump()) and ISSUED not in json.dumps(result.model_dump())
    plaintext = copy.deepcopy(args)
    plaintext["request_id"] = "environment_request_02"
    plaintext["body"]["env"]["API_TOKEN"] = PROVIDER
    assert_error(call(full, "studio_action", plaintext), "secret_reference_required")
    assert len(full.requests) == 1


def test_config_snapshot_is_vaulted_as_credential_bearing_content(full):
    full.handler = lambda request: httpx.Response(200, json={"config_snapshot": ISSUED, "ordinary": "safe"})
    result = call(full, "studio_read", {"operation_id": "widgets_list"})
    assert not result.isError
    assert full.vault.get(data(result)["data"]["config_snapshot"]["$secret_ref"]) == ISSUED
    assert ISSUED not in json.dumps(result.model_dump())
    assert not full.value.db_path.exists()


def test_optional_vault_response_protection_scrubs_previously_stored_values(full, monkeypatch):
    full.vault.put(PROVIDER, label="previously saved")
    protected = []

    def protect_response(value, sensitive_values=()):
        protected.append(tuple(sensitive_values))
        def scrub(item):
            if isinstance(item, str):
                for secret in (*full.vault.values.values(), *sensitive_values):
                    item = item.replace(secret, "[redacted]")
                return item
            if isinstance(item, dict):
                return {scrub(key): scrub(member) for key, member in item.items()}
            if isinstance(item, list):
                return [scrub(member) for member in item]
            return item
        return scrub(value)

    monkeypatch.setattr(full.vault, "protect_response", protect_response, raising=False)
    full.handler = lambda request: httpx.Response(200, json={PROVIDER: {"normal": PROVIDER}, "safe": "native data"})
    result = call(full, "studio_read", {"operation_id": "widgets_list"})
    assert not result.isError, data(result)
    assert PROVIDER not in json.dumps(result.model_dump())
    assert data(result)["data"]["safe"] == "native data"
    assert len(protected) == 1
    assert COOKIE in protected[0] and TOKEN in protected[0]
    assert not full.value.db_path.exists()


def test_secure_storage_failure_redacts_response_instead_of_leaking(full, monkeypatch):
    full.handler = lambda request: httpx.Response(200, json={"password": ISSUED})
    def unavailable(*args, **kwargs):
        raise OSError("synthetic unavailable " + ISSUED)
    monkeypatch.setattr(full.vault, "put", unavailable)
    result = call(full, "studio_read", {"operation_id": "widgets_list"})
    assert not result.isError
    assert ISSUED not in json.dumps(result.model_dump())
    assert "redacted" in data(result)["data"]["password"]
    assert not full.value.db_path.exists()


def test_secret_import_list_and_forget_expose_metadata_only(full, tmp_path):
    selected = tmp_path / "explicit-selected-secret.txt"
    selected.write_text(PROVIDER, encoding="utf-8")
    imported = call(full, "studio_secret", {"action": "import_file", "path": str(selected), "label": "provider"})
    assert not imported.isError
    ref = data(imported)["secret_ref"]
    assert data(imported)["encrypted_current_user"] is True
    assert data(imported)["values_disclosed"] is False
    assert full.vault.get(ref) == PROVIDER
    assert full.vault.put(PROVIDER, label="provider") == ref
    listed = call(full, "studio_secret", {"action": "list"})
    assert data(listed)["secrets"] == [{"secret_ref": ref, "label": "provider"}]
    forgotten = call(full, "studio_secret", {"action": "forget", "secret_ref": ref})
    assert data(forgotten) == {"forgotten_locally": True, "native_credential_revoked": False}
    assert data(call(full, "studio_secret", {"action": "list"}))["secrets"] == []
    for result in (imported, listed, forgotten):
        assert PROVIDER not in json.dumps(result.model_dump())
    assert full.requests == [] and full.snapshots == []
    assert not full.value.db_path.exists()


@pytest.mark.parametrize("args,code", [
    ({"action": "import_file"}, "missing_parameter"),
    ({"action": "forget"}, "missing_parameter"),
    ({"action": "get", "secret_ref": "testref"}, "invalid_arguments"),
    ({"action": "list", "value": PROVIDER}, "invalid_arguments"),
])
def test_secret_invalid_operations_do_not_open_credentials_or_network(full, args, code):
    assert_error(call(full, "studio_secret", args), code)
    assert_no_effects(full)


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_input_rejected_before_vault_auth_or_network(full, number):
    args = action_args(body={"name": "n", "revision": number, "settings": {"enabled": True}})
    assert_error(call(full, "studio_action", args), "invalid_arguments")
    assert_no_effects(full)
    # This native query schema allows arbitrary object members: only the tool's
    # strict JSON serialization guard can reject a nonfinite nested number.
    permissive = {"operation_id": "widgets_list", "query": {"filter": {"score": number}}}
    assert_error(call(full, "studio_read", permissive), "invalid_arguments")
    assert_no_effects(full)


def test_large_input_rejected_before_secret_lookup_or_network(full):
    args = action_args(body={"name": "x" * (full.module.MAX_REQUEST + 1), "revision": 1,
                             "settings": {"enabled": True}, "api_key": {"$secret_ref": "not-opened"}})
    assert_error(call(full, "studio_action", args), "request_too_large")
    assert_no_effects(full)


@pytest.mark.parametrize("kind,expected", [("large", "response_too_large"), ("invalid_json", "native_protocol_error")])
def test_bounded_and_invalid_responses_do_not_disclose_raw_body(full, kind, expected):
    if kind == "large":
        full.handler = lambda request: httpx.Response(200, text=TOKEN * 100)
    else:
        full.handler = lambda request: httpx.Response(200, content=("not-json " + TOKEN).encode(),
                                                     headers={"Content-Type": "application/json"})
    result = call(full, "studio_read", {"operation_id": "widgets_list", "max_bytes": 1024})
    assert_error(result, expected)
    assert TOKEN not in json.dumps(result.model_dump())
    assert len(full.requests) == 1
    assert not full.value.db_path.exists()


@pytest.mark.parametrize("raw", [b"NaN", b"Infinity", b"-Infinity", b'{"nested":[NaN]}'])
def test_nonfinite_native_json_is_protocol_error_not_a_success(full, raw):
    full.handler = lambda request: httpx.Response(200, content=raw, headers={"Content-Type": "application/json"})
    result = call(full, "studio_read", {"operation_id": "widgets_list"})
    assert_error(result, "native_protocol_error")
    assert len(full.requests) == 1
    assert not full.value.db_path.exists()


@pytest.mark.parametrize("filepath", ["a/../../widgets", "a/%2fwidgets", "a/%252fwidgets", "a/b?x=1", "a/b#x", "a/\x00b", "a/\rb", "a/\nb", "a\\b/c"])
def test_artifact_parameters_never_switch_to_another_native_route(full, filepath):
    result = call(full, "studio_read", {"operation_id": "artifacts_get", "path": {"filepath": filepath}})
    assert result.isError, data(result)
    assert_no_effects(full)


def test_repeated_references_cached_and_incrementally_bounded_before_allocation(full, monkeypatch):
    monkeypatch.setattr(full.module, "MAX_REQUEST", 4096)
    ref = full.vault.put("synthetic-large-" + "x" * 1024)
    full.value.operations["widgets_update"]["requestBody"] = {"required": True,
        "content": {"application/json": {"schema": {"type": "array"}}}}
    args = action_args(body=[{"$secret_ref": ref}] * 40)
    result = call(full, "studio_action", args)
    assert_error(result, "request_too_large")
    assert full.vault.get_calls == [ref]
    assert full.requests == [] and full.snapshots == []
    assert not full.value.db_path.exists()


def test_reference_count_limit_is_bounded_even_for_tiny_values(full):
    ref = full.vault.put("v")
    full.value.operations["widgets_update"]["requestBody"] = {"required": True,
        "content": {"application/json": {"schema": {"type": "array"}}}}
    result = call(full, "studio_action", action_args(body=[{"$secret_ref": ref}] * 257))
    assert_error(result, "request_too_large")
    assert full.vault.get_calls == [ref] and not full.requests
    assert not full.value.db_path.exists()


def test_reference_budget_shared_across_query_and_body(full, monkeypatch):
    monkeypatch.setattr(full.module, "MAX_REQUEST", 1800)
    ref = full.vault.put("x" * 1000)
    full.value.operations["widgets_update"]["parameters"].append(
        {"in": "query", "name": "api_key", "schema": {"type": "string"}})
    args = action_args(query={"api_key": {"$secret_ref": ref}})
    args["body"]["api_key"] = {"$secret_ref": ref}
    assert_error(call(full, "studio_action", args), "request_too_large")
    assert full.vault.get_calls == [ref] and not full.requests
    assert not full.value.db_path.exists()


@pytest.mark.parametrize("mutation", [False, True])
def test_encoded_response_refused_before_decompression_or_body_iteration(full, mutation):
    consumed = []
    class EncodedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            consumed.append(True)
            yield b"synthetic encoded data must not be iterated"
    full.handler = lambda request: httpx.Response(200, stream=EncodedStream(),
        headers={"Content-Encoding": "gzip", "Content-Type": "text/plain"})
    args = action_args() if mutation else {"operation_id": "widgets_list"}
    result = call(full, "studio_action" if mutation else "studio_read", args)
    assert consumed == []
    assert full.requests[0].headers["accept-encoding"] == "identity"
    if mutation:
        assert result.isError and data(result)["state"] == "uncertain"
        assert data(result)["result"]["error"]["code"] == "encoded_response_refused"
        assert data(call(full, "studio_action", args))["replayed_receipt_only"]
    else:
        assert_error(result, "encoded_response_refused")
    assert len(full.requests) == 1


def test_mutation_image_journals_only_artifact_digest_and_never_base64(full):
    raw_image = b"\x89PNG-harmless-metadata"
    full.handler = lambda request: httpx.Response(200, content=raw_image, headers={"Content-Type": "image/png"})
    result = call(full, "studio_action", action_args())
    assert not result.isError
    image = data(result)["result"]["data"]["image_base64"]
    assert image["artifact_omitted"] is True
    assert image["base64_sha256"] == hashlib.sha256(base64.b64encode(raw_image)).hexdigest()
    assert base64.b64encode(raw_image) not in full.value.db_path.read_bytes()
    assert data(call(full, "studio_action", action_args()))["replayed_receipt_only"]
    assert len(full.requests) == 1


def test_large_mutation_result_compacted_and_receipt_cap_preserves_no_replay(full, monkeypatch):
    monkeypatch.setattr(full.module, "MAX_RECEIPT_RESULT", 1024)
    full.handler = lambda request: httpx.Response(200, json={"output": "a" * 3000})
    args = action_args()
    result = call(full, "studio_action", args)
    assert data(result)["result"]["result_omitted"] is True
    with sqlite3.connect(full.value.db_path) as db:
        assert len(db.execute("SELECT result_json FROM studio_api_receipts").fetchone()[0].encode()) <= 1024
    monkeypatch.setattr(full.module, "MAX_RECEIPTS", 1)
    refusal = call(full, "studio_action", action_args(request_id="another_request_01"))
    assert_error(refusal, "receipts_full")
    assert data(call(full, "studio_action", args))["replayed_receipt_only"]
    assert len(full.requests) == 1


def test_pending_receipts_reserve_result_capacity_before_any_native_send(full, monkeypatch):
    monkeypatch.setattr(full.module, "MAX_RECEIPT_RESULT", 65536)
    monkeypatch.setattr(full.module, "MAX_RECEIPTS_DB", 65536)
    assert full.value._begin("reserved_request_01", "digest", "widgets_update")
    refusal = call(full, "studio_action", action_args())
    assert_error(refusal, "receipts_full")
    assert full.requests == [] and full.snapshots == []
    pending = data(call(full, "studio_action_receipt", {"request_id": "reserved_request_01"}))
    assert pending["state"] == "pending" and pending["never_replayed"]


def test_expanded_secret_body_is_bounded_before_network(full, monkeypatch):
    # Keep the reference input small and lower the limit so the valid <=64KiB
    # synthetic secret expands beyond it only after vault resolution.
    monkeypatch.setattr(full.module, "MAX_REQUEST", 1024)
    ref = full.vault.put("synthetic-expanded-" + "s" * 2048)
    args = action_args()
    args["body"]["api_key"] = {"$secret_ref": ref}
    assert_error(call(full, "studio_action", args), "request_too_large")
    assert full.vault.get_calls == [ref]
    assert full.requests == [] and full.snapshots == []
    assert not full.value.db_path.exists()


@pytest.mark.parametrize("kind,code", [("large", "response_too_large"), ("invalid_json", "native_protocol_error")])
def test_mutation_response_failure_is_uncertain_and_never_replayed(full, monkeypatch, kind, code):
    monkeypatch.setattr(full.module, "MAX_RESPONSE", 1024)
    if kind == "large":
        full.handler = lambda request: httpx.Response(200, text=TOKEN * 100)
    else:
        full.handler = lambda request: httpx.Response(200, content=("broken json " + TOKEN).encode(),
                                                     headers={"Content-Type": "application/json"})
    first = call(full, "studio_action", action_args())
    assert first.isError and data(first)["state"] == "uncertain"
    assert data(first)["result"]["error"]["code"] == code
    again = asyncio.run(full.make().call("studio_action", action_args()))
    assert data(again)["replayed_receipt_only"] is True
    assert data(again)["state"] == "uncertain"
    assert TOKEN not in json.dumps(first.model_dump())
    assert TOKEN.encode() not in full.value.db_path.read_bytes()
    assert len(full.requests) == 1


def test_absolute_deadline_stops_active_stream_and_persists_uncertain(full, monkeypatch):
    closed = []
    timeout_calls = []

    class ActiveStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            # Stays active often enough not to trip an HTTP phase timeout and
            # emits fewer bytes than MAX_RESPONSE before our shortened deadline.
            while True:
                yield b" "
                await asyncio.sleep(0.001)

        async def aclose(self):
            closed.append(True)

    original_timeout = asyncio.timeout
    def short_timeout(seconds):
        timeout_calls.append(seconds)
        return original_timeout(0.03)

    # Replace the module binding, not asyncio.timeout globally: the outer test
    # watchdog remains independent and fails fast if the deadline is removed.
    monkeypatch.setattr(full.module, "asyncio", SimpleNamespace(timeout=short_timeout, CancelledError=asyncio.CancelledError))
    full.handler = lambda request: httpx.Response(200, stream=ActiveStream(), headers={"Content-Type": "text/plain"})

    async def run():
        result = await asyncio.wait_for(full.value.call("studio_action", action_args()), 2)
        assert result.isError and data(result)["state"] == "uncertain"
        again = await full.make().call("studio_action", action_args())
        assert data(again)["replayed_receipt_only"] is True
    asyncio.run(run())
    assert timeout_calls == [45]
    assert closed == [True]
    assert len(full.requests) == 1


def test_replay_after_forgetting_secret_requires_no_vault_or_auth(full, monkeypatch):
    ref = full.vault.put(PROVIDER)
    args = action_args()
    args["body"]["api_key"] = {"$secret_ref": ref}
    first = call(full, "studio_action", args)
    assert data(first)["state"] == "responded"
    full.vault.delete(ref)
    full.vault.get_calls.clear()
    reopened = full.make()
    monkeypatch.setattr(reopened.control, "_client", lambda: pytest.fail("receipt replay must not acquire credentials"))
    replay = asyncio.run(reopened.call("studio_action", args))
    assert not replay.isError, data(replay)
    assert data(replay)["replayed_receipt_only"] is True
    assert full.vault.get_calls == []
    assert len(full.requests) == 1


@pytest.mark.parametrize("mime", ["text/event-stream", "application/x-ndjson"])
def test_finite_auth_stream_sanitizes_nested_tokens_before_receipt(full, mime):
    event = {"access_token": ISSUED, "echo": COOKIE, TOKEN: "safe"}
    text = json.dumps(event) + "\n"
    if mime == "text/event-stream":
        text = "event: progress\ndata: " + text + "\n"
    full.handler = lambda request: httpx.Response(200, text=text, headers={"Content-Type": mime})
    result = call(full, "studio_action", action_args())
    assert not result.isError, data(result)
    events = data(result)["result"]["data"]["events"]
    assert len(events) == 1
    assert full.vault.get(events[0]["access_token"]["$secret_ref"]) == ISSUED
    assert events[0]["echo"] == "[redacted]"
    raw = json.dumps(result.model_dump())
    assert all(secret not in raw for secret in (COOKIE, TOKEN, ISSUED))
    assert all(secret.encode() not in full.value.db_path.read_bytes() for secret in (COOKIE, TOKEN, ISSUED))


def test_auth_snapshot_exception_is_static_without_request_or_exception_echo(full, monkeypatch):
    def unavailable():
        raise full.module.StudioAuthError("bad credential " + COOKIE + TOKEN)
    monkeypatch.setattr(full.value.control, "_client", unavailable)
    result = call(full, "studio_read", {"operation_id": "widgets_list"})
    assert_error(result, "studio_auth_required")
    assert COOKIE not in json.dumps(result.model_dump())
    assert TOKEN not in json.dumps(result.model_dump())
    assert full.requests == []
    assert not full.value.db_path.exists()


def test_sensitive_named_native_control_booleans_and_numbers_are_not_credentials(full):
    # Native settings often use token limits and secret enable/disable flags.
    op = copy.deepcopy(full.contract["operations"][0])
    op["id"] = "limits_read"
    op["parameters"] = [
        {"in": "query", "name": "token_limit", "schema": {"type": "integer"}},
        {"in": "query", "name": "secret_enabled", "schema": {"type": "boolean"}},
    ]
    full.value.operations[op["id"]] = op
    result = call(full, "studio_read", {"operation_id": "limits_read",
        "query": {"token_limit": 1024, "secret_enabled": False}})
    assert not result.isError, data(result)
    assert full.requests[0].url.params["token_limit"] == "1024"
    assert full.requests[0].url.params["secret_enabled"] == "false"
    assert full.vault.get_calls == []
    assert not full.value.db_path.exists()


def test_receipt_lookup_on_other_control_database_does_not_create_api_table(full):
    with sqlite3.connect(full.value.db_path) as db:
        db.execute("CREATE TABLE unrelated_receipts (request_id TEXT)")
    before = full.value.db_path.read_bytes()
    result = call(full, "studio_action_receipt", {"request_id": "never_sent_01"})
    assert_error(result, "receipt_not_found")
    assert full.value.db_path.read_bytes() == before
    with sqlite3.connect(full.value.db_path) as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE name='studio_api_receipts'").fetchall() == []
    assert full.requests == [] and full.snapshots == []


@pytest.mark.parametrize("key,route", [("config_snapshot", ""), ("content", "/api/settings/config-files/models")])
def test_embedded_json_does_not_bypass_sensitive_enclosing_field(full, key, route):
    raw = json.dumps({"database": ISSUED})
    result = full.value._sanitize({key: raw, "echo": raw}, route=route)
    assert isinstance(result[key], dict) and result[key]["redacted"]
    assert full.vault.get(result[key]["$secret_ref"]) == raw
    assert raw not in json.dumps(result)


def test_json_inside_native_job_text_is_recursively_sanitized(full):
    nested = json.dumps({"api_key": ISSUED, "metadata": {"token_id": "public-id"}, "value": "safe"})
    result = full.value._sanitize({"content": [{"type": "text", "text": nested}]})
    text = result["content"][0]["text"]
    assert ISSUED not in json.dumps(result)
    restored = json.loads(text)
    assert restored["value"] == "safe"
    assert restored["metadata"]["token_id"] == "public-id"
    assert full.vault.get(restored["api_key"]["$secret_ref"]) == ISSUED
    assert not full.value.db_path.exists()


@pytest.mark.parametrize("line", [
    'log: {"api_key": "VALUE"}', "log: {'password':'VALUE'}",
    'log: Authorization="VALUE"', 'log: cookie: "VALUE"',
])
def test_quoted_inline_credential_assignment_is_scrubbed(full, line):
    result = full.value._sanitize(line.replace("VALUE", ISSUED))
    assert ISSUED not in result
    assert "[redacted]" in result


def test_missing_receipt_is_read_only_and_does_not_initialize_journal(full):
    result = call(full, "studio_action_receipt", {"request_id": "never_sent_01"})
    assert_error(result, "receipt_not_found")
    assert_no_effects(full)
