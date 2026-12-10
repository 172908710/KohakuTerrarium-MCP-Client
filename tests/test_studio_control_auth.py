from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from kt_mcp_client import studio_auth as auth

ROOT = Path(__file__).resolve().parents[1]
COOKIE = "synthetic_launch_" + "Z" * 32
TOKEN = "synthetic_token_" + "Y" * 32


def control_module():
    spec = importlib.util.spec_from_file_location("tested_studio_control", ROOT / "control/studio_control.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def control(tmp_path):
    module = control_module()
    path = tmp_path / "control/control.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"version": 1, "api_base": auth.API_BASE,
        "receipts_db": str(path.parent / "receipts.sqlite3"), "allowed_send": "all_existing",
        "writable_goals": "all_existing", "max_message_bytes": 1048576}), encoding="utf-8")
    return module, module.StudioControl(path)


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")
def test_http_and_ws_reload_saved_auth_once_per_call(control):
    module, value = control
    path = value.config_path.parent / auth.AUTH_FILENAME
    auth.save_credentials(path, auth.parse_credentials(COOKIE, TOKEN))
    client = value._client()
    ws = value._connect("ws://127.0.0.1:8001/ws/sessions/test/creatures/test/chat", client)
    assert client.headers["Cookie"] == ws.additional_headers["Cookie"] == "kt_launch=" + COOKIE
    assert client.headers["Authorization"] == ws.additional_headers["Authorization"] == "Bearer " + TOKEN
    assert ws.proxy is None
    assert ws.logger.disabled
    assert client.follow_redirects is False
    exception = RuntimeError("synthetic redirect containing " + COOKIE)
    assert ws.process_redirect(exception) is exception
    auth.clear_credentials(path)
    # Existing call retains its snapshot; next call no longer has credentials.
    assert ws.additional_headers["Cookie"] == "kt_launch=" + COOKIE
    newer = value._client()
    assert "Cookie" not in newer.headers and "Authorization" not in newer.headers
    asyncio.run(client.aclose())
    asyncio.run(newer.aclose())


@pytest.mark.parametrize("status", [401, 403, 409, 500, 302])
def test_auth_and_other_error_bodies_never_echo_credentials(control, status):
    module, value = control
    body = {"error": COOKIE, "message": TOKEN, "detail": "Cookie: kt_launch=" + COOKIE,
            "current_revision": 7, "expected_revision": 6}
    response = httpx.Response(status, json=body)
    async def request(*a, **kw):
        return response
    async def run():
        with pytest.raises(module.ControlError) as error:
            await value._http(SimpleNamespace(request=request), "GET", "/api/sessions/open")
        raw = json.dumps(error.value.data)
        assert COOKIE not in raw and TOKEN not in raw
        assert error.value.data["http_status"] == status
        if status in [401, 403]:
            assert error.value.data["code"] == "studio_auth_required"
        else:
            assert error.value.data["details"] == {"current_revision": 7, "expected_revision": 6}
    asyncio.run(run())


def test_success_envelopes_scrub_credentials_before_history_or_goal_parsing(control):
    _, value = control
    body = {"events": [{"type": "error", "message": "Cookie: kt_launch=" + COOKIE,
                         "content": "Bearer " + TOKEN, COOKIE: TOKEN}],
            "spec": {"description": "nested " + COOKIE + "/" + TOKEN},
            "untouched": "normal conversation content"}
    async def request(*args, **kwargs):
        return httpx.Response(200, json=body)
    client = SimpleNamespace(request=request, _studio_secret_values=(COOKIE, TOKEN))
    result = asyncio.run(value._http(client, "GET", "/api/sessions/synthetic/history"))
    assert COOKIE not in json.dumps(result) and TOKEN not in json.dumps(result)
    assert result["untouched"] == body["untouched"]
    assert result["events"][0]["message"] == "Cookie: kt_launch=[redacted]"


def test_missing_auth_fails_as_actionable_tool_error(control, monkeypatch):
    module, value = control
    factory = httpx.AsyncClient
    def client():
        return factory(base_url=auth.API_BASE, transport=httpx.MockTransport(
            lambda request: httpx.Response(401, text="launch token required")))
    monkeypatch.setattr(value, "_client", client)
    result = asyncio.run(value.call("sessions_list", {}))
    assert result.isError
    assert result.structuredContent["error"]["code"] == "studio_auth_required"
    assert "kt_launch" in result.structuredContent["error"]["message"]
    assert not value.db_path.exists()


def test_corrupt_auth_does_not_echo_or_unregister_tools(control, monkeypatch):
    module, value = control
    monkeypatch.setattr(module, "load_credentials", lambda path: (_ for _ in ()).throw(auth.StudioAuthError(COOKIE)))
    result = asyncio.run(value.call("sessions_list", {}))
    assert result.isError and result.structuredContent["error"]["code"] == "studio_auth_invalid"
    assert COOKIE not in json.dumps(result.model_dump())
    assert len(value.tools()) == 9


