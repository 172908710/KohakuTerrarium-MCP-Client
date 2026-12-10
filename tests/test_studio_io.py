from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys

import pytest
from kt_mcp_client.studio_auth import StudioCredentials

ROOT = Path(__file__).resolve().parents[1]
COOKIE = "synthetic_launch_" + "Z" * 32
TOKEN = "synthetic_token_" + "Y" * 32


def io_module():
    # Match the standalone extension's sibling imports without installing control.
    sys.path.insert(0, str(ROOT / "control"))
    try:
        spec = importlib.util.spec_from_file_location("tested_studio_io", ROOT / "control/studio_io.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.pop(0)
    return module


class Socket:
    def __init__(self, frames=()):
        self.queue = asyncio.Queue()
        for frame in frames:
            self.queue.put_nowait(json.dumps(frame))
        self.sent = []
        self.closed = False
        self.send_error = None

    async def recv(self):
        return await self.queue.get()

    async def send(self, raw):
        self.sent.append(json.loads(raw))
        if self.send_error:
            raise self.send_error

    async def close(self):
        self.closed = True


@pytest.fixture
def io(tmp_path, monkeypatch):
    module = io_module()
    import studio_streams
    path = tmp_path / "control/control.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"version": 1, "api_base": module.StudioStreams.__module__ and studio_streams.API_BASE,
        "receipts_db": str(path.parent / "receipts.sqlite3"), "allowed_send": "all_existing",
        "writable_goals": "all_existing", "max_message_bytes": 1048576}), encoding="utf-8")
    monkeypatch.setattr(studio_streams, "load_credentials", lambda path: StudioCredentials(COOKIE, "", TOKEN))
    return module, module.StudioIO(path)


def connect(value, monkeypatch, socket):
    calls = []
    async def mock(path, headers):
        calls.append((path, dict(headers)))
        return socket
    monkeypatch.setattr(value, "_connect", mock)
    return calls


def data(result):
    return result.structuredContent


async def open_io(value, request_id="open_io_request_01"):
    result = await value.call("studio_io", {"action": "open", "session_id": "native-session",
        "creature_id": "native-creature", "request_id": request_id, "dry_run": False})
    assert not result.isError, data(result)
    return data(result)["handle"]


FRAMES = [
    {"type": "input", "event_id": "pending-id", "content": "/help"},
    {"type": "input", "event_id": "pending-id", "content": [{"type": "text", "text": "hello"}], "branch_view": {}},
    {"type": "ui_reply", "event_id": "ask-text", "action_id": "submit", "values": {"text": "typed answer"}},
    {"type": "ui_reply", "event_id": "ask-selection", "action_id": "select", "values": {"selection": ["one"]}},
    {"type": "ui_reply", "event_id": "ask-confirm", "action_id": "yes", "values": {}},
    {"type": "ui_dismiss", "event_id": "dismiss-id"},
    {"type": "input_edit", "event_id": "pending-id", "content": "edited", "target": "sibling"},
    {"type": "input_cancel", "event_id": "pending-id"},
    {"type": "client_hello", "renderers": {"component": "1"}},
    {"type": "widget_msg", "event_id": "widget-id", "name": "click", "data": {"button": 1}, "origin": "app"},
    {"type": "widget_state", "event_id": "widget-id", "state": {"count": 1}},
    {"type": "inline_ui_state", "ui_turn": "turn-id", "ui_branch": 1, "block": "block", "state": {"checked": True}},
]


def test_schema_covers_only_installed_native_frames(io):
    module, value = io
    tool = value.tools()[0]
    assert value.tool_names == {"studio_io"}
    assert tool.name == "studio_io" and not tool.annotations.readOnlyHint
    assert tool.inputSchema["additionalProperties"] is False
    assert {s["properties"]["type"]["const"] for s in module.FRAME_VARIANTS} == {
        "input", "ui_reply", "ui_dismiss", "input_edit", "input_cancel", "client_hello", "widget_msg", "widget_state", "inline_ui_state"}


