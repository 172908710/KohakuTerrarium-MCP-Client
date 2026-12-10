from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
import sqlite3

import pytest
from kt_mcp_client.studio_auth import StudioCredentials

ROOT = Path(__file__).resolve().parents[1]
COOKIE = "synthetic_launch_" + "Z" * 32
TOKEN = "synthetic_token_" + "Y" * 32


def stream_module():
    spec = importlib.util.spec_from_file_location("tested_studio_streams", ROOT / "control/studio_streams.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Socket:
    def __init__(self, frames=()):
        self.queue = asyncio.Queue()
        for frame in frames:
            self.queue.put_nowait(frame if isinstance(frame, (str, bytes, BaseException)) else json.dumps(frame))
        self.sent = []
        self.closed = False
        self.send_error = None

    async def recv(self):
        value = await self.queue.get()
        if isinstance(value, BaseException):
            raise value
        return value

    async def send(self, raw):
        self.sent.append(json.loads(raw))
        if self.send_error:
            raise self.send_error

    async def close(self):
        self.closed = True


@pytest.fixture
def streams(tmp_path, monkeypatch):
    module = stream_module()
    path = tmp_path / "control/control.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"version": 1, "api_base": module.API_BASE,
        "receipts_db": str(path.parent / "receipts.sqlite3"), "allowed_send": "all_existing",
        "writable_goals": "all_existing", "max_message_bytes": 1048576}), encoding="utf-8")
    credentials = StudioCredentials(COOKIE, "", TOKEN)
    monkeypatch.setattr(module, "load_credentials", lambda path: credentials)
    return module, module.StudioStreams(path)


def mock_socket(value, monkeypatch, socket):
    calls = []
    async def connect(path, headers):
        calls.append((path, dict(headers)))
        return socket
    monkeypatch.setattr(value, "_connect", connect)
    return calls


def body(result):
    return result.structuredContent


async def open_terminal(value, request_id="open_request_01"):
    result = await value.call("studio_terminal", {"action": "open", "session_id": "native-session",
        "creature_id": "native-creature", "request_id": request_id, "dry_run": False})
    assert not result.isError, body(result)
    assert body(result)["accepted"] and not body(result)["complete"]
    return body(result)["handle"]


def test_tool_contract_and_no_memory_build_watch(streams):
    module, value = streams
    tools = {tool.name: tool for tool in value.tools()}
    assert value.tool_names == {"studio_watch", "studio_terminal", "studio_memory_build"}
    assert tools["studio_watch"].annotations.readOnlyHint
    assert not tools["studio_terminal"].annotations.readOnlyHint
    assert "memory_build" not in module.FEEDS
    assert all(tool.inputSchema["additionalProperties"] is False for tool in tools.values())


@pytest.mark.parametrize("feed,ids,path", [
    ("session", {"session_id": "native"}, "/ws/sessions/native/observer"),
    ("creature", {"session_id": "native", "creature_id": "member"}, "/ws/sessions/native/creatures/member/chat"),
    ("runtime_graph", {}, "/ws/runtime/graph"),
    ("files", {"creature_id": "member"}, "/ws/files/member"),
    ("logs", {}, "/ws/logs"), ("daemon_logs", {}, "/ws/daemon/logs"),
    ("trace", {"saved_name": "saved_native"}, "/ws/sessions/saved_native/events"),
])
def test_routes_bounded_watch_never_sends(streams, monkeypatch, feed, ids, path):
    _, value = streams
    async def run():
        socket = Socket([{"type": "sample", "content": "native"}])
        calls = mock_socket(value, monkeypatch, socket)
        result = await value.call("studio_watch", {"feed": feed, **ids, "max_events": 1})
        assert not result.isError
        assert calls[0][0] == path
        assert body(result)["stop_reason"] == "max_events"
        assert body(result)["events"][0]["content"] == "native"
        assert socket.sent == [] and socket.closed
        assert not value.db_path.exists()
    asyncio.run(run())


