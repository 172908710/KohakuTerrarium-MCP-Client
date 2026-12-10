from __future__ import annotations

import queue
from types import SimpleNamespace
import threading

import pytest

from kt_mcp_client import studio_auth_gui as ui
from kt_mcp_client import gui

COOKIE = "synthetic_launch_" + "D" * 32


class Var:
    def __init__(self, value=""):
        self.value = value
        self.owner = threading.get_ident()
    def get(self):
        assert self.owner == threading.get_ident()
        return self.value
    def set(self, value):
        assert self.owner == threading.get_ident()
        self.value = value


class Widget:
    def __init__(self):
        self.state = None
    def configure(self, **kwargs):
        self.state = kwargs.get("state")


class Window:
    def __init__(self):
        self.callbacks = []
        self.destroyed = False
    def after(self, delay, callback):
        self.callbacks.append(callback)
        return len(self.callbacks)
    def after_cancel(self, item):
        pass
    def destroy(self):
        self.destroyed = True


def dialog(tmp_path):
    value = object.__new__(ui.StudioAuthDialog)
    value.owner = SimpleNamespace(_closing=False)
    value.path = tmp_path / "control/studio-auth.json"
    value.window = Window()
    value.closed = False
    value._generation = 1
    value._queue = queue.SimpleQueue()
    value._poll_id = None
    value._busy = False
    value.cookie_var, value.token_var, value.status_var = Var(), Var(), Var()
    value.save_button, value.check_button = Widget(), Widget()
    value.cookie_entry, value.token_entry = Widget(), Widget()
    return value


def test_verified_result_saves_only_on_main_thread(tmp_path, monkeypatch):
    value = dialog(tmp_path)
    credentials = ui.parse_credentials(COOKIE)
    saved = []
    monkeypatch.setattr(ui, "save_credentials", lambda path, c: saved.append((path, c, threading.get_ident())))
    value._queue.put((1, credentials, True, None))
    value._poll()
    assert saved == [(value.path, credentials, threading.get_ident())]
    assert "加密保存" in value.status_var.get()


def test_failed_verification_never_overwrites_previous_auth(tmp_path, monkeypatch):
    value = dialog(tmp_path)
    monkeypatch.setattr(ui, "save_credentials", lambda *a: pytest.fail("failed probe must not save"))
    value._queue.put((1, None, True, "Studio 授权已过期"))
    value._poll()
    assert value.status_var.get() == "Studio 授权已过期"


def test_forget_invalidates_inflight_success_and_does_not_resave(tmp_path, monkeypatch):
    value = dialog(tmp_path)
    forgotten = []
    monkeypatch.setattr(ui, "clear_credentials", lambda path: forgotten.append(path))
    monkeypatch.setattr(ui, "save_credentials", lambda *a: pytest.fail("stale success must not restore forgotten credentials"))
    value._busy = True
    value.cookie_var.set(COOKIE)
    value._queue.put((1, ui.parse_credentials(COOKIE), True, None))
    value.forget()
    value._poll()
    assert forgotten == [value.path]
    assert not value._busy and value.cookie_var.get() == ""
    assert "已删除" in value.status_var.get()


@pytest.mark.parametrize("mode", ["close", "shutdown"])
def test_close_or_shutdown_invalidates_pending_save(tmp_path, monkeypatch, mode):
    value = dialog(tmp_path)
    monkeypatch.setattr(ui, "save_credentials", lambda *a: pytest.fail("closing GUI must not save"))
    value._queue.put((1, ui.parse_credentials(COOKIE), True, None))
    if mode == "close":
        value.close()
        assert value.window.destroyed
    else:
        value.owner._closing = True
    value._poll()
    assert value._poll_id is None


def test_single_auth_dialog_per_client(monkeypatch):
    opened = []
    class Dialog:
        def __init__(self, *args):
            self.closed = False
            self.shown = 0
            opened.append(self)
        def show(self):
            self.shown += 1
    monkeypatch.setattr(ui, "StudioAuthDialog", Dialog)
    value = object.__new__(gui.ClientGUI)
    value._closing = False
    value.config_path = None
    value._open_studio_auth()
    value._open_studio_auth()
    assert len(opened) == 1 and opened[0].shown == 2
    value._closing = True
    value._open_studio_auth()
    assert opened[0].shown == 2


@pytest.mark.parametrize("approved", [False, True])
def test_auto_sync_requires_explicit_local_confirmation(tmp_path, monkeypatch, approved):
    value = dialog(tmp_path)
    enabled = []
    value.auto_var = Var(True)
    value.sync = SimpleNamespace(enable=lambda: enabled.append(True), enabled=False)
    monkeypatch.setattr(ui.messagebox, "askyesno", lambda *a, **kw: approved)
    value.toggle_auto()
    assert enabled == ([True] if approved else [])
    assert value.auto_var.get() is approved


def test_real_dialog_masks_inputs_and_never_prefills_saved_credentials(tmp_path, monkeypatch):
    root = None
    try:
        root = gui.tk.Tk()
        root.withdraw()
        root.overrideredirect(True)
        root.attributes("-alpha", 0)
    except gui.tk.TclError:
        if root is not None:
            root.destroy()
        pytest.skip("Tk display unavailable")
    monkeypatch.setattr(ui, "load_credentials", lambda *a: pytest.fail("opening dialog must not decrypt credentials"))
    owner = SimpleNamespace(root=root, _closing=False)
    value = None
    try:
        value = ui.StudioAuthDialog(owner, tmp_path)
        value.show()
        root.update()
        assert value.window.winfo_viewable()
        assert value.cookie_entry.cget("show") == "*"
        assert value.token_entry.cget("show") == "*"
        assert value.cookie_var.get() == value.token_var.get() == ""
        assert value.window.winfo_reqheight() < root.winfo_screenheight()
        assert value.window.winfo_reqwidth() < root.winfo_screenwidth()
        assert "读取、发送" in ui.HELP and "DPAPI" in ui.HELP
        value.close()
        assert not value.window.winfo_exists()
    finally:
        if value is not None and not value.closed:
            value.close()
        root.destroy()
