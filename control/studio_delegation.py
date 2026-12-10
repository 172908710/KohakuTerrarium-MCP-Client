"""Optional, client-owned registration for the pinned native MCP delegates.

No Studio HTTP credentials, global model settings or home configuration are read
or imported. Definitions are trusted local YAML/JSON (or native @package refs),
not sandboxed code. Native models/providers must be configured independently.
The native workspace pool remains the sole owner of execution and cleanup.
"""
from __future__ import annotations

import asyncio
import copy
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time

from jsonschema import Draft202012Validator
from mcp import types

REQUEST_ID = r"^[A-Za-z0-9][A-Za-z0-9._-]{7,127}$"
IDENTITY = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"
NATIVE_NAMES = frozenset({"delegation_targets", "delegate", "delegation_send",
                          "delegation_sessions", "delegation_history", "delegation_close"})
MUTATIONS = frozenset({"delegate", "delegation_send", "delegation_close"})
MODEL_HELP = ("Configure the delegate model via an explicitly selected local definition, "
              "or use Studio native creation via studio_action. Delegation and Studio use "
              "separate configuration stores; native Studio credentials are not imported.")


class DelegationError(Exception):
    def __init__(self, code, message):
        self.data = {"code": code, "message": message}
        super().__init__(message)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sanitize(value, depth=0):
    """Conservative fallback; parent may additionally supply its full sanitizer."""
    if depth > 40:
        return "[depth limit]"
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            key = str(key)
            sensitive = re.search(r"password|passwd|secret|token|api.?key|authorization|cookie|credential|private.?key|config_snapshot", key, re.I)
            result[_sanitize(key, depth + 1)] = "[redacted]" if sensitive else _sanitize(item, depth + 1)
        return result
    if isinstance(value, list):
        return [_sanitize(x, depth + 1) for x in value[:1000]]
    if isinstance(value, str):
        value = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1[redacted]", value)
        value = re.sub(r"(?i)((?:kt_launch|kt_session|api[_-]?key|password|secret|token|cookie|authorization)\s*[=:]\s*)[^\s,;\"'<>]+", r"\1[redacted]", value)
        value = re.sub(r"(https?://)[^/@\s]+:[^/@\s]+@", r"\1[redacted]@", value)
        return value[:524288]
    return value