@pytest.mark.parametrize("args", [
    {"feed": "logs", "url": "ws://evil.invalid"},
    {"feed": "memory_build", "saved_name": "saved"},
    {"feed": "session", "session_id": "../x"},
    {"feed": "session", "session_id": "x%2f.."},
    {"feed": "session", "session_id": "a\\b"},
    {"feed": "session", "session_id": "a?x"},
    {"feed": "session", "session_id": "a\n"},
    {"feed": "logs", "session_id": "unneeded"},
    {"feed": "session"}, {"feed": "logs", "max_events": True},
    {"feed": "logs", "duration_seconds": 0},
    {"feed": "logs", "max_bytes": 999999999},
])
def test_unsafe_watch_rejected_before_credentials_or_network(streams, monkeypatch, args):
    module, value = streams
    monkeypatch.setattr(module, "load_credentials", lambda path: pytest.fail("validation must precede credentials"))
    result = asyncio.run(value.call("studio_watch", args))
    assert result.isError
    assert not value.db_path.exists()


def test_connector_snapshot_disabled_logs_no_redirects_no_proxy(streams):
    _, value = streams
    async def run():
        headers, values = value._snapshot()
        connector = value._connect("/ws/runtime/graph", headers)
        headers.clear()
        assert connector.additional_headers["Cookie"] == "kt_launch=" + COOKIE
        assert connector.additional_headers["Authorization"] == "Bearer " + TOKEN
        assert connector.proxy is None and connector.logger.disabled
        from websockets.uri import parse_uri
        connection = connector.factory(parse_uri("ws://127.0.0.1:8001/ws/runtime/graph"))
        assert getattr(connection.protocol, "max_message_size", getattr(connection.protocol, "max_size", None)) == 65536
        assert (getattr(connection, "max_queue", None) == (4, None)
                or getattr(connection, "max_queue_high", None) == 4)
        exception = RuntimeError(COOKIE)
        assert connector.process_redirect(exception) is exception
        assert values == (COOKIE, TOKEN)
        newer = {"Cookie": "kt_launch=synthetic_new_snapshot"}
        second = value._connect("/ws/logs", newer)
        assert second.additional_headers != connector.additional_headers
        assert connector.additional_headers["Cookie"] == "kt_launch=" + COOKIE
        for path in ("ws://evil.invalid/ws/logs", "/ws/sessions/x/../../logs", "/ws/logs?x=1",
                     "/ws/sessions/x/memory/delete", "/ws/unknown", "/ws/logs#x"):
            with pytest.raises(Exception):
                value._connect(path, {})
    asyncio.run(run())


def test_watch_scrubs_nested_keys_and_log_secrets(streams, monkeypatch):
    _, value = streams
    async def run():
        payload = {"type": "sample", COOKIE: {"value": TOKEN}, "nested": [
            {"api-key": "unrelated-secret", "password": "another-secret", "normal": "safe"}],
            "line": "Cookie: kt_launch=" + COOKIE + "; kt_session=other-cookie Authorization: Bearer external-token "
                    "password=external-password api_key=external-key"}
        socket = Socket([payload])
        mock_socket(value, monkeypatch, socket)
        result = await value.call("studio_watch", {"feed": "logs", "max_events": 1})
        raw = json.dumps(body(result))
        for secret in (COOKIE, TOKEN, "unrelated-secret", "another-secret", "other-cookie", "external-token",
                       "external-password", "external-key"):
            assert secret not in raw
        assert body(result)["events"][0]["nested"][0]["normal"] == "safe"
    asyncio.run(run())


def test_watch_byte_bound_and_native_error_body(streams, monkeypatch):
    _, value = streams
    async def run():
        socket = Socket([{"data": "汉" * 500}])
        mock_socket(value, monkeypatch, socket)
        result = await value.call("studio_watch", {"feed": "logs", "max_bytes": 1024})
        assert body(result)["stop_reason"] == "max_bytes"
        assert body(result)["events"] == [] and socket.closed
        socket = Socket([{"type": "error", "data": COOKIE + TOKEN}])
        mock_socket(value, monkeypatch, socket)
        result = await value.call("studio_watch", {"feed": "logs"})
        assert body(result)["stop_reason"] == "native_error"
        assert COOKIE not in json.dumps(body(result))
    asyncio.run(run())


def test_watch_cancel_closes_socket_and_lifespan_closes_watch(streams, monkeypatch):
    _, value = streams
    async def run():
        socket = Socket()
        calls = mock_socket(value, monkeypatch, socket)
        task = asyncio.create_task(value.call("studio_watch", {"feed": "logs", "duration_seconds": 30}))
        while not calls:
            await asyncio.sleep(0)
        await value.close()
        assert task.cancelled() and socket.closed
        assert not value._calls
        assert (await value.call("studio_watch", {"feed": "logs"})).isError
    asyncio.run(run())


