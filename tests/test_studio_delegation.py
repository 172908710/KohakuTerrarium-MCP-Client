"""Offline delegation tests: no native engine, Studio, network or model startup."""
import asyncio
from contextlib import asynccontextmanager
import importlib.util
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load_module():
    spec = importlib.util.spec_from_file_location("tested_studio_delegation", ROOT / "control/studio_delegation.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Adapters:
    def __init__(self, config):
        self.config = config
        self.engine_object = object()
        self.studio = None
        self.closed = False

    def create(self, target, history):
        return SimpleNamespace(owner=self, history=history, state="ready")

    async def engine(self):
        return self.engine_object

    async def close(self):
        self.closed = True


class Pool:
    def __init__(self):
        self.config = SimpleNamespace(delegation={})
        config = SimpleNamespace(delegation={}, workspace="owned-workspace")
        self.delegation = SimpleNamespace(config=config, adapters=Adapters(config), _sessions={})
        self.uses = []
        self.closed = False

    @asynccontextmanager
    async def use(self, workspace_id):
        self.uses.append(workspace_id)
        if workspace_id != "owned":
            raise ValueError("private native exception: password=do-not-echo")
        yield SimpleNamespace(delegation=self.delegation)


@pytest.fixture
def provider(tmp_path, monkeypatch):
    module = load_module()
    path = tmp_path / "control/control.json"
    path.parent.mkdir()
    path.write_text('{"api_base":"http://127.0.0.1:8001"}', encoding="utf-8")
    pool = Pool()
    value = module.StudioDelegation(path, SimpleNamespace(state=SimpleNamespace(workspace_pool=pool)))
    monkeypatch.setattr(value, "_target", lambda target: SimpleNamespace(**target))
    calls = []

    async def native(runtime, name, args):
        calls.append((name, dict(args)))
        if name == "delegate":
            if args.get("session_id"):
                session = runtime._sessions[args["session_id"]]
                assert session.target in runtime.config.delegation
            else:
                session = SimpleNamespace(target=args["target"], execution=runtime.adapters.create(args["target"], []))
                runtime._sessions["session-1"] = session
            return {"job_id": "job-1", "session_id": "session-1", "kind": session.execution.owner.config.delegation[session.target].kind}
        if name == "delegation_send":
            return {"job_id": args["job_id"], "accepted": True}
        if name == "delegation_close":
            return {"session_id": args["session_id"], "closed": True}
        if name == "delegation_sessions":
            return {"sessions": [{"session_id": key, "target": session.target} for key, session in runtime._sessions.items()]}
        if name == "delegation_history":
            return {"events": [{"text": "hello", "api_key": "hidden-key"}, {"error": "private-native-error"}]}
        raise AssertionError("unexpected native call")

    monkeypatch.setattr(value, "_call_native", native)
    return module, value, pool, calls


def body(result):
    return result.structuredContent


async def register(value, config="@trusted/default", request_id="register-0001", **kwargs):
    return await value.call("delegation_register", {"action": "register", "alias": "worker", "kind": "creature",
        "config": config, "request_id": request_id, "dry_run": False, **kwargs})


async def submit(value, request_id="delegate-0001", **kwargs):
    return await value.call("delegate", {"workspace_id": "owned", "target": "worker", "prompt": "private prompt sentinel",
        "request_id": request_id, "dry_run": False, **kwargs})


def test_tools_available_with_empty_native_config(provider):
    module, value, pool, calls = provider
    tools = {t.name: t for t in value.tools()}
    assert value.tool_names == module.NATIVE_NAMES | {"delegation_register"}
    assert len(tools) == 7
    assert pool.config.delegation == {} and calls == [] and pool.uses == []
    for name in module.NATIVE_NAMES:
        assert "workspace_id" in tools[name].inputSchema["required"]
        assert tools[name].inputSchema["additionalProperties"] is False
        assert tools[name].annotations.readOnlyHint == (name not in module.MUTATIONS)
    for name in module.MUTATIONS:
        assert "request_id" in tools[name].inputSchema["required"]
        assert tools[name].inputSchema["properties"]["dry_run"]["default"] is True


def test_lists_never_load_pool_model_or_credentials(provider):
    _, value, pool, calls = provider
    async def run():
        for name, args in [("delegation_targets", {"workspace_id": "owned"}), ("delegation_register", {"action": "list"})]:
            result = await value.call(name, args)
            assert body(result) == {"targets": []}
            assert not result.isError
        assert not value.db_path.exists() and not value.registry_path.exists()
        assert pool.uses == [] and calls == []
    asyncio.run(run())


def test_registration_atomic_metadata_only_and_restart(provider, tmp_path):
    module, value, pool, calls = provider
    definition = tmp_path / "trusted.json"
    definition.write_text('{"model":{"api_key":"definition-private-credential"}}', encoding="utf-8")
    old_config = value.config_path.read_bytes()
    async def run():
        result = await register(value, str(definition.resolve()), description="local worker")
        assert not result.isError
        persisted = json.loads(value.registry_path.read_text(encoding="utf-8"))
        assert persisted == {"version": 1, "targets": {"worker": {"kind": "creature", "config": str(definition.resolve()), "description": "local worker"}}}
        assert "definition-private-credential" not in value.registry_path.read_text(encoding="utf-8")
        restarted = module.StudioDelegation(value.config_path, value.native_app)
        listing = body(await restarted.call("delegation_targets", {"workspace_id": "owned"}))
        assert listing == {"targets": [{"name": "worker", "kind": "creature", "description": "local worker"}]}
        assert "config" not in listing["targets"][0]
        assert pool.uses == [] and calls == []
        assert value.config_path.read_bytes() == old_config
        assert not list(value.registry_path.parent.glob("*.tmp"))
    asyncio.run(run())


@pytest.mark.parametrize("config", ["relative.yaml", "~/private.yaml", "https://evil/config.yaml", "C:relative.yaml",
    "@../unsafe", "@pkg/../unsafe", "@pkg?token=secret", "@pkg\\unsafe", "@", "//server/share/definition.yaml"])
def test_invalid_definition_rejected_without_side_effects(provider, config):
    _, value, pool, calls = provider
    result = asyncio.run(register(value, config))
    assert result.isError
    assert not value.db_path.exists() and not value.registry_path.exists()
    assert pool.uses == [] and calls == []


@pytest.mark.parametrize("suffix", [".py", ".exe", ".ps1", ".sh"])
def test_executable_definition_rejected(provider, tmp_path, suffix):
    _, value, _, _ = provider
    definition = tmp_path / ("config" + suffix)
    definition.write_text("raise RuntimeError('must not execute')", encoding="utf-8")
    result = asyncio.run(register(value, str(definition.resolve())))
    assert result.isError and not value.db_path.exists()


def test_missing_definition_rejected(provider, tmp_path):
    _, value, _, _ = provider
    result = asyncio.run(register(value, str((tmp_path / "missing.yml").resolve())))
    assert body(result)["error"]["code"] == "definition_missing"


@pytest.mark.parametrize("name,args", [
    ("delegate", {"workspace_id": "owned", "target": "worker", "prompt": "x", "request_id": "short"}),
    ("delegate", {"workspace_id": "owned", "target": "worker", "prompt": " "}),
    ("delegation_history", {"workspace_id": "owned", "session_id": "s", "limit": True}),
    ("delegation_history", {"workspace_id": "owned", "session_id": "s", "limit": 201}),
    ("delegation_history", {"workspace_id": "owned", "session_id": "s", "cursor": -1}),
    ("delegation_send", {"workspace_id": "owned", "job_id": "j", "content": "x", "request_id": "request-0001", "dry_run": "false"}),
    ("delegation_close", {"workspace_id": "owned", "session_id": "s"}),
    ("delegation_targets", {"workspace_id": "../unsafe"}),
    ("delegation_targets", {"workspace_id": "owned\n"}),
    ("delegate", {"workspace_id": "owned", "target": "worker", "prompt": "x", "request_id": "request-0001\n"}),
    ("delegation_register", {"action": "list", "alias": "worker"}),
    ("delegation_register", {"action": "remove", "alias": "worker"}),
    ("delegation_register", {"action": "register", "alias": "worker", "kind": "creature", "request_id": "request-0001"}),
])
def test_schema_validation_precedes_storage_and_native(provider, name, args):
    _, value, pool, calls = provider
    result = asyncio.run(value.call(name, args))
    assert result.isError
    assert not value.db_path.exists() and not value.registry_path.exists()
    assert calls == [] and pool.uses == []


def test_dry_run_defaults_to_no_storage_or_execution(provider):
    _, value, pool, calls = provider
    async def run():
        for name, args in [
            ("delegation_register", {"action": "register", "alias": "worker", "kind": "subagent", "config": "@trusted/default"}),
            ("delegate", {"workspace_id": "owned", "target": "worker", "prompt": "x"}),
            ("delegation_send", {"workspace_id": "owned", "job_id": "j", "content": "x"}),
            ("delegation_close", {"workspace_id": "owned", "session_id": "s"})]:
            result = await value.call(name, {**args, "request_id": "dry-run-0001"})
            assert not result.isError and body(result)["dry_run"]
        assert not value.db_path.exists() and not value.registry_path.exists()
        assert pool.uses == [] and calls == []
    asyncio.run(run())


def test_mutations_strip_control_arguments_and_never_replay(provider):
    _, value, pool, calls = provider
    async def run():
        await register(value)
        first = await submit(value)
        assert not first.isError
        assert body(first)["job_id"] == "job-1"
        assert calls[-1] == ("delegate", {"target": "worker", "prompt": "private prompt sentinel"})
        prior = body(await submit(value))
        assert prior["never_replayed"] and prior["state"] == "received"
        assert len(calls) == 1
        conflict = await submit(value, prompt="different prompt")
        assert body(conflict)["error"]["code"] == "idempotency_conflict"
        for name, args in [("delegation_send", {"job_id": "job-1", "content": "private feedback sentinel"}),
                           ("delegation_close", {"session_id": "session-1"})]:
            arguments = {"workspace_id": "owned", "request_id": name + "-0001", "dry_run": False, **args}
            assert not (await value.call(name, arguments)).isError
            count = len(calls)
            assert body(await value.call(name, arguments))["never_replayed"]
            assert len(calls) == count
        with sqlite3.connect(value.db_path) as db:
            dump = "\n".join(db.iterdump())
        assert prior["result"]["job_id"] == "job-1"
        assert prior["result"]["session_id"] == "session-1"
        for secret in ["private prompt sentinel", "private feedback sentinel", "@trusted/default"]:
            assert secret not in dump
        assert pool.config.delegation == {}
    asyncio.run(run())


def test_registration_remove_replay_and_restart(provider):
    module, value, _, _ = provider
    async def run():
        assert not (await register(value)).isError
        args = {"action": "remove", "alias": "worker", "request_id": "remove-0001", "dry_run": False}
        assert not (await value.call("delegation_register", args)).isError
        restarted = module.StudioDelegation(value.config_path, value.native_app)
        assert body(await restarted.call("delegation_register", args))["never_replayed"]
        assert body(await restarted.call("delegation_register", {"action": "list"})) == {"targets": []}
        assert body(await restarted.call("delegation_register", {**args, "request_id": "remove-0002"}))["error"]["code"] == "unknown_target"
    asyncio.run(run())


def test_pending_receipt_never_retries_native(provider):
    _, value, pool, calls = provider
    args = {"workspace_id": "owned", "target": "worker", "prompt": "private", "request_id": "pending-0001", "dry_run": False}
    assert value._begin("delegate", args) is None
    result = asyncio.run(value.call("delegate", args))
    assert body(result)["state"] == "pending" and body(result)["never_replayed"]
    assert pool.uses == [] and calls == []


def test_exception_is_safe_and_uncertain_never_replayed(provider, monkeypatch):
    _, value, _, calls = provider
    async def fail(*args):
        calls.append("failure")
        raise RuntimeError("unlabeled-private-native-exception")
    monkeypatch.setattr(value, "_call_native", fail)
    async def run():
        result = await submit(value)
        assert result.isError
        assert "unlabeled-private-native-exception" not in json.dumps(body(result))
        assert "separate configuration stores" in body(result)["error"]["message"]
        assert body(await submit(value))["state"] == "uncertain"
        assert calls == ["failure"]
    asyncio.run(run())


def test_cancellation_is_durably_uncertain(provider, monkeypatch):
    _, value, _, _ = provider
    async def cancel(*args):
        raise asyncio.CancelledError()
    monkeypatch.setattr(value, "_call_native", cancel)
    async def run():
        with pytest.raises(asyncio.CancelledError):
            await submit(value)
        assert body(await submit(value))["state"] == "uncertain"
    asyncio.run(run())


def test_read_only_native_routing_and_sanitization(provider):
    _, value, pool, calls = provider
    async def run():
        result = await value.call("delegation_history", {"workspace_id": "owned", "session_id": "s", "cursor": 0, "limit": 10, "view": "events"})
        assert not result.isError
        raw = json.dumps(body(result))
        assert "hidden-key" not in raw and "private-native-error" not in raw
        assert "hello" in raw
        assert calls == [("delegation_history", {"session_id": "s", "cursor": 0, "limit": 10, "view": "events"})]
        assert pool.uses == ["owned"]
        assert not value.db_path.exists()
        assert not (await value.call("delegation_sessions", {"workspace_id": "owned"})).isError
    asyncio.run(run())


def test_snapshot_survives_active_reregister_remove_and_continue(provider):
    _, value, pool, _ = provider
    original = pool.delegation.config
    native_adapters = pool.delegation.adapters
    async def run():
        await register(value, "@trusted/original")
        assert not (await submit(value)).isError
        session = pool.delegation._sessions["session-1"]
        owner = session.execution.owner
        assert owner.config.delegation["worker"].config == "@trusted/original"
        await register(value, "@trusted/new", request_id="register-0002", kind="subagent")
        assert not (await submit(value, request_id="delegate-0002", session_id="session-1")).isError
        assert pool.delegation.config.delegation["worker"].kind == "creature"
        await value.call("delegation_register", {"action": "remove", "alias": "worker", "request_id": "remove-0001", "dry_run": False})
        assert not (await submit(value, request_id="delegate-0003", session_id="session-1")).isError
        assert owner.config.delegation["worker"].config == "@trusted/original"
        assert await owner.engine() is native_adapters.engine_object
        native_adapters.studio = object()
        assert owner.studio is native_adapters.studio
        assert original.delegation == {} and native_adapters.config is original
        await value.aclose()
        assert not native_adapters.closed and not pool.closed
    asyncio.run(run())


def test_new_session_gets_updated_definition(provider):
    _, value, pool, _ = provider
    async def run():
        await register(value, "@trusted/original")
        await submit(value)
        previous = pool.delegation._sessions["session-1"].execution.owner
        await register(value, "@trusted/new", request_id="register-0002", kind="subagent")
        result = await submit(value, request_id="delegate-0002")
        assert body(result)["kind"] == "subagent"
        assert previous.config.delegation["worker"].config == "@trusted/original"
        assert pool.delegation._sessions["session-1"].execution.owner.config.delegation["worker"].config == "@trusted/new"
    asyncio.run(run())


def test_sanitizer_callback_and_no_native_auth_imports(provider):
    _, value, _, _ = provider
    calls = []
    def sanitize(data):
        calls.append(data)
        return {**data, "sanitized": True}
    value.sanitizer = sanitize
    result = asyncio.run(value.call("delegation_targets", {"workspace_id": "owned"}))
    assert body(result)["sanitized"] and calls
    source = (ROOT / "control/studio_delegation.py").read_text(encoding="utf-8")
    assert "load_credentials" not in source and "studio_full" not in source


def test_concurrent_identical_requests_execute_once(provider):
    _, value, _, calls = provider
    async def run():
        await register(value)
        results = await asyncio.gather(submit(value), submit(value))
        assert all(not result.isError for result in results)
        assert len(calls) == 1
        assert body(results[1])["never_replayed"]
    asyncio.run(run())


def test_timeout_retains_native_control_cleanup_and_uncertain_receipt(provider, monkeypatch):
    module, value, _, _ = provider
    original_timeout = asyncio.timeout
    monkeypatch.setattr(module.asyncio, "timeout", lambda seconds: original_timeout(0.01))
    controls = []
    async def slow(*args):
        # Like native DelegationRuntime._control: cleanup belongs to the
        # native runtime and survives cancellation of the waiting MCP request.
        task = asyncio.create_task(asyncio.sleep(0.02))
        controls.append(task)
        await asyncio.shield(task)
        return {"closed": True}
    monkeypatch.setattr(value, "_call_native", slow)
    async def run():
        args = {"workspace_id": "owned", "session_id": "s", "request_id": "close-timeout-1", "dry_run": False}
        result = await value.call("delegation_close", args)
        assert result.isError and body(result)["state"] == "uncertain"
        assert not controls[0].cancelled()
        assert body(await value.call("delegation_close", args))["state"] == "uncertain"
        await asyncio.gather(*controls)
        assert len(controls) == 1
    asyncio.run(run())


def test_receipt_storage_failure_never_exposes_raw_exception(provider, monkeypatch):
    _, value, _, _ = provider
    def fail(*args):
        raise OSError("sensitive-unlabeled-filesystem-error")
    monkeypatch.setattr(value, "_finish", fail)
    async def run():
        result = await submit(value)
        assert result.isError
        assert "sensitive-unlabeled-filesystem-error" not in json.dumps(body(result))
        assert body(await submit(value))["state"] == "pending"
    asyncio.run(run())


def test_registration_receipt_survives_deleted_definition(provider, tmp_path):
    module, value, _, _ = provider
    definition = tmp_path / "selected.yaml"
    definition.write_text("name: worker", encoding="utf-8")
    path = str(definition.resolve())
    async def run():
        assert not (await register(value, path)).isError
        definition.unlink()
        restarted = module.StudioDelegation(value.config_path, value.native_app)
        receipt = body(await register(restarted, path))
        assert receipt["never_replayed"] and receipt["state"] == "received"
        assert receipt["result"]["alias"] == "worker"
    asyncio.run(run())


def test_registry_and_response_limits(provider, monkeypatch):
    _, value, pool, _ = provider
    async def run():
        value.registry_path.write_bytes(b" " * 65537)
        assert body(await value.call("delegation_targets", {"workspace_id": "owned"}))["error"]["code"] == "invalid_registry"
        value.registry_path.unlink()
        targets = {"target" + str(i): {"kind": "creature", "config": "@pkg", "description": ""} for i in range(257)}
        with pytest.raises(Exception):
            value._save_targets(targets)
        async def huge(*args):
            return {"events": [{"text": "x" * 600000} for _ in range(3)]}
        monkeypatch.setattr(value, "_call_native", huge)
        result = await value.call("delegation_history", {"workspace_id": "owned", "session_id": "s"})
        assert result.isError and body(result)["error"]["code"] == "response_too_large"
    asyncio.run(run())


def test_symlink_registry_rejected(provider, tmp_path):
    _, value, pool, _ = provider
    other = tmp_path / "outside.json"
    other.write_text('{"version":1,"targets":{}}', encoding="utf-8")
    try:
        value.registry_path.symlink_to(other)
    except OSError:
        pytest.skip("Windows symbolic-link privilege unavailable")
    result = asyncio.run(value.call("delegation_targets", {"workspace_id": "owned"}))
    assert result.isError and body(result)["error"]["code"] == "unsafe_storage"
    assert pool.uses == []


def test_malformed_registry_fails_closed(provider):
    _, value, pool, _ = provider
    value.registry_path.write_text('{"version":1,"targets":{"bad":{"kind":"creature"}}}', encoding="utf-8")
    result = asyncio.run(value.call("delegation_targets", {"workspace_id": "owned"}))
    assert result.isError and body(result)["error"]["code"] == "invalid_registry"
    assert pool.uses == []