def tool_specs():
    text = {"type": "string", "minLength": 1, "maxLength": 524288}
    identity = {"type": "string", "pattern": IDENTITY, "maxLength": 128}
    mutation = {"request_id": {"type": "string", "pattern": REQUEST_ID, "maxLength": 128},
                "dry_run": {"type": "boolean", "default": True}}
    specs = [
        ("delegation_targets", "List client-owned delegate target metadata without starting a model or workspace runtime.", {}, []),
        ("delegate", "Submit native optional delegation in an owned workspace. A job_id acknowledges admission, not completion. " + MODEL_HELP,
         {"target": identity, "prompt": text, "session_id": text}, ["target", "prompt"]),
        ("delegation_send", "Supplement an active owned delegation job; never starts a new task.",
         {"job_id": text, "content": text}, ["job_id", "content"]),
        ("delegation_sessions", "List native delegated sessions owned by this workspace runtime.", {}, []),
        ("delegation_history", "Read bounded native session events or public conversation; errors are sanitized.",
         {"session_id": text, "cursor": {"type": "integer", "minimum": 0},
          "limit": {"type": "integer", "minimum": 1, "maximum": 200},
          "view": {"type": "string", "enum": ["events", "conversation"]}}, ["session_id"]),
        ("delegation_close", "Close an owned native session including managed background work; retain readable history.",
         {"session_id": text}, ["session_id"]),
        ("delegation_register", "List/register/remove client-owned optional targets. Explicit absolute local YAML/JSON path or @package reference only; "
         "never imports credentials or edits Studio/global settings. Definitions are trusted and may load native plugins. "
         "Changes affect future sessions only; existing sessions keep their definition binding. " + MODEL_HELP,
         {"action": {"type": "string", "enum": ["list", "register", "remove"]},
          "alias": identity, "kind": {"type": "string", "enum": ["creature", "subagent"]},
          "config": {"type": "string", "minLength": 1, "maxLength": 4096},
          "description": {"type": "string", "maxLength": 1024}, **mutation}, ["action"]),
    ]
    tools = []
    for name, description, props, required in specs:
        props = copy.deepcopy(props)
        if name in NATIVE_NAMES:
            props["workspace_id"] = {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"}
            required = [*required, "workspace_id"]
        if name in MUTATIONS:
            props.update(copy.deepcopy(mutation))
            required = [*required, "request_id"]
            description += " Dry-run defaults true; execute with dry_run=false and a stable request_id. Never replay after a lost reply."
        tools.append(types.Tool(name=name, description=description,
            inputSchema={"type": "object", "properties": props, "required": required, "additionalProperties": False},
            annotations=types.ToolAnnotations(readOnlyHint=name in NATIVE_NAMES - MUTATIONS,
                openWorldHint=name in MUTATIONS or name == "delegation_register")))
    return tools


class _FrozenOwner:
    def __init__(self, source, config):
        self._source, self.config = source, config

    def __getattr__(self, name):
        # Studio, engine and locks remain shared and closed by the native pool.
        return getattr(self._source, name)


class _SnapshotAdapters:
    def __init__(self, source, config):
        self.source, self.config = source, config

    def create(self, target, history):
        snapshot = copy.deepcopy(self.config)
        factory = copy.copy(self.source)
        factory.config = snapshot
        execution = factory.create(target, history)
        execution.owner = _FrozenOwner(self.source, snapshot)
        return execution

    def __getattr__(self, name):
        return getattr(self.source, name)


class StudioDelegation:
    def __init__(self, config_path: Path, native_app, *, sanitizer=None):
        self.config_path = Path(config_path)
        self.native_app = native_app
        self.registry_path = self.config_path.parent / "delegation-targets.json"
        self.db_path = self.config_path.parent / "delegation-receipts.sqlite3"
        self.sanitizer = sanitizer
        self.tool_names = frozenset(t.name for t in tool_specs())
        self._schemas = {t.name: t.inputSchema for t in tool_specs()}
        self._lock = asyncio.Lock()

    def _storage_guard(self):
        root = self.config_path.parent.absolute()
        for path in (root, *root.parents, self.registry_path, self.db_path):
            if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
                raise DelegationError("unsafe_storage", "Client delegation storage must not use symlinks or junctions")

    def tools(self):
        return tool_specs()

    def _db(self):
        self._storage_guard()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.db_path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS delegation_receipts (
            request_id TEXT PRIMARY KEY, digest TEXT NOT NULL, tool TEXT NOT NULL,
            state TEXT NOT NULL, result_json TEXT, created REAL NOT NULL, updated REAL NOT NULL)""")
        return db

    def _existing(self, name, args):
        # Files can disappear after admission; receipt reconciliation must not
        # depend on the current definition file, workspace or model state.
        if not self.db_path.exists():
            return None
        digest = hashlib.sha256(_json({"tool": name, "arguments": args}).encode()).hexdigest()
        with closing(self._db()) as db, db:
            row = db.execute("SELECT * FROM delegation_receipts WHERE request_id=?", (args["request_id"],)).fetchone()
        if row is None:
            return None
        if row["digest"] != digest:
            raise DelegationError("idempotency_conflict", "request_id was used for different delegation content")
        return {"request_id": args["request_id"], "state": row["state"], "never_replayed": True,
                "result": json.loads(row["result_json"]) if row["result_json"] else None}

    def _begin(self, name, args):
        digest = hashlib.sha256(_json({"tool": name, "arguments": args}).encode()).hexdigest()
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM delegation_receipts WHERE request_id=?", (args["request_id"],)).fetchone()
            if row:
                if row["digest"] != digest:
                    raise DelegationError("idempotency_conflict", "request_id was used for different delegation content")
                return {"request_id": args["request_id"], "state": row["state"], "never_replayed": True,
                        "result": json.loads(row["result_json"]) if row["result_json"] else None}
            now = time.time()
            db.execute("INSERT INTO delegation_receipts VALUES (?, ?, ?, 'pending', NULL, ?, ?)",
                       (args["request_id"], digest, name, now, now))
        return None

    def _finish(self, request_id, state, response=None):
        # Retain only bounded execution identities and static admission flags so
        # a lost response can be reconciled; never persist task text or errors.
        result = {"request_id": request_id, "state": state, "never_replayed": True}
        for key in ("job_id", "session_id", "kind", "alias", "action"):
            value = (response or {}).get(key)
            if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,255}", value):
                result[key] = value
        for key in ("accepted", "closed", "registered", "future_sessions_only"):
            value = (response or {}).get(key)
            if isinstance(value, bool):
                result[key] = value
        with closing(self._db()) as db, db:
            db.execute("UPDATE delegation_receipts SET state=?, result_json=?, updated=? WHERE request_id=?",
                       (state, _json(result), time.time(), request_id))

    @staticmethod
    def _definition(value):
        if value.startswith("@"):
            if not re.fullmatch(r"@[A-Za-z0-9][A-Za-z0-9_.-]*(?:/[A-Za-z0-9][A-Za-z0-9_.-]*)*", value):
                raise DelegationError("invalid_definition", "Use a native @package definition reference without traversal")
            return value
        path = Path(value)
        if (not path.is_absolute() or value.startswith(("\\\\", "//"))
                or any(ord(c) < 32 for c in value) or path.suffix.lower() not in {".yaml", ".yml", ".json"}):
            raise DelegationError("invalid_definition", "Explicit absolute local YAML/JSON definition path required")
        if not path.is_file():
            raise DelegationError("definition_missing", "Selected local definition file does not exist")
        # No chmod ownership assumptions: inherited Windows user ACLs are valid.
        return str(path.resolve())

    def _read_targets(self):
        self._storage_guard()
        try:
            with self.registry_path.open("rb") as stream:
                document = stream.read(65537)
            if len(document) > 65536:
                raise DelegationError("invalid_registry", "Client delegation registry exceeds its size limit")
            raw = json.loads(document.decode("utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(raw, dict) or set(raw) != {"version", "targets"} or raw["version"] != 1 or not isinstance(raw["targets"], dict):
            raise DelegationError("invalid_registry", "Client delegation registry is invalid")
        targets = raw["targets"]
        if len(targets) > 256:
            raise DelegationError("invalid_registry", "Client delegation registry exceeds its target limit")
        for alias, target in targets.items():
            if (not re.fullmatch(IDENTITY, alias) or not isinstance(target, dict)
                    or set(target) != {"kind", "config", "description"}
                    or target["kind"] not in {"creature", "subagent"}
                    or not isinstance(target["config"], str) or not target["config"]
                    or len(target["config"]) > 4096
                    or not isinstance(target["description"], str) or len(target["description"]) > 1024):
                raise DelegationError("invalid_registry", "Client delegation registry is invalid")
        return targets

    def _save_targets(self, targets):
        self._storage_guard()
        document = _json({"version": 1, "targets": targets})
        if len(targets) > 256 or len(document.encode("utf-8")) > 65536:
            raise DelegationError("registry_limit", "Client delegation registry exceeds its bounded storage limit")
        self.registry_path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".delegation-targets-", suffix=".tmp", dir=self.registry_path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(document)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.registry_path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    @staticmethod
    def _public_targets(targets):
        return {"targets": [{"name": alias, "kind": target["kind"], "description": target["description"]}
                            for alias, target in sorted(targets.items())]}

    @staticmethod
    def _target(value):
        from kohakuterrarium.mcp_server.config import DelegationTarget
        return DelegationTarget(**value)

    @staticmethod
    async def _call_native(runtime, name, args):
        from kohakuterrarium.api.mcp_delegation import call_delegation
        return await call_delegation(runtime, name, args)

    def _bind(self, delegation, targets, session_id=None):
        # Copy, never mutate ToolRuntime.config, pool.config or the native file.
        config = copy.deepcopy(delegation.config)
        config.delegation = {alias: self._target(value) for alias, value in targets.items()}
        # Native submit validates aliases before looking up a continuation. Keep
        # the session's frozen definition present even after remove/re-register.
        if session_id:
            session = delegation._sessions.get(session_id)
            if session is not None:
                frozen = session.execution.owner.config.delegation
                config.delegation[session.target] = copy.deepcopy(frozen[session.target])
        delegation.config = config
        if isinstance(delegation.adapters, _SnapshotAdapters):
            delegation.adapters.config = config
        else:
            delegation.adapters = _SnapshotAdapters(delegation.adapters, config)

    def _register(self, args):
        # Serialize read/modify/replace between separate provider processes too.
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            targets = self._read_targets()
            alias = args["alias"]
            if args["action"] == "register":
                targets[alias] = {"kind": args["kind"], "config": self._definition(args["config"]),
                                  "description": _sanitize(args.get("description", ""))}
            else:
                if alias not in targets:
                    raise DelegationError("unknown_target", "No client-owned target has that alias")
                del targets[alias]
            self._save_targets(targets)
        return {"action": args["action"], "alias": alias, "registered": args["action"] == "register",
                "future_sessions_only": True}

    def _validate(self, name, args):
        if name not in self._schemas or not isinstance(args, dict):
            raise DelegationError("invalid_arguments", "Unknown tool or invalid arguments")
        if next(Draft202012Validator(self._schemas[name]).iter_errors(args), None):
            raise DelegationError("invalid_arguments", "Arguments do not match the delegation tool schema")
        for field, pattern in (("request_id", REQUEST_ID), ("alias", IDENTITY), ("target", IDENTITY),
                               ("workspace_id", r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")):
            if field in args and re.fullmatch(pattern, args[field]) is None:
                raise DelegationError("invalid_arguments", "Delegation identities must not contain control characters")
        if len(_json(args).encode()) > 2 * 1024 * 1024:
            raise DelegationError("invalid_arguments", "Delegation payload exceeds the size limit")
        if name == "delegation_register":
            action = args["action"]
            allowed = {"action"} if action == "list" else {"action", "alias", "request_id", "dry_run"}
            required = set(allowed) - {"dry_run"}
            if action == "register":
                allowed |= {"kind", "config", "description"}
                required |= {"kind", "config"}
            if set(args) - allowed or required - set(args):
                raise DelegationError("invalid_arguments", "Arguments do not match the selected registration action")
        for field in ("prompt", "content"):
            if field in args and not args[field].strip():
                raise DelegationError("invalid_arguments", "Delegation input must not be blank")

    async def call(self, name, arguments):
        started = False
        request_id = None
        try:
            args = copy.deepcopy(arguments)
            self._validate(name, args)
            mutates = name in MUTATIONS or (name == "delegation_register" and args["action"] != "list")
            if mutates and args.get("dry_run", True):
                if name == "delegation_register" and args["action"] == "register":
                    self._definition(args["config"])
                return self._result({"dry_run": True, "would_execute": True, "tool": name,
                                     "model_configuration": MODEL_HELP})
            async with asyncio.timeout(15), self._lock:
                if mutates:
                    request_id = args["request_id"]
                    prior = self._existing(name, args)
                    if prior is not None:
                        return self._result(prior)
                    if name == "delegation_register" and args["action"] == "register":
                        self._definition(args["config"])
                    prior = self._begin(name, args)
                    if prior is not None:
                        return self._result(prior)
                    started = True
                if name == "delegation_register":
                    result = self._public_targets(self._read_targets()) if args["action"] == "list" else self._register(args)
                elif name == "delegation_targets":
                    result = self._public_targets(self._read_targets())
                else:
                    pool = getattr(self.native_app.state, "workspace_pool", None)
                    if pool is None:
                        raise DelegationError("delegation_unavailable", "Native workspace delegation pool is unavailable. " + MODEL_HELP)
                    async with pool.use(args["workspace_id"]) as runtime:
                        targets = self._read_targets()
                        self._bind(runtime.delegation, targets, args.get("session_id") if name == "delegate" else None)
                        native_args = {k: v for k, v in args.items() if k not in {"workspace_id", "request_id", "dry_run"}}
                        result = await self._call_native(runtime.delegation, name, native_args)
                safe = self._safe(result)
                if len(_json(safe).encode("utf-8")) > 1024 * 1024:
                    raise DelegationError("response_too_large", "Native delegation response exceeds its bounded payload limit")
                if started:
                    self._finish(request_id, "received", safe)
                    safe = {**safe, "request_id": request_id, "never_replayed": True}
                return self._result(safe)
        except asyncio.CancelledError:
            if started:
                try:
                    self._finish(request_id, "uncertain")
                except Exception:
                    pass  # Durable pending still prohibits replay.
            raise
        except Exception as exc:
            if started:
                try:
                    self._finish(request_id, "uncertain")
                except Exception:
                    pass  # Never replace a safe error with a storage exception.
            error = exc.data if isinstance(exc, DelegationError) else {
                "code": "delegation_unavailable", "message": "Native delegation could not complete safely. " + MODEL_HELP}
            return self._result({"error": error, **({"request_id": request_id, "state": "uncertain", "never_replayed": True} if started else {})}, True)

    def _safe(self, value):
        value = _sanitize(value)
        if self.sanitizer is not None:
            value = self.sanitizer(value)
        # Native runtime history may contain raw exception text; do not expose it.
        def errors(item):
            if isinstance(item, dict):
                return {k: ("Native delegation reported an error. " + MODEL_HELP if k == "error" and v else errors(v)) for k, v in item.items()}
            if isinstance(item, list):
                return [errors(x) for x in item]
            return item
        return errors(value)

    @staticmethod
    def _result(value, error=False):
        return types.CallToolResult(content=[types.TextContent(type="text", text=_json(value))],
                                    structuredContent=value, isError=error)

    async def aclose(self):
        # The native application lifespan closes the pool and its adapters once.
        pass