def test_terminal_owned_io_resize_drain_and_close(streams, monkeypatch):
    _, value = streams
    async def run():
        socket = Socket([{"type": "output", "data": "hello " + COOKIE}])
        calls = mock_socket(value, monkeypatch, socket)
        handle = await open_terminal(value)
        assert calls[0][0] == "/ws/sessions/native-session/creatures/native-creature/pty"
        for _ in range(10):
            await asyncio.sleep(0)
        write = await value.call("studio_terminal", {"action": "write", "handle": handle,
            "data": "echo synthetic\n", "request_id": "write_request_01", "dry_run": False})
        resize = await value.call("studio_terminal", {"action": "resize", "handle": handle,
            "rows": 40, "cols": 120, "request_id": "resize_request_01", "dry_run": False})
        assert body(write)["accepted"] and body(resize)["accepted"]
        assert socket.sent == [{"type": "input", "data": "echo synthetic\n"},
                               {"type": "resize", "rows": 40, "cols": 120}]
        read = body(await value.call("studio_terminal", {"action": "read", "handle": handle}))
        assert read["events"] == [{"type": "output", "data": "hello [redacted]"}]
        assert body(await value.call("studio_terminal", {"action": "read", "handle": handle}))["events"] == []
        await value.call("studio_terminal", {"action": "close", "handle": handle,
                                               "request_id": "close_request_01", "dry_run": False})
        assert socket.closed and value._handles[handle].task.done()
        unknown = await value.call("studio_terminal", {"action": "status", "handle": "foreign"})
        assert body(unknown)["error"]["code"] == "unknown_handle"
        await value.aclose()
    asyncio.run(run())


def test_durable_replay_conflict_and_restart_never_reopens_or_resends(streams, monkeypatch):
    module, value = streams
    async def run():
        socket = Socket()
        calls = mock_socket(value, monkeypatch, socket)
        handle = await open_terminal(value)
        assert await open_terminal(value) == handle
        assert len(calls) == 1
        args = {"action": "write", "handle": handle, "data": "sensitive original command\n",
                "request_id": "write_request_01", "dry_run": False}
        await value.call("studio_terminal", args)
        replay = body(await value.call("studio_terminal", args))
        assert replay["replayed"] and len(socket.sent) == 1
        conflict = await value.call("studio_terminal", {**args, "data": "different command"})
        assert body(conflict)["error"]["code"] == "request_id_conflict"
        restarted = module.StudioStreams(value.config_path)
        mock_socket(restarted, monkeypatch, Socket())
        replay = body(await restarted.call("studio_terminal", args))
        assert replay["replayed"] and not replay["handle_available"]
        await restarted.close()
        await value.close()
        raw = value.db_path.read_bytes()
        assert b"sensitive original command" not in raw
        assert COOKIE.encode() not in raw and TOKEN.encode() not in raw
    asyncio.run(run())


def test_uncertain_send_closes_and_never_retries(streams, monkeypatch):
    _, value = streams
    async def run():
        socket = Socket()
        mock_socket(value, monkeypatch, socket)
        handle = await open_terminal(value)
        socket.send_error = OSError(COOKIE + TOKEN)
        args = {"action": "write", "handle": handle, "data": "synthetic\n", "request_id": "write_request_01", "dry_run": False}
        first = await value.call("studio_terminal", args)
        assert first.isError and body(first)["state"] == "uncertain"
        assert socket.closed
        second = await value.call("studio_terminal", args)
        assert body(second)["replayed"] and len(socket.sent) == 1
        assert COOKIE not in json.dumps(first.model_dump())
        await value.close()
    asyncio.run(run())


def test_pending_reservation_survives_cancel_without_replay(streams, monkeypatch):
    _, value = streams
    async def run():
        started = asyncio.Event()
        attempts = []
        async def blocked(path, headers):
            attempts.append(path)
            started.set()
            await asyncio.Event().wait()
        monkeypatch.setattr(value, "_connect", blocked)
        args = {"action": "open", "session_id": "s", "creature_id": "c", "request_id": "cancel_request_01", "dry_run": False}
        task = asyncio.create_task(value.call("studio_terminal", args))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        replay = body(await value.call("studio_terminal", args))
        assert replay["state"] == "uncertain" and replay["replayed"]
        assert len(attempts) == 1 and value._opening == 0
        await value.close()
    asyncio.run(run())


