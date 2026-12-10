from __future__ import annotations

import asyncio
import os
from pathlib import Path
import subprocess
import threading

import pytest

from kt_mcp_client import studio_auto_auth as auto
from kt_mcp_client.studio_auth import StudioAuthError, StudioCredentials

COOKIE = "synthetic_only_launch_" + "G" * 32


class Child:
    def __init__(self, output=COOKIE.encode(), code=0, timeout=False, cancel=None):
        self.output, self.code, self.timeout, self.cancel = output, code, timeout, cancel
        self.returncode = None
        self.killed = False
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def poll(self):
        return self.returncode
    def communicate(self, timeout=None):
        if self.timeout:
            self.timeout = False
            if self.cancel is not None:
                self.cancel.set()
            raise subprocess.TimeoutExpired("synthetic-helper", 0.1)
        self.returncode = -9 if self.killed else self.code
        return self.output, None
    def kill(self):
        self.killed = True
        self.returncode = -9
    def wait(self, timeout=None):
        return self.returncode


@pytest.fixture
def helper(tmp_path, monkeypatch):
    path = tmp_path / "tools/studio-webview/StudioWebViewAuth.exe"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"synthetic helper never executed")
    monkeypatch.setattr(auto, "_helper_path", lambda: path)
    monkeypatch.setattr(auto, "_studio_browser", lambda: (12345, "zh-CN"))
    return path


def test_no_permission_or_cancel_does_not_discover_any_credentials(monkeypatch):
    monkeypatch.setattr(auto, "_helper_path", lambda: pytest.fail("must not touch credentials"))
    for consented, canceled in [(False, False), (True, True)]:
        cancel = threading.Event()
        if canceled:
            cancel.set()
        with pytest.raises(StudioAuthError):
            auto.discover_credentials(consented=consented, cancel=cancel)