@pytest.mark.parametrize("frame", FRAMES)
def test_exact_native_frames_once_and_read_ack_separately(io, monkeypatch, frame):
    _, value = io
    async def run():
        socket = Socket([{"type": "ui_reply_ack", "event_id": "native-event", "status": "accepted"}])
        calls = connect(value, monkeypatch, socket)
        handle = await open_io(value)
        assert calls[0][0] == "/ws/sessions/native-session/creatures/native-creature/chat"
        assert calls[0][1]["Cookie"] == "kt_launch=" + COOKIE
        args = {"action": "write", "handle": handle, "request_id": "write_io_request", "dry_run": False, "frame": frame}
        first = data(await value.call("studio_io", args))
        assert first["accepted"] and not first["complete"]
        assert "events" not in first
        replay = data(await value.call("studio_io", args))
        assert replay["replayed"] and socket.sent == [frame]
        for _ in range(10):
            await asyncio.sleep(0)
        result = data(await value.call("studio_io", {"action": "read", "handle": handle}))
        assert result["events"][0]["type"] == "ui_reply_ack"
        assert data(await value.call("studio_io", {"action": "read", "handle": handle}))["events"] == []
        assert not socket.closed
        await value.close()
        assert socket.closed
    asyncio.run(run())


@pytest.mark.parametrize("args", [
    {"action": "open", "session_id": "../native", "creature_id": "c", "request_id": "request_01"},
    {"action": "open", "session_id": "native", "creature_id": "c"},
    {"action": "status", "handle": "foreign", "frame": {"type": "input"}},
    {"action": "write", "handle": "foreign", "request_id": "request_01", "frame": {"type": "unknown"}},
    {"action": "write", "handle": "foreign", "request_id": "request_01", "frame": {"type": "ui_reply"}},
    {"action": "write", "handle": "foreign", "request_id": "request_01", "frame": {"type": "input", "event_id": "e", "content": ""}},
    {"action": "write", "handle": "foreign", "request_id": "request_01", "frame": {"type": "input", "event_id": "e", "content": "x", "url": "ws://evil"}},
    {"action": "write", "handle": "foreign", "request_id": "request_01", "frame": {"type": "widget_state", "event_id": "e", "state": []}},
    {"action": "write", "handle": "foreign", "request_id": "request_01", "frame": {"type": "input", "event_id": "e", "content": "汉" * 6000}},
    {"action": "read", "handle": "foreign", "dry_run": True},
    {"action": "close", "handle": "foreign"},
    {"action": "open", "session_id": "s", "creature_id": "c", "request_id": "short"},
])
def test_invalid_input_no_receipt_no_network(io, monkeypatch, args):
    _, value = io
    monkeypatch.setattr(value, "_snapshot", lambda: pytest.fail("validation before credentials"))
    result = asyncio.run(value.call("studio_io", args))
    assert result.isError and not value.db_path.exists()


def test_dry_run_open_write_close_no_send_no_new_receipts(io, monkeypatch):
    _, value = io
    async def run():
        socket = Socket()
        calls = connect(value, monkeypatch, socket)
        dry = data(await value.call("studio_io", {"action": "open", "session_id": "s", "creature_id": "c", "request_id": "dry_open_io_01"}))
        assert dry["dry_run"] and not calls and not value.db_path.exists()
        handle = await open_io(value)
        for action, extra in (("write", {"frame": FRAMES[0]}), ("close", {})):
            dry = data(await value.call("studio_io", {"action": action, "handle": handle, "request_id": "dry_" + action + "_request", **extra}))
            assert dry["dry_run"] and not dry["accepted"]
        with sqlite3.connect(value.db_path) as db:
            assert db.execute("SELECT count(*) FROM studio_stream_receipts").fetchone() == (1,)
        assert not socket.closed and not socket.sent
        await value.close()
    asyncio.run(run())


def test_close_durable_and_restart_never_reopens(io, monkeypatch):
    module, value = io
    async def run():
        socket = Socket()
        calls = connect(value, monkeypatch, socket)
        handle = await open_io(value)
        args = {"action": "close", "handle": handle, "request_id": "close_io_request", "dry_run": False}
        assert data(await value.call("studio_io", args))["accepted"]
        assert socket.closed and value._handles[handle].task.done()
        assert data(await value.call("studio_io", args))["replayed"]
        restarted = module.StudioIO(value.config_path)
        new_calls = connect(restarted, monkeypatch, Socket())
        result = data(await restarted.call("studio_io", {"action": "open", "session_id": "native-session",
            "creature_id": "native-creature", "request_id": "open_io_request_01", "dry_run": False}))
        assert result["replayed"] and not result["handle_available"] and not new_calls and len(calls) == 1
        await restarted.close()
        await value.close()
    asyncio.run(run())