def test_terminal_queue_bounded_by_count_and_bytes(streams, monkeypatch):
    module, value = streams
    async def run():
        socket = Socket([{"type": "output", "data": "x" * 10000} for _ in range(200)])
        mock_socket(value, monkeypatch, socket)
        handle = await open_terminal(value)
        for _ in range(1000):
            await asyncio.sleep(0)
            if socket.queue.empty():
                break
        terminal = value._handles[handle]
        assert terminal.bytes <= module.OUTPUT_BYTES
        assert len(terminal.events) <= module.OUTPUT_EVENTS
        assert terminal.dropped > 0
        await value.close()
    asyncio.run(run())


def test_terminal_expires_without_any_caller_activity(streams, monkeypatch):
    module, value = streams
    monkeypatch.setattr(module, "IDLE_SECONDS", 0.02)
    async def run():
        socket = Socket()
        mock_socket(value, monkeypatch, socket)
        handle = await open_terminal(value)
        await asyncio.wait_for(value._handles[handle].task, 1)
        assert socket.closed and value._handles[handle].reason == "expired"
        args = {"action": "write", "handle": handle, "data": "do not send", "request_id": "late_write_request", "dry_run": False}
        assert (await value.call("studio_terminal", args)).isError
        assert socket.sent == []
        await value.close()
    asyncio.run(run())


def test_terminal_absolute_lifetime_ignores_status_refresh(streams, monkeypatch):
    module, value = streams
    async def run():
        socket = Socket()
        mock_socket(value, monkeypatch, socket)
        handle = await open_terminal(value)
        terminal = value._handles[handle]
        terminal.created -= module.LIFETIME_SECONDS + 1
        terminal.touched = module.time.monotonic()
        status = body(await value.call("studio_terminal", {"action": "status", "handle": handle}))
        assert status["state"] == "closed" and status["reason"] == "expired"
        assert socket.closed
        await value.close()
    asyncio.run(run())


def test_concurrent_opens_enforce_limit_before_admission(streams, monkeypatch):
    module, value = streams
    monkeypatch.setattr(module, "MAX_HANDLES", 1)
    async def run():
        started, release = asyncio.Event(), asyncio.Event()
        calls = []
        socket = Socket()
        async def connect(path, headers):
            calls.append(path)
            started.set()
            await release.wait()
            return socket
        monkeypatch.setattr(value, "_connect", connect)
        first = asyncio.create_task(open_terminal(value, "first_open_request"))
        await started.wait()
        second = await value.call("studio_terminal", {"action": "open", "session_id": "s", "creature_id": "c",
            "request_id": "second_open_request", "dry_run": False})
        assert body(second)["error"]["code"] == "terminal_limit" and len(calls) == 1
        release.set()
        await first
        await value.close()
    asyncio.run(run())


def test_oversized_native_frame_rejected_and_closed(streams, monkeypatch):
    module, value = streams
    async def run():
        socket = Socket(["x" * (module.FRAME_BYTES + 1)])
        mock_socket(value, monkeypatch, socket)
        result = await value.call("studio_watch", {"feed": "logs"})
        assert result.isError and body(result)["error"]["code"] == "frame_too_large"
        assert socket.closed
        await value.close()
    asyncio.run(run())


@pytest.mark.parametrize("args", [
    {"action": "open", "session_id": "../x", "creature_id": "c", "request_id": "request_01"},
    {"action": "open", "session_id": "s", "creature_id": "c"},
    {"action": "write", "handle": "foreign", "data": "汉" * 6000, "request_id": "request_01"},
    {"action": "write", "handle": "foreign", "data": "x", "request_id": "short"},
    {"action": "resize", "handle": "foreign", "rows": 0, "cols": 80, "request_id": "request_01"},
    {"action": "status", "handle": "foreign", "data": "unexpected"},
])
def test_terminal_validation_before_receipts_or_network(streams, monkeypatch, args):
    _, value = streams
    monkeypatch.setattr(value, "_connect", lambda *args: pytest.fail("must not connect"))
    assert asyncio.run(value.call("studio_terminal", args)).isError
    assert not value.db_path.exists()