def test_private_official_helper_capture_no_database_or_secret_args(helper, monkeypatch):
    calls = []
    monkeypatch.setenv("WEBVIEW2_USER_DATA_FOLDER", "must-not-use-other-profile")
    monkeypatch.setenv("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "must-not-enable-debugging")
    def popen(args, **kwargs):
        calls.append((args, kwargs))
        return Child()
    monkeypatch.setattr(auto.subprocess, "Popen", popen)
    result = auto.discover_credentials(consented=True, cancel=threading.Event())
    assert result.launch_cookie == COOKIE
    assert result.session_cookie == result.bearer_token == ""
    args, options = calls[0]
    assert args == [str(helper), "12345", "zh-CN"]
    assert COOKIE not in repr(args)
    assert options["stdout"] is subprocess.PIPE
    assert options["stderr"] is subprocess.DEVNULL
    assert options["creationflags"] == subprocess.CREATE_NO_WINDOW
    assert not any(k.upper().startswith("WEBVIEW2_") for k in options["env"])
    assert os.environ["WEBVIEW2_USER_DATA_FOLDER"] == "must-not-use-other-profile"


@pytest.mark.parametrize("output,code", [(COOKIE.encode(), 7), (COOKIE.encode(), 10), (b"", 0),
    (b"\xff" * 32, 0), (b"x" * 513, 0), (b"\n" + COOKIE.encode(), 0)])
def test_helper_failure_and_invalid_output_never_echo_or_fallback(helper, monkeypatch, output, code):
    monkeypatch.setattr(auto.subprocess, "Popen", lambda *a, **kw: Child(output, code))
    with pytest.raises(StudioAuthError) as error:
        auto.discover_credentials(consented=True, cancel=threading.Event())
    assert COOKIE not in str(error.value)
    assert "Cookie:" not in str(error.value)


def test_cancel_during_official_handoff_kills_only_owned_helper(helper, monkeypatch):
    cancel = threading.Event()
    child = Child(timeout=True, cancel=cancel)
    monkeypatch.setattr(auto.subprocess, "Popen", lambda *a, **kw: child)
    with pytest.raises(StudioAuthError):
        auto.discover_credentials(consented=True, cancel=cancel)
    assert child.killed


def test_verified_refresh_keeps_explicit_user_session_and_token(helper, monkeypatch):
    monkeypatch.setattr(auto.subprocess, "Popen", lambda *a, **kw: Child())
    prior = StudioCredentials("stale_" + "X" * 32, "explicit_session_" + "S" * 32, "explicit_api_" + "T" * 32)
    seen = []
    async def probe(credentials):
        seen.append(credentials)
    monkeypatch.setattr(auto, "probe_credentials", probe)
    result = asyncio.run(auto.discover_verified_credentials(consented=True, cancel=threading.Event(), existing=prior))
    assert result.launch_cookie == COOKIE
    assert result.session_cookie == prior.session_cookie and result.bearer_token == prior.bearer_token
    assert seen == [result]


def test_parent_deadline_kills_owned_helper_even_without_cancellation(helper, monkeypatch):
    child = Child(timeout=True)
    monkeypatch.setattr(auto.subprocess, "Popen", lambda *a, **kw: child)
    clock = iter([100.0, 100.0, 116.0])
    monkeypatch.setattr(auto.time, "monotonic", lambda: next(clock))
    with pytest.raises(StudioAuthError):
        auto.discover_credentials(consented=True, cancel=threading.Event())
    assert child.killed


def test_process_binding_accepts_only_current_user_studio_exact_profile(tmp_path, monkeypatch):
    from types import SimpleNamespace
    app = tmp_path / "com.kohaku.terrarium/EBWebView"
    (app / "Default").mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    class Browser:
        pid = 101
        def name(self):
            return "msedgewebview2.exe"
        def cmdline(self):
            return ["msedgewebview2.exe", "--user-data-dir=" + str(app), "--lang=zh-CN", "--secret-never-used=not-a-real-secret"]
    native = SimpleNamespace(info={"name": "kohakuterrarium.exe", "exe": str(tmp_path / "kohakuterrarium.exe"), "username": "test-user"},
                             children=lambda: [Browser()])
    other = SimpleNamespace(info={"name": "kohakuterrarium.exe", "exe": str(tmp_path / "kohakuterrarium.exe"), "username": "other-user"},
                            children=lambda: pytest.fail("never inspect other user browser"))
    monkeypatch.setattr(auto.psutil, "Process", lambda: SimpleNamespace(username=lambda: "test-user"))
    monkeypatch.setattr(auto.psutil, "process_iter", lambda *a: [other, native])
    assert auto._studio_browser() == (101, "zh-CN")
    monkeypatch.setattr(Browser, "cmdline", lambda self: ["msedgewebview2.exe", "--user-data-dir=" + str(tmp_path / "other-browser"), "--lang=zh-CN"])
    with pytest.raises(StudioAuthError):
        auto._studio_browser()


def test_csharp_official_api_scope_visibility_and_timeout_cleanup():
    source = (Path(__file__).resolve().parents[1] / "scripts/StudioWebViewAuth.cs").read_text()
    assert 'GetCookiesAsync("http://127.0.0.1:8001/")' in source
    assert 'c.Name == "kt_launch" && c.Domain == "127.0.0.1" && c.Path == "/"' in source
    assert source.index("view.BrowserProcessId != expectedBrowser") < source.index("GetCookiesAsync")
    assert source.index("view.Profile.ProfilePath") < source.index("GetCookiesAsync")
    assert "controller.IsVisible = false" in source and "host.ShowInTaskbar = false" in source
    assert "host.Show(" not in source and "Navigate(" not in source and "ExecuteScript" not in source
    assert "Console.Error.Write" not in source
    assert "expired = true" in source and "CloseController(); // close on the owning STA" in source
    assert "SetProcessDpiAwarenessContext(new IntPtr(-4))" in source