def test_send_uncertainty_conflict_and_secret_free_receipts(io, monkeypatch):
    _, value = io
    async def run():
        socket = Socket()
        connect(value, monkeypatch, socket)
        handle = await open_io(value)
        socket.send_error = OSError(COOKIE + TOKEN)
        frame = {"type": "ui_reply", "event_id": "event-id", "values": {"text": "sensitive user answer"}}
        args = {"action": "write", "handle": handle, "request_id": "write_uncertain_io", "dry_run": False, "frame": frame}
        result = await value.call("studio_io", args)
        assert result.isError and data(result)["state"] == "uncertain" and socket.closed
        assert data(await value.call("studio_io", args))["replayed"] and len(socket.sent) == 1
        conflict = await value.call("studio_io", {**args, "frame": {**frame, "values": {"text": "different"}}})
        assert data(conflict)["error"]["code"] == "request_id_conflict"
        raw = value.db_path.read_bytes()
        for text in (COOKIE, TOKEN, "sensitive user answer"):
            assert text.encode() not in raw and text not in json.dumps(result.model_dump())
        await value.close()
    asyncio.run(run())


def test_self_overlapping_secret_not_reconstructable_across_io_events(io, monkeypatch):
    _, value = io
    secret = "SYNTHETIC_OUTPUT_S"
    monkeypatch.setattr(value, "_snapshot", lambda: ({"Cookie": "kt_launch=" + secret}, (secret,)))
    async def run():
        socket = Socket([{"type": "output", "data": secret}, {"type": "output", "data": "\n"}])
        connect(value, monkeypatch, socket)
        handle = await open_io(value)
        for _ in range(10):
            await asyncio.sleep(0)
        result = data(await value.call("studio_io", {"action": "read", "handle": handle}))
        joined = "".join(event["data"] for event in result["events"])
        assert secret not in joined and secret[:-1] not in joined
        assert "[redacted]" in joined
        await value.close()
    asyncio.run(run())


def test_socket_snapshot_and_sanitizer_output(io, monkeypatch):
    module, original = io
    import studio_streams
    value = module.StudioIO(original.config_path, sanitizer=lambda event: studio_streams._sanitize(event, ("vault-secret",)))
    async def run():
        socket = Socket([{"type": "ui", "content": "vault-secret " + COOKIE, TOKEN: "echo"}])
        calls = connect(value, monkeypatch, socket)
        handle = await open_io(value)
        monkeypatch.setattr(studio_streams, "load_credentials", lambda path: StudioCredentials())
        for _ in range(10):
            await asyncio.sleep(0)
        read = data(await value.call("studio_io", {"action": "read", "handle": handle}))
        raw = json.dumps(read)
        assert all(secret not in raw for secret in (COOKIE, TOKEN, "vault-secret"))
        assert calls[0][1]["Authorization"] == "Bearer " + TOKEN
        await value.close()
    asyncio.run(run())


def test_lifespan_cancels_open_and_preserves_uncertain_reservation(io, monkeypatch):
    _, value = io
    async def run():
        started = asyncio.Event()
        async def blocked(*args):
            started.set()
            await asyncio.Event().wait()
        monkeypatch.setattr(value, "_connect", blocked)
        args = {"action": "open", "session_id": "s", "creature_id": "c", "request_id": "cancel_open_io_01", "dry_run": False}
        task = asyncio.create_task(value.call("studio_io", args))
        await started.wait()
        await value.close()
        assert task.cancelled() and not value._calls and value._opening == 0
        replay = value._claim({"action": "open", "session_id": "s", "creature_id": "c", "request_id": "cancel_open_io_01", "tool": "studio_io"})
        assert replay["replayed"] and replay["state"] == "uncertain"
    asyncio.run(run())


def test_transport_route_restrictions_and_disabled_logging(io):
    _, value = io
    async def run():
        for path in ("ws://evil/ws/sessions/a/creatures/b/chat", "/ws/sessions/a/creatures/b/pty", "/ws/logs",
                     "/ws/sessions/a%2f../creatures/b/chat", "/ws/sessions/a/creatures/b/chat?x=1"):
            with pytest.raises(Exception):
                value._connect(path, {})
        connector = value._connect("/ws/sessions/a/creatures/b/chat", {"Cookie": "kt_launch=" + COOKIE})
        assert connector.proxy is None and connector.logger.disabled
        exception = RuntimeError(COOKIE)
        assert connector.process_redirect(exception) is exception
    asyncio.run(run())


