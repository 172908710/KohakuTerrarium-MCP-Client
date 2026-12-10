"""Discoverable full native Studio REST surface with durable no-replay mutations.

Only pinned, locally packaged operations may choose a route. The authenticated
native Studio remains the authority; this adapter grants no OS/admin elevation.
"""
from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
from http.cookies import SimpleCookie
import json
from contextlib import closing
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import quote

import httpx
from jsonschema import Draft202012Validator, FormatChecker
from mcp import types

from kt_mcp_client.studio_auth import StudioAuthError, StudioAuthorizationRequired, validate_studio_http_path
from studio_control import ControlError, StudioControl, _scrub_secrets
from studio_secret_vault import StudioSecretVault

MAX_REQUEST = 2 * 1024 * 1024
MAX_RESPONSE = 4 * 1024 * 1024
MAX_TEXT = 512 * 1024
MAX_RECEIPT_RESULT = 64 * 1024
MAX_RECEIPTS = 50000
MAX_RECEIPTS_DB = 64 * 1024 * 1024
REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{7,127}$")
SENSITIVE = re.compile(r"(^|[_-])(password|passwd|secret|token|api[_-]?key|authorization|cookie|credential|private[_-]?key)(s|[_-]|$)", re.I)
AUTH_HEADERS = {"authorization", "cookie", "x-admin-token", "x-host-token"}


def _sensitive_key(key):
    key = key.casefold().replace("-", "_")
    if key.endswith(("_id", "_ids", "_env", "_name", "_names", "_status", "_usage", "_count")) or key.startswith(("masked_", "has_")):
        return False
    return bool(SENSITIVE.search(key)) or key in {"key", "config_snapshot"}


def _schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


def _str(description="", **kw):
    return {"type": "string", "description": description, **kw}


COMMON = {
    "operation_id": _str("Exact ID from studio_operations; never a URL or arbitrary path."),
    "path": {"type": "object", "description": "Named path parameters; consult studio_operation_schema."},
    "query": {"type": "object", "description": "Named typed query parameters; no raw query string."},
    "admin_secret_ref": _str("Optional existing local vault reference for X-Admin-Token; never supply the token itself."),
    "bearer_secret_ref": _str("Optional local reference for a native user/API bearer token, replacing Authorization for THIS call only."),
    "session_secret_ref": _str("Optional local reference for a native kt_session cookie, replacing that cookie for THIS call only. Does not change desktop login."),
}


def tool_specs():
    specs = [
        ("studio_operations", "Discover the COMPLETE pinned native Studio HTTP surface by category or search. Includes sessions/creatures/teams, topology/wiring, all Drive operations, history/memory, models/modules/plugins, catalog/packages/skills, settings/providers/MCP, auth/accounts, nodes/lab and app management. Does not mutate. Call studio_operation_schema for typed parameters before execution.", _schema({"category": _str(), "query": _str(), "offset": {"type": "integer", "minimum": 0}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}})),
        ("studio_operation_schema", "Get the exact installed-version contract for ONE operation, including referenced schemas, required arguments, secret-reference handling and mutation rules. Never infer paths from old documentation.", _schema({"operation_id": COMMON["operation_id"]}, ["operation_id"])),
        ("studio_read", "Run a schema-validated GET against existing localhost Studio. Fixed origin; credentials and sensitive config content are never returned raw. Some native GETs may refresh indices/caches. No workspace_id. Does not bypass authentication or permission checks.", _schema({**COMMON, "max_bytes": {"type": "integer", "minimum": 1024, "maximum": MAX_RESPONSE}}, ["operation_id"])),
        ("studio_action", "Run ANY supported native non-GET operation with typed path/query/body. ALWAYS dry-run first, then execute with dry_run=false and stable request_id. Receipt survives restarts and never replays any request, even uncertain outcomes. Includes create/delete, team controls, full Drive, configuration, packages and auth administration. Native permissions/revisions remain mandatory. Secret fields accept {$secret_ref:ref}, not plaintext. Never use a new request_id just because a reply was lost.", _schema({**COMMON, "body": {}, "request_id": _str("Stable idempotence identity, 8-128 letters/digits/._-", pattern=REQUEST_ID.pattern), "dry_run": {"type": "boolean", "default": True}}, ["operation_id", "request_id"])),
        ("studio_action_receipt", "Read a durable mutation receipt without sending it again. pending/uncertain means inspect native state before any new action; a received response is not agent-task completion.", _schema({"request_id": _str(pattern=REQUEST_ID.pattern)}, ["request_id"])),
        ("studio_secret", "Manage LOCAL DPAPI secret references without returning values. list shows metadata; import_file reads an explicitly selected local UTF-8 file (max64KiB) into user-scoped encrypted storage; forget deletes only that local reference, not the native credential. Use references for provider keys, passwords and admin headers. Do NOT send secrets into chat.", _schema({"action": _str(enum=["list", "import_file", "forget"]), "path": _str(), "label": _str(maxLength=128), "secret_ref": _str()}, ["action"])),
    ]
    return [types.Tool(name=n, description=d, inputSchema=s, annotations=types.ToolAnnotations(
        readOnlyHint=n not in {"studio_action", "studio_secret"},
        destructiveHint=n in {"studio_action", "studio_secret"},
        idempotentHint=n != "studio_secret", openWorldHint=False)) for n, d, s in specs]


