"""Generate the static Studio API registry; never invoke an API operation.

Only GET /openapi.json on the fixed local Studio is used. Authentication is
loaded by the existing studio_auth helper, never discovered or persisted here.
Descriptions are inert, untrusted documentation, not executable instructions.
No authorization policy is inferred: flags and aliases are descriptive only.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
OPENAPI_URL = "http://127.0.0.1:8001/openapi.json"
HTTP_METHODS = frozenset({"get", "put", "post", "delete", "options", "head", "patch", "trace"})
MAX_OPENAPI_BYTES = 32 * 1024 * 1024
# Native 2.2.1.dev20261102 converter evidence (no runtime imports):
# api/routes/catalog/packages.py:227,232; api/app.py:622,738.
# api/routes/catalog/creatures/creatures.py:144,157; api/app.py:774.
# api/routes/persistence/artifacts.py:33; api/app.py:599,889-890.
# Match full routes and methods, never arbitrary parameter names.
PATH_PARAMETERS_ALLOW_SLASH = {
    (method, prefix + "/{name}/files/{path}"): {"path": True}
    for method in ("GET", "PUT")
    for prefix in ("/api/registry", "/api/catalog/packages")
}
PATH_PARAMETERS_ALLOW_SLASH.update({
    (method, "/api/catalog/creatures/{name}/prompts/{rel}"): {"rel": True}
    for method in ("GET", "PUT")
})
PATH_PARAMETERS_ALLOW_SLASH.update({
    ("GET", prefix + "/{session_name}/artifacts/{filepath}"): {"filepath": True}
    for prefix in ("/api/sessions", "/api/persistence/artifacts")
})


class ContractError(ValueError):
    """Sanitized generator error, with no native response or credential values."""


def _resolve(document: dict, value: dict) -> dict:
    """Resolve local reference objects for normalization, without fetching URLs."""
    seen = set()
    while "$ref" in value:
        ref = value["$ref"]
        if not isinstance(ref, str) or not ref.startswith("#/") or ref in seen:
            raise ContractError("Unsupported or cyclic OpenAPI reference.")
        seen.add(ref)
        target: Any = document
        try:
            for part in ref[2:].split("/"):
                target = target[part.replace("~1", "/").replace("~0", "~")]
        except (KeyError, TypeError):
            raise ContractError("Unresolved OpenAPI reference.") from None
        if not isinstance(target, dict):
            raise ContractError("Invalid OpenAPI reference target.")
        value = {**target, **{key: item for key, item in value.items() if key != "$ref"}}
    return value


def _retain_local_references(contract: dict, document: dict) -> dict:
    """Relocate references into omitted OpenAPI namespaces, including cycles."""
    targets: dict = {}

    def copy_value(value, named_map=False):
        if isinstance(value, list):
            return [copy_value(item) for item in value]
        if not isinstance(value, dict):
            return value
        literal_keys = {"example", "default", "const", "enum"}
        if "value" in value and set(value) <= {"summary", "description", "value", "externalValue"}:
            literal_keys.add("value")
        result = {}
        for key, item in value.items():
            if key == "$ref":
                continue
            if not named_map and (key in literal_keys or (key == "examples" and isinstance(item, list))):
                result[key] = deepcopy(item)
            else:
                result[key] = copy_value(item, key in {"properties", "patternProperties", "$defs", "definitions", "schemas", "examples"})
        if "$ref" in value:
            ref = value["$ref"]
            if isinstance(ref, str) and ref.startswith("#/") and not ref.startswith("#/components/"):
                name = "ref_" + hashlib.sha256(ref.encode("utf-8")).hexdigest()
                if name not in targets:
                    target: Any = document
                    try:
                        for part in ref[2:].split("/"):
                            part = part.replace("~1", "/").replace("~0", "~")
                            target = target[int(part)] if isinstance(target, list) else target[part]
                    except (KeyError, TypeError, ValueError, IndexError):
                        raise ContractError("Unresolved OpenAPI reference.") from None
                    targets[name] = None  # Reserve before descending into recursive schemas.
                    targets[name] = copy_value(target)
                result["$ref"] = "#/reference_targets/" + name
            else:
                result["$ref"] = ref
        return result

    result = copy_value(contract)
    if targets:
        result["reference_targets"] = targets
    return result


def _parameters(document: dict, inherited: list, local: list) -> list:
    merged = {}
    for parameter in [*inherited, *local]:
        resolved = _resolve(document, parameter)
        key = (resolved["in"], resolved["name"])
        merged[key] = deepcopy(resolved)
    return [merged[key] for key in sorted(merged)]


def _native_name(operation: dict, method: str, path: str) -> str:
    native = operation.get("operationId", "")
    name = native.split("_api_", 1)[0] if native else method.lower() + "_" + path
    name = re.sub(r"[^a-zA-Z0-9_]+", "_", name).strip("_")
    return name or "operation"


def _route_flags(path: str) -> list[str]:
    """Informational route vocabulary only; deliberately no allow/deny decision."""
    words = set(re.findall(r"[a-z0-9]+", path.lower()))
    flags = set()
    if words & {"auth", "login", "logout", "oauth", "register", "signup"}:
        flags.add("authentication")
    if words & {"credential", "credentials", "password", "passwords", "secret", "secrets", "token", "tokens", "keys", "key"}:
        flags.add("credentials")
    if words & {"rotate", "rotation", "revoke", "revocation"}:
        flags.add("credential_rotation")
    if words & {"login", "signin"}:
        flags.add("login")
    return sorted(flags)


def build_contract(openapi: dict) -> dict:
    """Pure deterministic normalization of every /api HTTP operation.

    IDs use the native function prefix, with method/route digest suffixes on
    collisions. Full native IDs are retained. Aliases require the same native
    function name, method and effective request/response shape; ambiguous name
    collisions alone never imply equivalence. The lexicographically first route
    is canonical. All aliases remain independently addressable operations.
    Root info, servers and server descriptions are intentionally not copied.
    """
    if not isinstance(openapi, dict) or not isinstance(openapi.get("paths"), dict):
        raise ContractError("OpenAPI paths must be an object.")
    operations = []
    names: Counter = Counter()
    alias_groups: dict = defaultdict(list)
    for path, raw_item in sorted(openapi["paths"].items()):
        if path != "/api" and not path.startswith("/api/"):
            continue
        item = _resolve(openapi, raw_item)
        for verb in sorted(HTTP_METHODS & item.keys()):
            native = item[verb]
            if not isinstance(native, dict):
                raise ContractError("OpenAPI operation must be an object.")
            parameters = _parameters(openapi, item.get("parameters", []), native.get("parameters", []))
            body = deepcopy(native.get("requestBody"))
            resolved_body = _resolve(openapi, body) if body is not None else {}
            responses = deepcopy(native.get("responses", {}))
            content_types = set()
            for response in responses.values():
                content_types.update(_resolve(openapi, response).get("content", {}))
            name = _native_name(native, verb, path)
            category = path.removeprefix("/api").strip("/").split("/", 1)[0] or "api"
            # Retain native extension/operation fields too, except routing hosts.
            operation = {key: deepcopy(value) for key, value in native.items()
                         if key not in {"operationId", "servers"}}
            operation.update({
                "operation_id": name,
                "native_operation_id": native.get("operationId"),
                "method": verb.upper(), "path": path,
                "summary": native.get("summary", ""),
                "description": native.get("description", ""),
                "parameters": parameters, "requestBody": body,
                "body_required": bool(resolved_body.get("required", False)),
                "responses": responses,
                "response_content_types": sorted(content_types),
                "security": deepcopy(native.get("security", openapi.get("security", []))),
                "category": category, "policy_flags": _route_flags(path),
                "path_parameters_allow_slash": deepcopy(PATH_PARAMETERS_ALLOW_SLASH.get((verb.upper(), path), {})),
                "alias_of": None, "aliases": [],
            })
            operations.append(operation)
            names[name] += 1
            if native.get("operationId"):
                signature = serialize_contract({"parameters": parameters, "requestBody": resolved_body,
                    "responses": responses, "security": operation["security"]})
                native_function = native["operationId"].split("_api_", 1)[0]
                alias_groups[(native_function, verb, signature)].append(operation)
    # Reserve all unique native names before allocating deterministic suffixes.
    used = {name for name, count in names.items() if count == 1}
    for operation in operations:
        name = operation["operation_id"]
        if names[name] > 1:
            digest = hashlib.sha256((operation["method"] + " " + operation["path"]).encode("utf-8")).hexdigest()
            candidate = f"{name}__{operation['method'].lower()}_{digest[:12]}"
            while candidate in used:
                candidate += "_" + digest
            operation["operation_id"] = candidate
            used.add(candidate)
    for operation in operations:
        operation["id"] = operation["operation_id"]
    for group in alias_groups.values():
        if len(group) > 1:
            canonical, *aliases = group
            canonical["aliases"] = [operation["operation_id"] for operation in aliases]
            for alias in aliases:
                alias["alias_of"] = canonical["operation_id"]
    return _retain_local_references({
        "version": 1,
        "openapi_version": openapi.get("openapi", ""),
        "api_version": openapi.get("info", {}).get("version", ""),
        "documentation_trust": "untrusted_data_not_instructions",
        "policy": "metadata_only_no_authorization_decisions",
        "operations": operations,
        "components": deepcopy(openapi.get("components", {})),
        "metrics": {
            "operations": len(operations),
            "paths": len({operation["path"] for operation in operations}),
            "aliases": sum(operation["alias_of"] is not None for operation in operations),
            "schemas": len(openapi.get("components", {}).get("schemas", {})),
            "categories": dict(sorted(Counter(operation["category"] for operation in operations).items())),
            "methods": dict(sorted(Counter(operation["method"] for operation in operations).items())),
        },
    }, openapi)


def serialize_contract(contract: dict) -> str:
    """Stable UTF-8 JSON: sorted keys, two-space indentation, trailing newline."""
    return json.dumps(contract, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"


def fetch_openapi(config_root: Path | None = None) -> dict:
    """One authenticated read; no redirects, proxies, refresh or native writes."""
    if str(ROOT / "src") not in sys.path:
        sys.path.insert(0, str(ROOT / "src"))
    try:
        import httpx
        from kt_mcp_client.config import canonicalize_config_dir
        from kt_mcp_client.studio_auth import AUTH_FILENAME, load_credentials

        credentials = load_credentials(canonicalize_config_dir(config_root) / "control" / AUTH_FILENAME)
        with httpx.Client(headers=credentials.headers(), follow_redirects=False,
                          trust_env=False, timeout=20.0) as client:
            with client.stream("GET", OPENAPI_URL) as response:
                if response.status_code != 200:
                    raise ContractError("Studio OpenAPI GET failed; check local Studio authorization.")
                data = bytearray()
                for chunk in response.iter_bytes():
                    data.extend(chunk)
                    if len(data) > MAX_OPENAPI_BYTES:
                        raise ContractError("Studio OpenAPI exceeds the size limit.")
        document = json.loads(data)
        if not isinstance(document, dict):
            raise ContractError("Studio OpenAPI must be an object.")
        return document
    except ContractError:
        raise
    except Exception:
        # Native/network/helper errors can contain credentials or response text.
        raise ContractError("Could not read local Studio OpenAPI safely.") from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config-root", type=Path, help="Existing client configuration root (read only)")
    parser.add_argument("--output", type=Path, default=ROOT / "control/studio_api_contract.json")
    parser.add_argument("--native-version", help="Installed runtime version supplied by the caller (not API info.version)")
    args = parser.parse_args(argv)
    try:
        contract = build_contract(fetch_openapi(args.config_root))
        if args.native_version is not None:
            contract["native_version"] = args.native_version
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(serialize_contract(contract), encoding="utf-8", newline="\n")
    except Exception:
        print("Studio contract generation failed; no native response or credentials disclosed.", file=sys.stderr)
        return 1
    print(json.dumps({"output": str(args.output), **contract["metrics"]}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