def test_receipt_ids_isolated_from_terminal_and_replay_within_each_domain(io, monkeypatch):
    module, value = io
    terminal = module.StudioStreams(value.config_path)
    async def run():
        chat_socket, terminal_socket = Socket(), Socket()
        chat_calls = connect(value, monkeypatch, chat_socket)
        terminal_calls = connect(terminal, monkeypatch, terminal_socket)
        args = {"action": "open", "session_id": "native-session", "creature_id": "native-creature",
                "request_id": "same_external_request", "dry_run": False}
        terminal_first = await terminal.call("studio_terminal", args)
        chat_first = await value.call("studio_io", args)
        assert not terminal_first.isError and not chat_first.isError
        assert data(terminal_first)["accepted"] and data(chat_first)["accepted"]
        assert data(terminal_first)["handle"] != data(chat_first)["handle"]
        assert data(await terminal.call("studio_terminal", args))["replayed"]
        assert data(await value.call("studio_io", args))["replayed"]
        assert len(chat_calls) == len(terminal_calls) == 1
        conflict = await value.call("studio_io", {**args, "creature_id": "different"})
        assert data(conflict)["error"]["code"] == "request_id_conflict"
        with sqlite3.connect(value.db_path) as db:
            assert db.execute("SELECT count(*) FROM studio_stream_receipts").fetchone() == (2,)
        restarted = module.StudioIO(value.config_path)
        replay = data(await restarted.call("studio_io", args))
        assert replay["replayed"] and not replay["handle_available"]
        await restarted.close()
        await terminal.close()
        await value.close()
    asyncio.run(run())


@pytest.mark.parametrize("channel,path", [("extension_owner", "/ws/extensions/owner"), ("app_update", "/ws/app/update")])
def test_additional_native_channels_explicit_admission_never_replay(io, monkeypatch, channel, path):
    module, value = io
    async def run():
        socket = Socket([{"type": "progress", "phase": "done", "restart-required": True}])
        calls = connect(value, monkeypatch, socket)
        args = {"action": "open", "channel": channel, "request_id": "extra_channel_request"}
        dry = data(await value.call("studio_io", args))
        assert dry["dry_run"] and dry["would_start_update"] == (channel == "app_update")
        assert not calls and not value.db_path.exists()
        actual = {**args, "dry_run": False}
        first = await value.call("studio_io", actual)
        assert not first.isError and data(first)["channel"] == channel
        assert data(first)["accepted"] and not data(first)["complete"]
        if channel == "app_update":
            assert data(first)["native_update_may_outlive_disconnect"]
        assert calls[0][0] == path and not socket.sent
        handle = data(first)["handle"]
        for _ in range(10):
            await asyncio.sleep(0)
        read = data(await value.call("studio_io", {"action": "read", "handle": handle}))
        assert read["events"][0]["restart-required"] is True
        assert data(await value.call("studio_io", actual))["replayed"] and len(calls) == 1
        await value.close()
        restarted = module.StudioIO(value.config_path)
        calls2 = connect(restarted, monkeypatch, Socket())
        assert data(await restarted.call("studio_io", actual))["replayed"] and not calls2
        await restarted.close()
    asyncio.run(run())


@pytest.mark.parametrize("frame", [
    {"op": "subscribe", "id": "owner-sub", "owner": "package:synthetic", "session_id": "native", "creature_id": "member"},
    {"op": "unsubscribe", "id": "owner-sub"}, {"op": "ping"},
])
def test_owner_bus_exact_frames_and_isolation(io, monkeypatch, frame):
    _, value = io
    async def run():
        owner_socket, chat_socket = Socket(), Socket()
        connect(value, monkeypatch, owner_socket)
        opened = await value.call("studio_io", {"action": "open", "channel": "extension_owner",
            "request_id": "owner_open_request", "dry_run": False})
        handle = data(opened)["handle"]
        args = {"action": "write", "handle": handle, "request_id": "owner_frame_request", "frame": frame, "dry_run": False}
        assert data(await value.call("studio_io", args))["accepted"]
        assert data(await value.call("studio_io", args))["replayed"]
        assert owner_socket.sent == [frame]
        before = value.db_path.read_bytes()
        refused = await value.call("studio_io", {**args, "request_id": "wrong_owner_frame", "frame": FRAMES[0]})
        assert refused.isError and value.db_path.read_bytes() == before
        connect(value, monkeypatch, chat_socket)
        chat_handle = await open_io(value, "chat_isolation_request")
        before = value.db_path.read_bytes()
        refused = await value.call("studio_io", {**args, "handle": chat_handle, "request_id": "wrong_chat_frame"})
        assert refused.isError and value.db_path.read_bytes() == before
        assert chat_socket.sent == []
        await value.close()
    asyncio.run(run())