class StudioFull:
    def __init__(self, config_path: Path, *, contract=None, transport=None, vault=None):
        self.control = StudioControl(config_path)
        self.config_path = Path(config_path)
        self.db_path = self.control.db_path
        self.vault = vault or StudioSecretVault(self.config_path)
        self.transport = transport
        source = contract if contract is not None else json.loads(Path(__file__).with_name("studio_api_contract.json").read_text(encoding="utf-8"))
        self.contract = copy.deepcopy(source)
        self.operations = {x["id"]: x for x in source["operations"]}
        self.components = source.get("components", {"schemas": {}})
        def local_refs(value):
            if isinstance(value, dict):
                if "$ref" in value and not str(value["$ref"]).startswith("#/"):
                    raise ValueError("Only local packaged contract references are supported")
                for item in value.values():
                    local_refs(item)
            elif isinstance(value, list):
                for item in value:
                    local_refs(item)
        local_refs(self.contract)
        self.tool_names = frozenset(t.name for t in tool_specs())
        self._tool_schemas = {t.name: t.inputSchema for t in tool_specs()}

    def tools(self):
        return tool_specs()

    def _db(self):
        self._check_private_paths()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._check_private_paths()
        db = sqlite3.connect(self.db_path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS studio_api_receipts (
            request_id TEXT PRIMARY KEY, digest TEXT NOT NULL, operation_id TEXT NOT NULL,
            state TEXT NOT NULL, result_json TEXT, created REAL NOT NULL, updated REAL NOT NULL)""")
        return db

    def _check_private_paths(self):
        for path in (self.config_path, self.db_path, *self.config_path.parents):
            if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
                raise ControlError("receipts_unavailable", "Private control paths must not be links or junctions")

    def _lookup_receipt(self, request_id):
        self._check_private_paths()
        if not self.db_path.is_file():
            return None
        # A read-only MCP query must not initialize tables or modify an unrelated
        # existing session receipt database.
        with closing(sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='studio_api_receipts'").fetchone() is None:
                return None
            return db.execute("SELECT * FROM studio_api_receipts WHERE request_id=?", (request_id,)).fetchone()

    def _receipt(self, request_id):
        row = self._lookup_receipt(request_id)
        if row is None:
            raise ControlError("receipt_not_found", "No receipt exists for this request_id")
        return {"request_id": row["request_id"], "operation_id": row["operation_id"], "state": row["state"],
                "result": json.loads(row["result_json"]) if row["result_json"] else None,
                "created_at": row["created"], "updated_at": row["updated"], "never_replayed": True}

    def _begin(self, request_id, digest, operation_id):
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT digest FROM studio_api_receipts WHERE request_id=?", (request_id,)).fetchone()
            if row:
                if row["digest"] != digest:
                    raise ControlError("idempotency_conflict", "request_id was already used for different content")
                return False
            count, reserved_bytes = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(CASE WHEN result_json IS NULL THEN ? ELSE LENGTH(CAST(result_json AS BLOB)) END),0) FROM studio_api_receipts",
                (MAX_RECEIPT_RESULT,)).fetchone()
            if count >= MAX_RECEIPTS or reserved_bytes + MAX_RECEIPT_RESULT > MAX_RECEIPTS_DB or self.db_path.stat().st_size >= MAX_RECEIPTS_DB:
                raise ControlError("receipts_full", "Private receipt capacity reached; existing no-replay records were preserved")
            now = time.time()
            db.execute("INSERT INTO studio_api_receipts VALUES (?, ?, ?, 'pending', NULL, ?, ?)",
                       (request_id, digest, operation_id, now, now))
        return True

    def _finish(self, request_id, state, result):
        # Keep permanent no-replay identities, but do not journal image base64
        # or unlimited result artifacts. Explicit native readback owns content.
        def compact(value):
            if isinstance(value, dict):
                return {k: ({"artifact_omitted": True, "base64_sha256": hashlib.sha256(v.encode()).hexdigest(),
                             "base64_bytes": len(v)} if k == "image_base64" and isinstance(v, str) else compact(v))
                        for k, v in value.items()}
            if isinstance(value, list):
                return [compact(x) for x in value]
            return value
        result = compact(result)
        raw = json.dumps(result, ensure_ascii=False)
        if len(raw.encode("utf-8")) > MAX_RECEIPT_RESULT:
            result = {"http_status": result.get("http_status"), "result_omitted": True,
                      "result_sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
                      "result_bytes": len(raw.encode("utf-8")),
                      "note": "Response received; use native readback for content. This action is never replayed."}
            raw = json.dumps(result, ensure_ascii=False)
        with closing(self._db()) as db, db:
            db.execute("UPDATE studio_api_receipts SET state=?, result_json=?, updated=? WHERE request_id=?",
                       (state, raw, time.time(), request_id))

    def _op(self, operation_id):
        op = self.operations.get(operation_id)
        if op is None:
            raise ControlError("unknown_operation", "Use an exact operation_id from studio_operations")
        return op

    def _deref(self, value):
        seen = set()
        while isinstance(value, dict) and "$ref" in value:
            ref = value["$ref"]
            if not isinstance(ref, str) or not ref.startswith("#/") or ref in seen:
                raise ControlError("invalid_contract", "Invalid packaged native reference")
            seen.add(ref)
            target = self.contract
            try:
                for part in ref[2:].split("/"):
                    target = target[part.replace("~1", "/").replace("~0", "~")]
            except (KeyError, TypeError):
                raise ControlError("invalid_contract", "Unresolved packaged native reference") from None
            value = {**target, **{k: v for k, v in value.items() if k != "$ref"}}
        return value

    def _schema_error(self, schema, value):
        root = {**schema, "components": self.components, "reference_targets": self.contract.get("reference_targets", {})}
        error = next(Draft202012Validator(root, format_checker=FormatChecker()).iter_errors(value), None)
        if error is not None:
            # jsonschema error.message may embed passwords or the entire input.
            pointer = "/".join("*" if not isinstance(x, int) else str(x) for x in error.absolute_path)
            raise ControlError("invalid_arguments", "Value does not match native schema", details={"location": pointer[:120], "rule": error.validator})

    def _resolve_secrets(self, value, *, key="", secret_values=None, force_secret=False, budget=None, depth=0):
        if secret_values is None:
            secret_values = []
        if budget is None:
            budget = {"remaining": MAX_REQUEST, "nodes": 20000, "refs": 256, "cache": {}}
        budget["nodes"] -= 1
        if depth > 60 or budget["nodes"] < 0:
            raise ControlError("request_too_large", "Native request exceeds structural limits")
        def charge(size):
            budget["remaining"] -= size
            if budget["remaining"] < 0:
                raise ControlError("request_too_large", "Resolved native request exceeds bounded payload limit")
        def resolve(member, **kw):
            return self._resolve_secrets(member, secret_values=secret_values, budget=budget, depth=depth + 1, **kw)
        if isinstance(value, dict) and set(value) == {"$secret_ref"}:
            ref = value["$secret_ref"]
            if not isinstance(ref, str):
                raise ControlError("invalid_secret_reference", "Secret reference must be a string")
            budget["refs"] -= 1
            if budget["refs"] < 0:
                raise ControlError("request_too_large", "Too many local secret references")
            cache = budget["cache"]
            if ref not in cache:
                if len(cache) >= 64:
                    raise ControlError("request_too_large", "Too many distinct local secret references")
                cache[ref] = self.vault.get(ref)
                secret_values.append(cache[ref])
            secret = cache[ref]
            charge(len(json.dumps(secret, ensure_ascii=False).encode("utf-8")))
            return secret
        sensitive = force_secret or _sensitive_key(key)
        if sensitive and value not in (None, "", {}, []) and not isinstance(value, (bool, int, float)):
            if not isinstance(value, (dict, list)):
                raise ControlError("secret_reference_required", "Use a local secret reference instead of a plaintext credential")
            if isinstance(value, list):
                charge(2 + len(value))
                return [resolve(x, force_secret=True) for x in value]
            charge(2 + sum(len(json.dumps(k, ensure_ascii=False).encode("utf-8")) + 2 for k in value))
            return {k: resolve(v, key=k, force_secret=True) for k, v in value.items()}
        if isinstance(value, dict):
            charge(2 + sum(len(json.dumps(k, ensure_ascii=False).encode("utf-8")) + 2 for k in value))
            return {k: resolve(v, key=k) for k, v in value.items()}
        if isinstance(value, list):
            charge(2 + len(value))
            return [resolve(v) for v in value]
        charge(len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")))
        return value

    def _prepare(self, op, args):
        values = []
        budget = {"remaining": MAX_REQUEST, "nodes": 20000, "refs": 256, "cache": {}}
        path_values = args.get("path", {})
        query_values = args.get("query", {})
        if not isinstance(path_values, dict) or not isinstance(query_values, dict):
            raise ControlError("invalid_arguments", "path and query must be objects")
        params = op.get("parameters", [])
        supported = {"path": set(), "query": set()}
        resolved_query = []
        route = op["path"]
        for raw_param in params:
            param = self._deref(raw_param)
            where, name = param.get("in"), param.get("name")
            if where == "header":
                # Native auth remains supplied from the credential snapshot or vault.
                if name.lower() not in AUTH_HEADERS:
                    if param.get("required"):
                        raise ControlError("unsupported_header", "Native operation requires a header not supported by this adapter")
                continue
            if where not in supported:
                continue
            supported[where].add(name)
            supplied = path_values if where == "path" else query_values
            if name not in supplied:
                if param.get("required") or where == "path":
                    raise ControlError("missing_parameter", "A required native parameter is missing", details={"parameter": name})
                continue
            value = self._resolve_secrets(supplied[name], key=name, secret_values=values, budget=budget)
            self._schema_error(param.get("schema", {}), value)
            if where == "path":
                if not isinstance(value, (str, int)) or isinstance(value, bool):
                    raise ControlError("invalid_path", "Path parameters must be text or integers")
                text = str(value)
                if not text or text in {".", ".."} or any(c in text for c in "\\%?#\x00\r\n"):
                    raise ControlError("invalid_path", "Invalid native path parameter")
                # The API has explicit {filepath:path} artifact routes; encode every
                # segment separately, never let parameters alter route selection.
                if "/" in text and not (op.get("path_parameters_allow_slash") or {}).get(name, False):
                    raise ControlError("invalid_path", "Slash is not allowed in this path parameter")
                parts = text.split("/")
                if any(x in {"", ".", ".."} for x in parts):
                    raise ControlError("invalid_path", "Invalid native path segment")
                route = route.replace("{" + name + "}", "/".join(quote(x, safe="") for x in parts))
            else:
                if isinstance(value, dict):
                    resolved_query.append((name, json.dumps(value, ensure_ascii=False, separators=(",", ":"))))
                else:
                    for item in value if isinstance(value, list) else [value]:
                        if item is None:
                            continue
                        resolved_query.append((name, str(item).lower() if isinstance(item, bool) else str(item)))
        if set(path_values) - supported["path"] or set(query_values) - supported["query"]:
            raise ControlError("unknown_parameter", "Unexpected path or query parameter")
        validate_studio_http_path(route)
        if not route.startswith("/api/") or "{" in route or "}" in route:
            raise ControlError("invalid_path", "Only packaged native API routes are allowed")
        body_spec = self._deref(op.get("requestBody") or {})
        content = body_spec.get("content", {})
        if "body" in args and not content:
            raise ControlError("unexpected_body", "Native operation has no request body")
        if body_spec.get("required") and "body" not in args:
            raise ControlError("missing_body", "Native operation requires a request body")
        body = None
        if "body" in args:
            if "application/json" not in content:
                raise ControlError("unsupported_body_type", "This native body format is not supported")
            force = "/config-files/" in route
            body = self._resolve_secrets(args["body"], secret_values=values, budget=budget)
            if isinstance(body, dict) and "idempotency_key" in self.components.get("schemas", {}).get(content["application/json"].get("schema", {}).get("$ref", "").rsplit("/", 1)[-1], {}).get("properties", {}) and not body.get("idempotency_key"):
                # Native revision/idempotence supplements (never replaces) the
                # local durable no-replay receipt when the native schema offers it.
                body["idempotency_key"] = args.get("request_id", "")
            protected = isinstance(args.get("body"), dict) and isinstance(args["body"].get("content"), dict) and set(args["body"]["content"]) == {"$secret_ref"}
            if force and isinstance(args["body"], dict) and args["body"].get("content") and not protected:
                raise ControlError("secret_reference_required", "Configuration file content must use a local secret reference")
            self._schema_error(content["application/json"].get("schema", {}), body)
        if len(json.dumps(body, ensure_ascii=False, allow_nan=False).encode()) > MAX_REQUEST:
            raise ControlError("request_too_large", "Native request body exceeds the bounded payload limit")
        return route, resolved_query, body, values

    def _sanitize(self, value, secrets=(), *, key="", route="", depth=0):
        if depth == 0:
            result = self._sanitize(value, secrets, key=key, route=route, depth=1)
            protect = getattr(self.vault, "protect_response", None)
            return protect(result, sensitive_values=tuple(secrets)) if protect is not None else result
        if depth > 60:
            return "[depth limit]"
        if isinstance(value, str):
            value = _scrub_secrets(value, secrets)
            sensitive = _sensitive_key(key) or (key == "content" and "/config-files/" in route)
            if sensitive and value and value != "[redacted]":
                try:
                    ref = self.vault.put(value, label="Studio response " + key[:64])
                    return {"$secret_ref": ref, "redacted": True}
                except Exception:
                    return "[redacted; local secure storage unavailable]"
            # Native MCP job output can carry a JSON document INSIDE a text
            # block. Preserve the string contract while sanitizing its fields,
            # rather than trusting only the surrounding 'text' key.
            stripped = value.lstrip()
            if stripped.startswith(("{", "[")) and len(value) <= MAX_RESPONSE:
                try:
                    embedded = json.loads(value)
                    if isinstance(embedded, (dict, list)):
                        return json.dumps(self._sanitize(embedded, secrets, route=route, depth=depth + 1), ensure_ascii=False)
                except (ValueError, TypeError, RecursionError):
                    pass
            # Bearer/token-bearing URLs and inline authorization assignments should
            # never escape merely because a remote endpoint chose a generic key.
            value = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1[redacted]", value)
            value = re.sub(r"(?i)((?:kt_launch|kt_session|api[_-]?key|password|passwd|secret|token|authorization|cookie)[\"']?\s*[=:]\s*[\"']?)[^\s,;\"'<>]+", r"\1[redacted]", value)
            value = re.sub(r"(/mcp/)[A-Za-z0-9_-]{32,}", r"\1[redacted]", value)
            value = re.sub(r"(?i)([?&](?:api[_-]?key|token|secret|password|authorization)=)[^&#\s]+", r"\1[redacted]", value)
            value = re.sub(r"(https?://)[^/@\s]+:[^/@\s]+@", r"\1[redacted]@", value)
            return value[:MAX_TEXT] + ("\n[truncated]" if len(value) > MAX_TEXT else "")
        if isinstance(value, dict):
            inherited_sensitive = _sensitive_key(key)
            return {str(_scrub_secrets(str(k), secrets)): self._sanitize(v, secrets, key="secret" if inherited_sensitive else str(k), route=route, depth=depth + 1) for k, v in value.items()}
        if isinstance(value, list):
            return [self._sanitize(x, secrets, key=key, route=route, depth=depth + 1) for x in value]
        return value

    async def _request(self, op, route, query, body, args, secrets):
        # HTTPX phase timeouts alone do not bound an endless but active stream.
        async with asyncio.timeout(45):
            return await self._bounded_request(op, route, query, body, args, secrets)

    async def _bounded_request(self, op, route, query, body, args, secrets):
        original = self.control._client()
        async with original as auth_client:
            headers = httpx.Headers(auth_client.headers)
            all_secrets = [*getattr(auth_client, "_studio_secret_values", ()), *secrets]
            for argument, header in (("bearer_secret_ref", "Authorization"), ("session_secret_ref", "Cookie")):
                if args.get(argument):
                    value = self.vault.get(args[argument])
                    if not value or len(value) > 8192 or any(c in value for c in "\r\n\x00"):
                        raise ControlError("invalid_secret_reference", "Invalid native authentication reference")
                    all_secrets.append(value)
                    if header == "Authorization":
                        headers[header] = "Bearer " + value
                    else:
                        if any(c in value for c in ";, "):
                            raise ControlError("invalid_secret_reference", "Invalid native session cookie reference")
                        current = SimpleCookie()
                        current.load(headers.get("Cookie", headers.get("cookie", "")))
                        launch = current.get("kt_launch")
                        headers.pop("cookie", None)
                        headers["Cookie"] = ("kt_launch=" + launch.value + "; " if launch else "") + "kt_session=" + value
            if args.get("admin_secret_ref"):
                admin = self.vault.get(args["admin_secret_ref"])
                if any(c in admin for c in "\r\n\x00"):
                    raise ControlError("invalid_secret_reference", "Invalid admin credential")
                headers["X-Admin-Token"] = admin
                all_secrets.append(admin)
            headers["Accept-Encoding"] = "identity"
            async with httpx.AsyncClient(base_url="http://127.0.0.1:8001", headers=headers,
                                         timeout=httpx.Timeout(35, connect=5), trust_env=False,
                                         follow_redirects=False, transport=self.transport) as client:
                async with client.stream(op["method"].upper(), route, params=query, **({"json": body} if "body" in args else {})) as response:
                    status = response.status_code
                    if status in (401, 403):
                        admin_required = response.headers.get("X-Auth-Required", "").lower() == "admin"
                        raise ControlError("studio_admin_required" if admin_required else "studio_auth_required",
                                           "Native Studio requires an authorized admin_secret_ref" if admin_required else "Native Studio authorization is required; keep Studio running for automatic reconnection", http_status=status)
                    if not 200 <= status < 300:
                        raise ControlError("native_http_error", "Native Studio rejected the operation; inspect current native state before a new action", http_status=status)
                    if response.headers.get("content-encoding", "identity").strip().lower() not in {"", "identity"}:
                        # Refuse BEFORE decoded iteration: a single compressed
                        # chunk can allocate far beyond max_bytes in HTTPX.
                        raise ControlError("encoded_response_refused", "Native response must use identity content encoding")
                    cookie_refs = {}
                    for raw_cookie in response.headers.get_list("set-cookie"):
                        cookies = SimpleCookie()
                        try:
                            cookies.load(raw_cookie)
                        except Exception:
                            continue
                        cookie = cookies.get("kt_session")
                        if cookie is not None and cookie.value and cookie.value not in all_secrets:
                            ref = self.vault.put(cookie.value, label="Native Studio session cookie")
                            cookie_refs["kt_session"] = {"$secret_ref": ref}
                            # A login endpoint can also echo its cookie inside a
                            # generic body field or dictionary key. Scrub before
                            # parsing/serializing the response, not afterwards.
                            all_secrets.append(cookie.value)
                    data = bytearray()
                    limit = args.get("max_bytes", MAX_RESPONSE)
                    async for chunk in response.aiter_bytes():
                        if len(data) + len(chunk) > limit:
                            raise ControlError("response_too_large", "Native response exceeded the bounded limit; use native pagination")
                        data.extend(chunk)
                    mime = response.headers.get("content-type", "").split(";", 1)[0].lower()
                    if not data:
                        result = None
                    elif mime == "application/json" or mime.endswith("+json"):
                        try:
                            result = json.loads(data, parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite")))
                        except (ValueError, UnicodeError):
                            raise ControlError("native_protocol_error", "Native response was not valid JSON") from None
                        result = self._sanitize(result, all_secrets, route=route)
                    elif mime.startswith("image/"):
                        # A MIME label is not evidence of non-secret content. Even
                        # image metadata can reflect active or stored credentials.
                        byte_guard = getattr(self.vault, "contains_secret_bytes", None)
                        if byte_guard is not None and byte_guard(data, sensitive_values=tuple(all_secrets)):
                            raise ControlError("sensitive_binary_response", "Binary artifact contains protected credentials and was not returned")
                        # Also screen Unicode views for call-local credentials
                        # and adapters with a legacy response-only protector.
                        for encoding in ("utf-8", "utf-16-le", "utf-16-be", "latin-1"):
                            screened = data.decode(encoding, errors="replace")
                            protected = _scrub_secrets(screened, all_secrets)
                            protector = getattr(self.vault, "protect_response", None)
                            if protector is not None:
                                protected = protector(protected, sensitive_values=tuple(all_secrets))
                            if protected != screened:
                                raise ControlError("sensitive_binary_response", "Binary artifact contains protected credentials and was not returned")
                        result = {"mime_type": mime, "image_base64": base64.b64encode(data).decode()}
                    elif mime == "text/event-stream" or mime in {"application/x-ndjson", "application/ndjson"}:
                        # Native login/maintenance streams are finite actions. Do
                        # not leak one-time tokens from nested SSE JSON payloads.
                        events = []
                        for line in data.decode("utf-8", errors="replace").splitlines():
                            if line.startswith("data:") or (mime != "text/event-stream" and line.strip()):
                                event_text = line[5:].strip() if line.startswith("data:") else line.strip()
                                try:
                                    event = json.loads(event_text)
                                except ValueError:
                                    event = {"message": event_text}
                                events.append(self._sanitize(event, all_secrets, route=route))
                        result = {"mime_type": mime, "events": events}
                    elif mime.startswith("text/") or mime in {"application/yaml", "application/x-yaml"}:
                        result = {"mime_type": mime, "text": self._sanitize(data.decode("utf-8", errors="replace"), all_secrets, key="content" if "/config-files/" in route or "/files/" in route else "text", route=route)}
                    else:
                        result = {"mime_type": mime, "bytes": len(data), "binary_not_inlined": True,
                                  "note": "Read this artifact through the registered file tools when required"}
                    output = {"http_status": status, "data": result}
                    if cookie_refs:
                        output["response_cookie_refs"] = cookie_refs
                        output["session_cookie_usage"] = "Use session_secret_ref for subsequent calls; desktop credentials were not replaced"
                    return output

    def _discover(self, args):
        query = args.get("query", "").casefold()
        category = args.get("category")
        operations = list(self.operations.values())
        rows = [x for x in operations if (not category or x.get("category") == category)
                and (not query or query in " ".join(str(x.get(k, "")) for k in ("id", "path", "summary", "category")).casefold())]
        start, limit = args.get("offset", 0), args.get("limit", 40)
        return {"native_version": self.contract.get("native_version", "pinned installed Studio"),
                "contract_sha256": hashlib.sha256(json.dumps(self.contract, sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
                "total": len(rows), "offset": start, "next_offset": start + limit if start + limit < len(rows) else None,
                "categories": sorted({x.get("category", "other") for x in operations}),
                "operations": [{"operation_id": x["id"], "method": x["method"].upper(), "path": x["path"], "summary": x.get("summary", ""),
                                "category": x.get("category"), "mutation": x["method"].upper() != "GET"} for x in rows[start:start + limit]],
                "rules": "Discover schema first. No auth/OS elevation. Actions dry-run by default. Never automatically replay uncertain actions. Native state/revisions are authoritative."}

    def _describe(self, op):
        collected = {"components": {}, "reference_targets": {}}
        seen = set()
        def collect(value):
            if isinstance(value, dict):
                ref = value.get("$ref", "")
                if ref.startswith("#/") and ref not in seen:
                    seen.add(ref)
                    target = self.contract
                    parts = [x.replace("~1", "/").replace("~0", "~") for x in ref[2:].split("/")]
                    for part in parts:
                        target = target[part]
                    output = collected
                    for part in parts[:-1]:
                        output = output.setdefault(part, {})
                    output[parts[-1]] = target
                    collect(target)
                for k, v in value.items():
                    if k != "$ref":
                        collect(v)
            elif isinstance(value, list):
                for item in value:
                    collect(item)
        collect(op)
        collected["components"].setdefault("schemas", {})
        return {"operation": op, **collected,
                "secret_input": "Replace a secret string with {\"$secret_ref\": \"existing local reference\"}; use studio_secret import_file without pasting its value into chat.",
                "auth": "One per-operation immutable Studio credential snapshot; optional admin_secret_ref, bearer_secret_ref or session_secret_ref for native authorization. Native gates never bypassed; login Set-Cookie is returned only as a local reference.",
                "safety": "Non-GET requires stable request_id. dry_run=true default. Receipt is not task completion. GET may update native caches/indices."}

    async def _execute(self, name, args):
        if name == "studio_operations":
            return self._discover(args)
        if name == "studio_operation_schema":
            return self._describe(self._op(args["operation_id"]))
        if name == "studio_action_receipt":
            return self._receipt(args["request_id"])
        if name == "studio_secret":
            action = args["action"]
            if action == "list":
                return {"secrets": self.vault.list_metadata(), "values_disclosed": False}
            if action == "import_file":
                if not args.get("path"):
                    raise ControlError("missing_parameter", "import_file requires an explicit local path")
                ref = self.vault.import_file(args["path"], args.get("label", ""))
                return {"secret_ref": ref, "values_disclosed": False, "encrypted_current_user": True}
            if not args.get("secret_ref"):
                raise ControlError("missing_parameter", "forget requires secret_ref")
            self.vault.delete(args["secret_ref"])
            return {"forgotten_locally": True, "native_credential_revoked": False}
        op = self._op(args["operation_id"])
        mutation = op["method"].upper() != "GET"
        if mutation != (name == "studio_action"):
            raise ControlError("wrong_tool", "GET operations use studio_read; other methods use studio_action")
        identity = {k: v for k, v in args.items() if k != "dry_run"}
        digest = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest() if mutation else None
        if mutation and not args.get("dry_run", True):
            # Recovery remains possible after auth expiry or forgetting a vault
            # entry; replay lookup must happen before credential resolution.
            previous = self._lookup_receipt(args["request_id"])
            if previous is not None:
                if previous["digest"] != digest:
                    raise ControlError("idempotency_conflict", "request_id was already used for different content")
                receipt = self._receipt(args["request_id"])
                receipt["replayed_receipt_only"] = True
                return receipt
        route, query, body, secrets = self._prepare(op, args)
        if not mutation:
            return await self._request(op, route, query, body, args, secrets)
        if args.get("dry_run", True):
            return {"dry_run": True, "operation_id": op["id"], "method": op["method"].upper(),
                    "schema_valid": True, "network_sent": False, "request_id": args["request_id"],
                    "note": "Native revisions and permissions are checked only on execution. Set dry_run=false with the SAME request_id and unchanged arguments to execute once."}
        if not self._begin(args["request_id"], digest, op["id"]):
            receipt = self._receipt(args["request_id"])
            receipt["replayed_receipt_only"] = True
            return receipt
        try:
            result = await self._request(op, route, query, body, args, secrets)
        except ControlError as exc:
            # Even non-2xx may follow a partially applied mutation; no retry.
            self._finish(args["request_id"], "rejected" if exc.data.get("http_status") in (401, 403, 400, 404, 409, 422) else "uncertain", {"error": exc.data})
        except asyncio.CancelledError:
            self._finish(args["request_id"], "uncertain", {"error": {"code": "cancelled", "message": "Cancelled; inspect native state before another action"}})
            raise
        except Exception:
            self._finish(args["request_id"], "uncertain", {"error": {"code": "native_outcome_unknown", "message": "No verified outcome; inspect native state before another action"}})
        else:
            # Avoid persisting bulky image artifacts in the mutation journal.
            self._finish(args["request_id"], "responded", result)
        return self._receipt(args["request_id"])

    async def call(self, name, args):
        try:
            if name not in self.tool_names or not isinstance(args, dict):
                raise ControlError("invalid_arguments", "Unknown tool or invalid arguments")
            self._schema_error(self._tool_schemas[name], args)
            if "request_id" in args and REQUEST_ID.fullmatch(args["request_id"]) is None:
                raise ControlError("invalid_arguments", "Invalid bounded request_id")
            # Reject NaN/infinities, excessive nesting and over-sized input before
            # resolving references, opening the vault, files or a native socket.
            raw = json.dumps(args, ensure_ascii=False, allow_nan=False)
            if len(raw.encode()) > MAX_REQUEST:
                raise ControlError("request_too_large", "Tool arguments exceed the bounded payload limit")
            result = await self._execute(name, args)
            failed = bool(result.get("error")) or result.get("state") in {"rejected", "uncertain"}
            return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))], structuredContent=result, isError=failed)
        except ControlError as exc:
            error = exc.data
        except (StudioAuthError, StudioAuthorizationRequired):
            error = {"code": "studio_auth_required", "message": "Keep Studio running for automatic authorization; required native permissions remain in force"}
        except (ValueError, TypeError, RecursionError):
            error = {"code": "invalid_arguments", "message": "Invalid arguments or unavailable local secret reference"}
        except Exception:
            error = {"code": "studio_operation_failed", "message": "Native operation unavailable; no automatic mutation replay"}
        data = {"error": error}
        return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(data, ensure_ascii=False))], structuredContent=data, isError=True)
