from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest

from kt_mcp_client import studio_auth as auth

COOKIE = "synthetic_launch_" + "A" * 32
SESSION = "synthetic_session_" + "B" * 32
TOKEN = "synthetic_api_" + "C" * 32


@pytest.mark.parametrize("cookie,bearer,expected", [
    (COOKIE, "", {"Cookie": "kt_launch=" + COOKIE}),
    ("kt_launch=" + COOKIE, TOKEN, {"Cookie": "kt_launch=" + COOKIE, "Authorization": "Bearer " + TOKEN}),
    ("Cookie: kt_launch=" + COOKIE + "; kt_session=" + SESSION, "Bearer " + TOKEN,
     {"Cookie": "kt_launch=" + COOKIE + "; kt_session=" + SESSION, "Authorization": "Bearer " + TOKEN}),
    ("", TOKEN, {"Authorization": "Bearer " + TOKEN}),
])
def test_explicit_allowlisted_credentials(cookie, bearer, expected):
    value = auth.parse_credentials(cookie, bearer)
    assert value.headers() == expected
    assert COOKIE not in repr(value) and TOKEN not in repr(value)


@pytest.mark.parametrize("cookie,bearer", [
    ("", ""), (COOKIE + "\r\nInjected: yes", ""), ("\n" + COOKIE, ""),
    (COOKIE, "\t" + TOKEN), ("kt_launch=x", ""), ("kt_launch=", ""),
    ("other=" + COOKIE, ""), ("kt_launch=" + COOKIE + "; Path=/", ""),
    ("kt_launch=" + COOKIE + "; kt_launch=" + COOKIE, ""),
    ("kt_launch=" + COOKIE + ";", ""), ("😀" * 43, ""),
    ("https://example.invalid/?kt_launch=" + COOKIE, ""),
    (COOKIE, "Bearer " + TOKEN + " secret"), (None, TOKEN),
])
def test_invalid_credentials_do_not_echo_values(cookie, bearer):
    with pytest.raises(auth.StudioAuthError) as error:
        auth.parse_credentials(cookie, bearer)
    assert COOKIE not in str(error.value) and TOKEN not in str(error.value)


def test_empty_store_and_forget_touch_no_profile(tmp_path):
    path = tmp_path / "control" / auth.AUTH_FILENAME
    profile = tmp_path / "profile.json"
    profile.write_bytes(b"synthetic untouched profile")
    assert auth.load_credentials(path).headers() == {}
    auth.clear_credentials(path)
    assert profile.read_bytes() == b"synthetic untouched profile"


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")
def test_dpapi_roundtrip_separate_atomic_store_and_forget(tmp_path):
    path = tmp_path / "control" / auth.AUTH_FILENAME
    profile = tmp_path / "profile.json"
    profile.write_bytes(b"synthetic profile remains untouched")
    value = auth.parse_credentials("kt_launch=" + COOKIE + "; kt_session=" + SESSION, TOKEN)
    auth.save_credentials(path, value)
    raw = path.read_text(encoding="utf-8")
    assert all(secret not in raw for secret in [COOKIE, SESSION, TOKEN])
    assert "dpapi:" in raw
    assert auth.load_credentials(path) == value
    assert not list(path.parent.glob(".studio-auth-*"))
    auth.clear_credentials(path)
    assert not path.exists()
    assert profile.read_bytes() == b"synthetic profile remains untouched"


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")
def test_protection_and_replace_failures_preserve_previous_auth(tmp_path, monkeypatch):
    path = tmp_path / "control" / auth.AUTH_FILENAME
    value = auth.parse_credentials(COOKIE)
    auth.save_credentials(path, value)
    before = path.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(auth, "_dpapi_protect", lambda raw: (_ for _ in ()).throw(OSError(TOKEN)))
        with pytest.raises(auth.StudioAuthError) as error:
            auth.save_credentials(path, value)
        assert TOKEN not in str(error.value)
    assert path.read_bytes() == before
    with monkeypatch.context() as patch:
        patch.setattr(auth.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("synthetic locked file")))
        with pytest.raises(OSError):
            auth.save_credentials(path, value)
    assert path.read_bytes() == before
    assert not list(path.parent.glob(".studio-auth-*"))