@pytest.mark.parametrize("channel,frame", [("chat", FRAMES[0]), ("extension_owner", {"op": "ping"})])
def test_write_receipt_recovered_after_restart_or_handle_eviction(io, monkeypatch, channel, frame):
    module, value = io
    async def run():
        socket = Socket()
        calls = connect(value, monkeypatch, socket)
        ids = {"session_id": "s", "creature_id": "c"} if channel == "chat" else {}
        opened = await value.call("studio_io", {"action": "open", "channel": channel,
            "request_id": "recovery_open_request", "dry_run": False, **ids})
        handle = data(opened)["handle"]
        args = {"action": "write", "handle": handle, "request_id": "recovery_write_request", "frame": frame, "dry_run": False}
        assert data(await value.call("studio_io", args))["accepted"]
        assert socket.sent == [frame]
        await value.close()
        value._handles.clear()
        restarted = module.StudioIO(value.config_path)
        new_calls = connect(restarted, monkeypatch, Socket())
        before = value.db_path.read_bytes()
        replay = await restarted.call("studio_io", args)
        assert not replay.isError, data(replay)
        assert data(replay)["replayed"] and not data(replay)["handle_available"]
        # Even the original owner with evicted handle can recover its receipt.
        value._closed = False
        assert data(await value.call("studio_io", args))["replayed"]
        conflict = await restarted.call("studio_io", {**args, "frame": {"op": "unsubscribe", "id": "different"}})
        assert data(conflict)["error"]["code"] == "request_id_conflict"
        assert value.db_path.read_bytes() == before
        assert len(calls) == 1 and not new_calls and socket.sent == [frame]
        await value.close()
        await restarted.close()
    asyncio.run(run())


@pytest.mark.parametrize("frame", [FRAMES[0], {"op": "ping"}])
def test_update_is_active_open_only_and_refuses_all_frames_before_receipt(io, monkeypatch, frame):
    _, value = io
    async def run():
        socket = Socket()
        connect(value, monkeypatch, socket)
        opened = await value.call("studio_io", {"action": "open", "channel": "app_update",
            "request_id": "update_open_request", "dry_run": False})
        before = value.db_path.read_bytes()
        refused = await value.call("studio_io", {"action": "write", "handle": data(opened)["handle"],
            "request_id": "update_frame_request", "frame": frame, "dry_run": False})
        assert refused.isError and not socket.sent
        assert value.db_path.read_bytes() == before
        await value.close()
    asyncio.run(run())


@pytest.mark.parametrize("args", [
    {"action": "open", "channel": "app_update", "session_id": "s", "creature_id": "c", "request_id": "invalid_update_args"},
    {"action": "open", "channel": "extension_owner", "session_id": "s", "request_id": "invalid_owner_args"},
    {"action": "open", "channel": "arbitrary", "request_id": "invalid_channel_args"},
    {"action": "open", "channel": "app_update"},
    {"action": "write", "handle": "absent", "request_id": "invalid_owner_frame", "frame": {"op": "subscribe", "id": "x"}},
])
def test_invalid_additional_channel_never_authenticates_or_creates_receipt(io, monkeypatch, args):
    _, value = io
    monkeypatch.setattr(value, "_snapshot", lambda: pytest.fail("must reject before credentials"))
    assert asyncio.run(value.call("studio_io", args)).isError
    assert not value.db_path.exists()


def test_additional_channels_have_no_redirect_proxy_or_arbitrary_route(io):
    _, value = io
    async def run():
        for path in ("/ws/extensions/owner", "/ws/app/update"):
            connector = value._connect(path, {})
            assert connector.proxy is None and connector.logger.disabled
            error = RuntimeError("synthetic")
            assert connector.process_redirect(error) is error
        for path in ("/ws/app/update?force=1", "/ws/extensions/owner/other", "/ws/ext/anything"):
            with pytest.raises(Exception):
                value._connect(path, {})
    asyncio.run(run())


def test_open_receipt_failure_closes_new_socket(io, monkeypatch):
    _, value = io
    async def run():
        socket = Socket()
        connect(value, monkeypatch, socket)
        monkeypatch.setattr(value, "_finish", lambda *args: (_ for _ in ()).throw(sqlite3.OperationalError(TOKEN)))
        result = await value.call("studio_io", {"action": "open", "session_id": "s", "creature_id": "c",
            "request_id": "finish_failure_io", "dry_run": False})
        assert result.isError and socket.closed
        assert TOKEN not in json.dumps(result.model_dump())
        assert all(t.state == "closed" for t in value._handles.values())
        await value.close()
    asyncio.run(run())