def test_receipt_table_isolated_and_credentials_not_stored_as_request_id(streams, monkeypatch):
    _, value = streams
    with sqlite3.connect(value.db_path) as db:
        db.execute("CREATE TABLE unrelated (content TEXT)")
        db.execute("INSERT INTO unrelated VALUES ('preserve')")
    async def run():
        mock_socket(value, monkeypatch, Socket())
        await open_terminal(value, COOKIE)
        await value.close()
    asyncio.run(run())
    with sqlite3.connect(value.db_path) as db:
        assert db.execute("SELECT content FROM unrelated").fetchone() == ("preserve",)
        assert db.execute("SELECT count(*) FROM studio_stream_receipts").fetchone() == (1,)
    assert COOKIE.encode() not in value.db_path.read_bytes()


def test_default_dry_run_no_network_no_receipt_and_memory_explicit_start(streams, monkeypatch):
    _, value = streams
    async def run():
        socket = Socket([{"phase": "scan", "percent": 1}])
        calls = mock_socket(value, monkeypatch, socket)
        terminal_args = {"action": "open", "session_id": "s", "creature_id": "c", "request_id": "dry_open_request"}
        result = body(await value.call("studio_terminal", terminal_args))
        assert result["dry_run"] and not result["accepted"]
        build_args = {"saved_name": "saved", "request_id": "memory_build_request", "max_events": 1}
        dry = body(await value.call("studio_memory_build", build_args))
        assert dry["dry_run"] and not calls and not value.db_path.exists()
        first = body(await value.call("studio_memory_build", {**build_args, "dry_run": False}))
        assert first["accepted"] and not first["complete"]
        assert first["native_job_may_outlive_disconnect"] and first["events"][0]["phase"] == "scan"
        assert calls[0][0] == "/ws/sessions/saved/memory/build" and socket.closed
        second = body(await value.call("studio_memory_build", {**build_args, "dry_run": False}))
        assert second["replayed"] and "events" not in second and len(calls) == 1
        conflict = await value.call("studio_memory_build", {**build_args, "saved_name": "another", "dry_run": False})
        assert body(conflict)["error"]["code"] == "request_id_conflict"
        await value.close()
    asyncio.run(run())


def test_split_credentials_and_labels_redacted_across_terminal_reads(streams, monkeypatch):
    _, value = streams
    async def run():
        socket = Socket([{"type": "output", "data": TOKEN[:20]}])
        mock_socket(value, monkeypatch, socket)
        handle = await open_terminal(value)
        for _ in range(10):
            await asyncio.sleep(0)
        first = body(await value.call("studio_terminal", {"action": "read", "handle": handle}))
        assert TOKEN[:20] not in json.dumps(first)
        for text in (TOKEN[20:] + " done ", "Authoriz", "ation: Bearer ", "split-secret", "-continuation", " safe"):
            socket.queue.put_nowait(json.dumps({"type": "output", "data": text}))
        for _ in range(40):
            await asyncio.sleep(0)
        second = body(await value.call("studio_terminal", {"action": "read", "handle": handle}))
        joined = "".join(event["data"] for event in second["events"])
        assert TOKEN not in joined and "split-secret" not in joined and "-continuation" not in joined
        assert "safe" in joined
        await value.close()
    asyncio.run(run())


@pytest.mark.parametrize("secret", ["SYNTHETIC_OUTPUT_S", "abcabc", "pässwörd-p"])
def test_complete_self_overlapping_secret_is_redacted_before_carry(streams, secret):
    module, _ = streams
    # Test all two-chunk boundaries and the exact previously leaking complete
    # credential followed by a delimiter. Aggregate output as a real reader can.
    for offset in range(len(secret) + 1):
        redactor = module._TextRedactor((secret,))
        chunks = (secret[:offset], secret[offset:], "\n", "harmless.\n")
        rendered = "".join(redactor.feed(chunk, (secret,)) for chunk in chunks)
        assert secret not in rendered
        assert "[redacted]" in rendered
        assert "harmless" in rendered
    redactor = module._TextRedactor((secret,))
    # If a complete occurrence ends in an ambiguous prefix, the new algorithm
    # may withhold it until a real delimiter instead of emitting a placeholder
    # immediately. Either way, no original fragment crosses the boundary.
    first = redactor.feed(secret, (secret,))
    second = redactor.feed("\n", (secret,))
    assert secret not in first + second
    assert first + second == "[redacted]\n"


def test_labeled_credential_suppresses_continuation_using_original_boundaries(streams):
    module, _ = streams
    secret = "KNOWN_VALUE_9"
    redactor = module._TextRedactor((secret,))
    first = redactor.feed("password=" + secret, (secret,))
    second = redactor.feed("PRIVATE_SUFFIX\n", (secret,))
    assert secret not in first + second
    assert "PRIVATE_SUFFIX" not in first + second
    assert "[redacted]" in first
    assert second == "\n"


