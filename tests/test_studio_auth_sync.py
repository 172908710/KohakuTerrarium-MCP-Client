from __future__ import annotations

import asyncio
import json
import queue
import threading
from types import SimpleNamespace

import pytest

from kt_mcp_client import studio_auth_sync as sync
from kt_mcp_client import studio_auto_auth as auto
from kt_mcp_client.studio_auth import StudioAuthError, StudioAuthorizationRequired, StudioCredentials

COOKIE = "synthetic_only_launch_" + "J" * 32


class Root:
    def __init__(self):
        self.calls = []
    def after(self, delay, func):
        self.calls.append(func)
        return len(self.calls)
    def after_cancel(self, callback):
        pass


def manager(tmp_path):
    owner = SimpleNamespace(root=Root(), _closing=False, _studio_auth_dialog=None)
    value = sync.StudioAutoAuthManager(owner, tmp_path)
    return value


def test_default_automatic_connection_needs_no_auth_form_or_setting(tmp_path, monkeypatch):
    value = manager(tmp_path)
    assert value.enabled
    value.start()
    assert value._after is not None
    assert not list(tmp_path.rglob("*"))


def test_explicit_optout_does_not_read_or_import_credentials(tmp_path, monkeypatch):
    value = manager(tmp_path)
    value.disable()
    monkeypatch.setattr(sync, "load_credentials", lambda *a: pytest.fail("explicit opt-out must not read credentials"))
    monkeypatch.setattr(auto, "discover_credentials", lambda **kw: pytest.fail("no import after opt-out"))
    assert not value.enabled
    value._tick()
    assert value._worker is None
    assert asyncio.run(sync._refresh(tmp_path, threading.Event())) is None


def test_explicit_persisted_consent_is_secret_free_and_disable_forgets(tmp_path):
    value = manager(tmp_path)
    value.enable()
    assert value.enabled
    contents = (tmp_path / "control" / sync.CONSENT_FILENAME).read_text()
    assert json.loads(contents) == sync.CONSENT
    assert COOKIE not in contents
    value.disable()
    assert not value.enabled
    assert json.loads((tmp_path / "control" / sync.CONSENT_FILENAME).read_text())["enabled"] is False


@pytest.mark.parametrize("failure", ["auth", "network", "format", "healthy"])
def test_refresh_only_discovers_for_authenticated_rejection(tmp_path, monkeypatch, failure):
    sync.write_consent(tmp_path, True)
    imported = []
    async def probe(credentials):
        if failure == "auth":
            raise StudioAuthorizationRequired("static synthetic auth required")
        if failure in ["network", "format"]:
            raise StudioAuthError("static synthetic connectivity/protocol failure")
    async def discover(**kwargs):
        imported.append(kwargs["consented"])
        return StudioCredentials(launch_cookie=COOKIE)
    monkeypatch.setattr(sync, "probe_credentials", probe)
    monkeypatch.setattr(auto, "discover_verified_credentials", discover)
    if failure in ["network", "format"]:
        with pytest.raises(StudioAuthError):
            asyncio.run(sync._refresh(tmp_path, threading.Event()))
    else:
        result = asyncio.run(sync._refresh(tmp_path, threading.Event()))
        assert (result.launch_cookie if result else None) == (COOKIE if failure == "auth" else None)
    assert imported == ([True] if failure == "auth" else [])


def test_cancel_between_probe_and_discovery_prevents_cookie_read(tmp_path, monkeypatch):
    sync.write_consent(tmp_path, True)
    cancel = threading.Event()
    async def probe(credentials):
        cancel.set()
        raise StudioAuthorizationRequired("static synthetic auth required")
    async def discover(**kwargs):
        pytest.fail("cancelled import must not read cookie")
    monkeypatch.setattr(sync, "probe_credentials", probe)
    monkeypatch.setattr(auto, "discover_verified_credentials", discover)
    assert asyncio.run(sync._refresh(tmp_path, cancel)) is None


def test_cancel_during_loading_prevents_new_authenticated_probe(tmp_path, monkeypatch):
    sync.write_consent(tmp_path, True)
    cancel = threading.Event()
    def load(path):
        cancel.set()
        return StudioCredentials(launch_cookie=COOKIE)
    async def probe(credentials):
        pytest.fail("cancelled during load must not issue a new request")
    monkeypatch.setattr(sync, "load_credentials", load)
    monkeypatch.setattr(sync, "probe_credentials", probe)
    assert asyncio.run(sync._refresh(tmp_path, cancel)) is None


def test_suspension_can_resume_after_failed_shutdown(tmp_path):
    value = manager(tmp_path)
    value.enable()
    assert value._after is not None
    value.suspend()
    assert value._after is None and value._cancel.is_set()
    value.resume()
    assert not value._closed and value._after is not None
    value.close()
    value.resume()
    assert value._after is None


@pytest.mark.parametrize("action", ["forget", "close", "manual_save"])
def test_stale_import_after_forget_close_or_manual_save_never_commits(tmp_path, monkeypatch, action):
    value = manager(tmp_path)
    value.enable()
    value._queue.put((value._generation, StudioCredentials(launch_cookie=COOKIE), None))
    monkeypatch.setattr(sync, "save_credentials", lambda *a: pytest.fail("late result must not save"))
    if action == "forget":
        value.forget()
    elif action == "manual_save":
        value.pause_pending()
        value._next_check = float("inf")
    else:
        value.close()
    value._tick()
    assert not value.path.exists()


def test_auto_commit_only_on_tk_thread_with_current_consent(tmp_path, monkeypatch):
    value = manager(tmp_path)
    value.enable()
    value._next_check = float("inf")
    saved = []
    monkeypatch.setattr(sync, "save_credentials", lambda path, credentials: saved.append(threading.get_ident()))
    value._queue.put((value._generation, StudioCredentials(launch_cookie=COOKIE), None))
    value._tick()
    assert saved == [threading.get_ident()]
    assert "成功" in value.status


@pytest.mark.parametrize("payload", [[], {}, {**sync.CONSENT, "enabled": 1}, {**sync.CONSENT, "version": True}, {**sync.CONSENT, "scope": "all-browsers"}])
def test_invalid_consent_does_not_enable_discovery(tmp_path, payload):
    path = tmp_path / "control" / sync.CONSENT_FILENAME
    path.parent.mkdir()
    path.write_text(json.dumps(payload))
    assert not sync.consent_enabled(tmp_path)