@pytest.mark.parametrize("raw", [
    b"not json", b"{" + b" " * 17000,
    b'{"version":1,"protected":"base64-fallback:c2VjcmV0"}',
    b'{"version":1,"protected":"dpapi:invalid"}',
    b'{"version":1,"protected":"dpapi:AAAA","launch_cookie":"plaintext"}',
])
def test_invalid_store_fails_closed_with_static_message(tmp_path, raw):
    path = tmp_path / "control" / auth.AUTH_FILENAME
    path.parent.mkdir()
    path.write_bytes(raw)
    with pytest.raises(auth.StudioAuthError, match="重新授权"):
        auth.load_credentials(path)


@pytest.mark.parametrize("relative", ["studio-auth.json", "wrong/studio-auth.json", "control/other.json"])
def test_store_location_is_fixed(tmp_path, relative):
    with pytest.raises(auth.StudioAuthError):
        auth.load_credentials(tmp_path / relative)


@pytest.mark.parametrize("path", [
    "https://example.invalid/api/sessions", "//example.invalid/api/", "/api//other", "/api/\\other",
    "/api/sessions?token=x", "/api/sessions#x", "/api/sessions\n",
])
def test_http_path_refuses_escape(path):
    with pytest.raises(auth.StudioAuthError):
        auth.validate_studio_http_path(path)


@pytest.mark.parametrize("url", [
    "ws://example.invalid/ws/sessions/x", "wss://127.0.0.1:8001/ws/sessions/x",
    "ws://127.0.0.1:8002/ws/sessions/x", "ws://127.0.0.1:8001@other/ws/sessions/x",
    "ws://127.0.0.1:8001/ws/sessions/x?credential=y", "ws://127.0.0.1:8001/ws/sessions/x#frag",
])
def test_websocket_url_refuses_escape(url):
    with pytest.raises(auth.StudioAuthError):
        auth.validate_studio_websocket(url)


@pytest.mark.parametrize("status,text,expected", [
    (200, "[]", None), (401, "launch token required", "kt_launch"),
    (401, COOKIE, "拒绝"), (403, TOKEN, "403"), (302, COOKIE, "未保存"),
    (500, COOKIE, "未保存"), (200, "not-json", "不兼容"), (200, '"scalar"', "不兼容"),
])
def test_read_only_probe_fixed_origin_and_static_errors(monkeypatch, status, text, expected):
    factory = httpx.AsyncClient
    seen = []
    def handler(request):
        seen.append((request.method, str(request.url), dict(request.headers)))
        return httpx.Response(status, text=text, headers={"Location": "https://must-not-follow.invalid"})
    def client(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        return factory(**kwargs, transport=httpx.MockTransport(handler))
    monkeypatch.setattr(auth.httpx, "AsyncClient", client)
    credentials = auth.parse_credentials(COOKIE)
    if expected:
        with pytest.raises(auth.StudioAuthError, match=expected) as error:
            asyncio.run(auth.probe_credentials(credentials))
        assert COOKIE not in str(error.value) and TOKEN not in str(error.value)
    else:
        assert asyncio.run(auth.probe_credentials(credentials)) is None
    assert len(seen) == 1
    assert seen[0][0:2] == ("GET", auth.API_BASE + "/api/sessions/open")
    assert seen[0][2]["cookie"] == "kt_launch=" + COOKIE


@pytest.mark.parametrize("scenario", ["oversized", "slow"])
def test_probe_bounds_response_and_total_deadline(monkeypatch, scenario):
    factory = httpx.AsyncClient
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            if scenario == "slow":
                await asyncio.sleep(0.05)
            else:
                yield b"[" + b" " * (4 * 1024 * 1024 + 1)
            yield b"[]"
    def client(**kwargs):
        return factory(**kwargs, transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=Stream())))
    monkeypatch.setattr(auth.httpx, "AsyncClient", client)
    with pytest.raises(auth.StudioAuthError):
        asyncio.run(auth.probe_credentials(auth.parse_credentials(COOKIE), timeout=0.01))