def test_active_suppression_does_not_use_redaction_placeholder_as_delimiter(streams):
    module, _ = streams
    secret = "KNOWN_VALUE_9"
    redactor = module._TextRedactor((secret,))
    first = redactor.feed("password=UNKNOWN_PREFIX", (secret,))
    second = redactor.feed(secret + "PRIVATE_SUFFIX", (secret,))
    third = redactor.feed("\n normal output.\n", (secret,))
    assert "UNKNOWN_PREFIX" not in first
    assert second == ""
    assert "PRIVATE_SUFFIX" not in first + second + third
    assert "normal output" in third


def test_large_overlap_boundary_visits_each_span_once(streams):
    import time
    module, _ = streams
    secret = "abcabc"
    raw = "abc" * 21000
    assert len(raw.encode()) < module.FRAME_BYTES
    spans = module._known_spans(raw, (secret,))
    assert len(spans) == 20999
    class CountedSpans:
        visits = 0
        def __reversed__(self):
            for span in reversed(spans):
                self.visits += 1
                yield span
    counted = CountedSpans()
    assert module._overlap_boundary(counted, len(raw) - 3) == 0
    assert counted.visits == len(spans)
    started = time.monotonic()
    redactor = module._TextRedactor((secret,))
    rendered = redactor.feed(raw, (secret,)) + redactor.feed("abc\n", (secret,))
    assert secret not in rendered
    assert len(redactor.pending) <= 16384
    # Generous watchdog only; the structural visit count establishes scaling.
    assert time.monotonic() - started < 5


def test_kmp_suffix_matches_original_prefix_rule(streams):
    import random
    module, _ = streams
    rng = random.Random(817)
    for _ in range(1000):
        text = "".join(rng.choice("aAbBc]") for _ in range(rng.randrange(1, 100)))
        candidate = "".join(rng.choice("aAbBc]") for _ in range(rng.randrange(1, 30)))
        expected = max((n for n in range(1, min(len(candidate), len(text) + 1))
                        if text.lower().endswith(candidate[:n].lower())), default=0)
        assert module._partial_suffix_length(text, candidate) == expected


@pytest.mark.parametrize("raw", ["abcabcabcabc\n", "abcabcabcabcabc\n", "abcabcab" + "cabc\n"])
def test_repeated_overlapping_occurrences_never_reconstruct_across_chunks(streams, raw):
    module, _ = streams
    secret = "abcabc"
    # Every three-way split includes the reported abcabcabc / abc boundary
    # and a partial suffix extending beyond a complete credential span.
    for first in range(len(raw) + 1):
        for second in range(first, len(raw) + 1):
            redactor = module._TextRedactor((secret,))
            out = "".join(redactor.feed(chunk, (secret,)) for chunk in (raw[:first], raw[first:second], raw[second:]))
            assert secret not in out
            assert "[redacted]" in out
    assert module._sanitize("abcabcabc", (secret,)) == "[redacted]"


def test_carry_never_contains_redaction_marker_with_second_secret_prefix(streams):
    module, _ = streams
    secrets = ("KNOWN_VALUE_9", "]OTHER_VALUE")
    redactor = module._TextRedactor(secrets)
    first = redactor.feed("password=KNOWN_VALUE_9", secrets)
    assert redactor.pending == ""
    assert redactor.suppress is True
    second = redactor.feed("PRIVATE_SUFFIX\n", secrets)
    assert "KNOWN_VALUE_9" not in first + second
    assert "PRIVATE_SUFFIX" not in first + second
    assert second == "\n"


def test_deterministic_credential_chunk_permutations_preserve_privacy(streams):
    import random
    module, _ = streams
    rng = random.Random(5819)
    cases = 0
    for secret in ("SYNTHETIC_OUTPUT_S", "abcabc", "KNOWN_VALUE_9", "pässwörd-p"):
        secrets = (secret, "]OTHER_VALUE")
        for label in ("", "password=", "Authorization: Bearer ", "api_key=", "kt_session="):
            raw = label + secret + ("PRIVATE_SUFFIX" if label else "") + "\nnormal output.\n"
            for _ in range(100):
                redactor = module._TextRedactor(secrets)
                points = sorted({0, len(raw), *(rng.randrange(len(raw) + 1) for _ in range(8))})
                out = "".join(redactor.feed(raw[a:b], secrets) for a, b in zip(points, points[1:]))
                assert secret not in out
                assert not label or "PRIVATE_SUFFIX" not in out
                assert "normal output" in out
                cases += 1
    assert cases == 2000