def test_arbitrary_http_and_ws_destinations_rejected_before_network(control):
    _, value = control
    async def request(*args, **kwargs):
        pytest.fail("unsafe URL reached network")
    with pytest.raises(auth.StudioAuthError):
        asyncio.run(value._http(SimpleNamespace(request=request), "GET", "http://example.invalid/api/x"))
    with pytest.raises(auth.StudioAuthError):
        value._connect("ws://example.invalid/ws/sessions/x", SimpleNamespace(headers={}))


def test_synthetic_launch_gate_http_and_websocket_contract(control):
    # A fresh in-memory gate with synthetic credentials, never the running
    # desktop's token/cookie. Mirrors the installed Native LaunchGate contract.
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route, WebSocketRoute
    from starlette.testclient import TestClient
    from starlette.websockets import WebSocket
    _, value = control
    opened = []
    async def sessions(request):
        return JSONResponse([])
    async def ws_endpoint(websocket: WebSocket):
        await websocket.accept()
        opened.append(True)
        await websocket.send_json({"authorized": True})
        await websocket.close()
    # Load the *installed native implementation* by file without initializing
    # its Studio app or reading any native auth/configuration files.
    import sys
    leaf = ROOT / "runtime/Lib/site-packages/kohakuterrarium/utils/desktop_launch.py"
    gate_source = ROOT / "runtime/Lib/site-packages/kohakuterrarium/api/auth/launch_token.py"
    if not gate_source.is_file():
        native_root = Path.home() / ".kohakuterrarium/runtime/versions/2.2.1.dev20261102/site-packages/kohakuterrarium"
        leaf = native_root / "utils/desktop_launch.py"
        gate_source = native_root / "api/auth/launch_token.py"
    if not gate_source.is_file():
        pytest.skip("optional native desktop launch-gate source not installed")
    name = "kohakuterrarium.utils.desktop_launch"
    spec = importlib.util.spec_from_file_location(name, leaf)
    helper = importlib.util.module_from_spec(spec)
    prior = sys.modules.get(name)
    sys.modules[name] = helper
    try:
        spec.loader.exec_module(helper)
        spec = importlib.util.spec_from_file_location("synthetic_native_launch_gate", gate_source)
        native = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(native)
    finally:
        if prior is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = prior
    gate = native.LaunchGate("synthetic_one_time_token")
    cookie = gate.exchange("synthetic_one_time_token")
    credentials = auth.parse_credentials(cookie)
    app = native.LaunchTokenMiddleware(Starlette(routes=[Route("/api/sessions/open", sessions),
        WebSocketRoute("/ws/sessions/test/creatures/test/chat", ws_endpoint)]), gate)
    with TestClient(app, base_url=auth.API_BASE) as test:
        assert test.get("/api/sessions/open").status_code == 401
        assert test.get("/api/sessions/open", headers=credentials.headers()).status_code == 200
        with test.websocket_connect("ws://127.0.0.1:8001/ws/sessions/test/creatures/test/chat",
                                    headers={**credentials.headers(), "Origin": auth.API_BASE}) as ws:
            assert ws.receive_json() == {"authorized": True}
    assert opened == [True]


@pytest.mark.parametrize("status", [401, 403])
def test_session_send_ws_auth_rejection_is_recorded_once_without_replay(control, monkeypatch, status):
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response
    from websockets.datastructures import Headers
    _, value = control
    row = {"conversation_id": "synthetic-conversation", "saved_name": "synthetic_saved",
           "runtime_id": "synthetic-runtime", "status": "running", "is_live": True}
    target = {"name": "synthetic-agent", "creature_id": "synthetic-creature"}
    attempts = []
    async def resolve(*args):
        return row
    async def choose_target(*args):
        return target
    class Denied:
        async def __aenter__(self):
            attempts.append(True)
            response = Response(status, "Unauthorized", Headers(), body=(COOKIE + TOKEN).encode())
            raise InvalidStatus(response)
        async def __aexit__(self, *args):
            pass
    monkeypatch.setattr(value, "_resolve", resolve)
    monkeypatch.setattr(value, "_target", choose_target)
    monkeypatch.setattr(value, "_connect", lambda *args: Denied())
    args = {"session_id": "synthetic-conversation", "message": "synthetic no-send message",
            "request_id": "synthetic_request_01", "dry_run": False, "resume_if_paused": False}
    async def run():
        first = await value._session_send(SimpleNamespace(headers={}), args)
        assert first["state"] == "rejected"
        assert first["result"]["error"]["code"] == "studio_auth_required"
        assert COOKIE not in json.dumps(first) and TOKEN not in json.dumps(first)
        async def replay_result(client, receipt, *args, **kwargs):
            return {"state": receipt["state"], "replayed": True}
        monkeypatch.setattr(value, "_message_result", replay_result)
        second = await value._session_send(SimpleNamespace(headers={}), args)
        assert second == {"state": "rejected", "replayed": True}
    asyncio.run(run())
    assert attempts == [True]
    assert COOKIE.encode() not in value.db_path.read_bytes()
    assert TOKEN.encode() not in value.db_path.read_bytes()