@pytest.mark.parametrize("tool", ["studio_watch", "studio_terminal"])
def test_watch_and_terminal_do_not_release_reconstructable_secret_chunks(streams, monkeypatch, tool):
    module, value = streams
    secret = "SYNTHETIC_OUTPUT_S"
    monkeypatch.setattr(module, "load_credentials", lambda path: StudioCredentials(secret, "", ""))
    async def run():
        socket = Socket([{"type": "output", "data": secret}, {"type": "output", "data": "\n"}])
        mock_socket(value, monkeypatch, socket)
        if tool == "studio_watch":
            result = body(await value.call(tool, {"feed": "logs", "max_events": 2}))
            events = result["events"]
            assert socket.closed
        else:
            handle = await open_terminal(value)
            for _ in range(10):
                await asyncio.sleep(0)
            events = body(await value.call(tool, {"action": "read", "handle": handle}))["events"]
        joined = "".join(event["data"] for event in events)
        assert secret not in joined
        assert secret[:-1] not in joined
        assert "[redacted]" in joined
        await value.close()
    asyncio.run(run())


def test_finish_failure_closes_new_terminal_and_preserves_uncertainty(streams, monkeypatch):
    _, value = streams
    async def run():
        socket = Socket()
        calls = mock_socket(value, monkeypatch, socket)
        original_finish = value._finish
        def fail(*args):
            raise sqlite3.OperationalError("synthetic disk failure " + COOKIE)
        monkeypatch.setattr(value, "_finish", fail)
        args = {"action": "open", "session_id": "s", "creature_id": "c", "request_id": "finish_fail_request", "dry_run": False}
        first = await value.call("studio_terminal", args)
        assert first.isError and socket.closed and COOKIE not in json.dumps(first.model_dump())
        assert all(terminal.state == "closed" for terminal in value._handles.values())
        monkeypatch.setattr(value, "_finish", original_finish)
        replay = body(await value.call("studio_terminal", args))
        assert replay["replayed"] and replay["state"] == "uncertain" and len(calls) == 1
        await value.close()
    asyncio.run(run())


def test_optional_vault_sanitizer_applies_and_fails_closed(streams, monkeypatch):
    module, original = streams
    seen = []
    def sanitize(event):
        seen.append(event)
        return module._sanitize(event, ("synthetic-vault-secret",))
    value = module.StudioStreams(original.config_path, sanitizer=sanitize)
    async def run():
        socket = Socket([{"type": "output", "data": "synthetic-vault-secret " + COOKIE}])
        mock_socket(value, monkeypatch, socket)
        watch = body(await value.call("studio_watch", {"feed": "logs", "max_events": 1}))
        assert "synthetic-vault-secret" not in json.dumps(watch) and COOKIE not in json.dumps(watch)
        assert seen and COOKIE not in json.dumps(seen)
        def failed(event):
            raise RuntimeError("synthetic-vault-secret")
        value._sanitizer = failed
        socket = Socket([{"data": "synthetic-vault-secret"}])
        mock_socket(value, monkeypatch, socket)
        result = await value.call("studio_watch", {"feed": "logs", "max_events": 1})
        assert result.isError and body(result)["error"]["code"] == "sanitizer_unavailable"
        assert "synthetic-vault-secret" not in json.dumps(result.model_dump()) and socket.closed
        await value.close()
    asyncio.run(run())


def test_ws_auth_denial_sanitized_and_durable(streams, monkeypatch):
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response
    from websockets.datastructures import Headers
    _, value = streams
    async def run():
        attempts = []
        async def denied(path, headers):
            attempts.append(path)
            raise InvalidStatus(Response(401, "Denied", Headers(), body=(COOKIE + TOKEN).encode()))
        monkeypatch.setattr(value, "_connect", denied)
        args = {"action": "open", "session_id": "s", "creature_id": "c", "request_id": "deny_request_01", "dry_run": False}
        first = await value.call("studio_terminal", args)
        assert body(first)["error"]["code"] == "studio_auth_required"
        assert COOKIE not in json.dumps(first.model_dump())
        assert body(await value.call("studio_terminal", args))["replayed"]
        assert len(attempts) == 1
        await value.close()
    asyncio.run(run())
