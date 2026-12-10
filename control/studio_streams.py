"""Bounded, localhost-only Studio monitors and process-owned PTY handles.

Native api/ws contracts were inspected in 2.2.1.dev20261102. In particular,
/ws/sessions/{name}/memory/build STARTS work and is deliberately NOT a watch
feed. No UI navigation, session resume, shell replay, or credential discovery.

Only receipt fingerprints and admission metadata are durable. PTY handles and
output die with this process. A durable reservation is committed BEFORE opening
or sending; an uncertain receipt is never retried, including after restart.
`accepted` means socket admission/send only, NEVER command completion.
"""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import closing
import copy
import hashlib
import json
import logging
from pathlib import Path
import re
import secrets
import sqlite3
import time
from urllib.parse import quote, unquote

from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from kt_mcp_client.studio_auth import StudioAuthError, auth_failure_message, load_credentials

API_BASE = "http://127.0.0.1:8001"
WS_BASE = "ws://127.0.0.1:8001"
FRAME_BYTES = 65536
OUTPUT_BYTES = 262144
OUTPUT_EVENTS = 128
INPUT_BYTES = 16384
MAX_HANDLES = 8
IDLE_SECONDS = 120.0
LIFETIME_SECONDS = 900.0
SEND_SECONDS = 5.0
FEEDS = ("session", "creature", "runtime_graph", "files", "logs", "daemon_logs", "trace")
REQUEST_PATTERN = r"[A-Za-z0-9_-]{8,128}"
SECRET_KEY = re.compile(
    r"password|passwd|secret|token|api[_-]?key|authorization|cookie|credential|config_snapshot", re.I)
SECRET_TEXT = re.compile(
    r"(?i)(\b(?:authorization\s*[:=]\s*(?:bearer\s+)?|bearer\s+|"
    r"(?:kt_launch|kt_session|password|passwd|secret|token|api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"client[_-]?secret)\s*[\"']?\s*[:=]\s*[\"']?))([^\s\"';,}\]]+)")


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _known_spans(text, secret_values):
    """Find ALL credential occurrences, including self-overlapping matches."""
    spans = []
    for secret in {s for s in secret_values if s}:
        start = text.find(secret)
        while start >= 0:
            spans.append((start, start + len(secret)))
            start = text.find(secret, start + 1)
    return sorted(spans)


def _overlap_boundary(spans, cut):
    """Withhold a connected overlap component in ONE sorted reverse scan."""
    for start, end in reversed(spans):
        if start < cut < end:
            cut = start
    return cut


def _partial_suffix_length(text, candidate):
    """Linear KMP suffix/prefix match; never rescan the full frame per prefix."""
    candidate = candidate.casefold()
    if len(candidate) <= 1:
        return 0
    tail = text[-(len(candidate) - 1):].casefold()
    # Work on integers with an impossible separator so arbitrary Unicode secret
    # characters (including NUL) cannot impersonate the separator.
    sequence = [ord(c) for c in candidate] + [-1] + [ord(c) for c in tail]
    prefix = [0] * len(sequence)
    for index in range(1, len(sequence)):
        length = prefix[index - 1]
        while length and sequence[index] != sequence[length]:
            length = prefix[length - 1]
        if sequence[index] == sequence[length]:
            length += 1
        prefix[index] = length
    return min(prefix[-1], len(text))


def _redact_known(text, secret_values):
    spans = _known_spans(text, secret_values)
    merged = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    parts, previous = [], 0
    for start, end in merged:
        parts.extend((text[previous:start], "[redacted]"))
        previous = end
    parts.append(text[previous:])
    return "".join(parts)


def _sanitize(value, secret_values=(), depth=0):
    """Scrub keys too: a remote endpoint can reflect headers in object keys."""
    if depth > 32:
        return "[depth limit]"
    if isinstance(value, str):
        # Remove the whole original labeled value before exact substitutions;
        # a synthetic marker's ']' must not truncate a labeled secret match.
        value = SECRET_TEXT.sub(lambda m: m[1] + "[redacted]", value)
        return _redact_known(value, secret_values)
    if isinstance(value, dict):
        return {_sanitize(k, secret_values, depth + 1):
                ("[redacted]" if SECRET_KEY.search(k) else _sanitize(v, secret_values, depth + 1))
                for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize(v, secret_values, depth + 1) for v in value]
    return value


class StreamError(Exception):
    def __init__(self, code, message):
        self.data = {"code": code, "message": message}
        super().__init__(message)


def _string(**kw):
    return {"type": "string", "minLength": 1, "maxLength": 512, **kw}


def _int(low, high, default=None):
    return {"type": "integer", "minimum": low, "maximum": high,
            **({"default": default} if default is not None else {})}


IDENTITIES = {"session_id": _string(), "creature_id": _string(), "saved_name": _string()}
REQUEST = _string(maxLength=128, pattern=REQUEST_PATTERN)
TOOL_SPECS = {
    "studio_watch": (
        "Read a bounded live Studio feed, then disconnect. Uses native IDs; trace uses saved_name. "
        "No resume, writes, or navigation. session is shared-channel observer; creature is passive "
        "chat attach. Logs/trace may contain sensitive user data (credentials are redacted). "
        "Memory-build is NOT a passive feed: its native handshake starts indexing, so it is excluded. "
        "Stops at duration, event or UTF-8 byte bound; gaps/disconnects are not recovered.",
        {"feed": _string(enum=list(FEEDS)), **IDENTITIES,
         "duration_seconds": _int(1, 30, 5), "max_events": _int(1, 100, 30),
         "max_bytes": _int(1024, OUTPUT_BYTES, 65536)}, ["feed"]),
    "studio_terminal": (
        "Explicit interactive shell in a native creature working directory. open requires session_id, "
        "creature_id, request_id. write requires handle,data,request_id; resize requires handle,rows,cols,"
        "request_id. read/status require handle; close requires handle and request_id. Mutations "
        "default dry_run=true; set false to act. Handles belong ONLY to this process, max 8 live, "
        "120s caller inactivity and 900s absolute lifetime; read drains bounded output. No reconnection "
        "or automatic resend. request_id is durable across restarts; conflicts fail and uncertain "
        "outcomes never resend. accepted=true means socket opened/frame sent, NOT command completion. "
        "Terminal output is sensitive user-requested data; credential-like values are redacted.",
        {"action": _string(enum=["open", "write", "read", "resize", "close", "status"]),
         "session_id": _string(), "creature_id": _string(), "handle": _string(maxLength=128),
         "request_id": REQUEST, "dry_run": {"type": "boolean", "default": True},
         "data": _string(minLength=1, maxLength=INPUT_BYTES),
         "rows": _int(1, 500), "cols": _int(1, 500),
         "max_events": _int(1, 100, 30), "max_bytes": _int(1024, OUTPUT_BYTES, 65536)}, ["action"]),
    "studio_memory_build": (
        "Explicitly START native saved-session memory indexing over WebSocket, not a passive watch. "
        "dry_run defaults true; false requires durable request_id. Connection is bounded; disconnect "
        "does NOT reliably cancel native work. Progress is partial and accepted is not completion. "
        "Never reconnects/restarts on replay, including uncertain outcomes. Native default build options only.",
        {"saved_name": _string(), "request_id": REQUEST,
         "dry_run": {"type": "boolean", "default": True},
         "duration_seconds": _int(1, 30, 5), "max_events": _int(1, 100, 30),
         "max_bytes": _int(1024, OUTPUT_BYTES, 65536)}, ["saved_name", "request_id"]),
}


def _validate(args, props, required):
    if not isinstance(args, dict) or any(not isinstance(k, str) or k not in props for k in args):
        raise StreamError("invalid_arguments", "Unexpected Studio stream arguments")
    if any(k not in args for k in required):
        raise StreamError("invalid_arguments", "Missing required Studio stream arguments")
    for key, value in args.items():
        rule = props[key]
        if rule["type"] == "integer":
            valid = type(value) is int and rule["minimum"] <= value <= rule["maximum"]
        elif rule["type"] == "boolean":
            valid = type(value) is bool
        else:
            valid = (isinstance(value, str) and rule.get("minLength", 0) <= len(value)
                     <= rule.get("maxLength", 512))
            if valid and "pattern" in rule:
                valid = re.fullmatch(rule["pattern"], value) is not None
        if not valid or ("enum" in rule and value not in rule["enum"]):
            raise StreamError("invalid_arguments", "Invalid Studio stream argument")
    _json(args).encode("utf-8")


def _segment(value):
    if (not isinstance(value, str) or not value or value in (".", "..")
            or any(c in value for c in "/\\%?#")
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise StreamError("invalid_identity", "Unsafe native Studio identity")
    return quote(value, safe="")


def _route(feed, args):
    required = {"session": {"session_id"}, "creature": {"session_id", "creature_id"},
                "files": {"creature_id"}, "trace": {"saved_name"},
                "runtime_graph": set(), "logs": set(), "daemon_logs": set()}[feed]
    identities = set(args) & set(IDENTITIES)
    if identities != required:
        raise StreamError("invalid_arguments", "Feed requires exactly its native identity fields")
    ids = {k: _segment(args[k]) for k in required}
    if feed == "session":
        return "/ws/sessions/{session_id}/observer".format(**ids)
    if feed == "creature":
        return "/ws/sessions/{session_id}/creatures/{creature_id}/chat".format(**ids)
    if feed == "files":
        return "/ws/files/{creature_id}".format(**ids)
    if feed == "trace":
        return "/ws/sessions/{saved_name}/events".format(**ids)
    return {"runtime_graph": "/ws/runtime/graph", "logs": "/ws/logs",
            "daemon_logs": "/ws/daemon/logs"}[feed]


_ALLOWED_ROUTE = re.compile(
    r"/ws/(?:runtime/graph|logs|daemon/logs|extensions/owner|app/update|files/[^/]+|sessions/[^/]+/"
    r"(?:observer|events|memory/build|creatures/[^/]+/(?:chat|pty)))\Z")


class _LocalStudioConnect(connect):
    def process_redirect(self, exc):
        return exc


class _TextRedactor:
    """Bounded carry for tokens/labels split at arbitrary PTY/log chunk boundaries."""
    def __init__(self, secret_values):
        labels = ("authorization", "bearer ", "kt_launch", "kt_session", "password",
                  "passwd", "secret", "token", "api_key", "api-key", "access_token", "refresh_token", "client_secret")
        self.prefixes = tuple(secret_values) + labels
        self.pending = ""
        self.suppress = False

    def feed(self, text, secret_values):
        text = self.pending + text
        self.pending = ""
        if self.suppress:
            # Use original text boundaries: the synthetic '[redacted]' marker
            # must never supply a delimiter for an unfinished credential token.
            delimiter = re.search(r"[\s\"';,}\]]", text)
            if delimiter is None:
                return ""
            text = text[delimiter.start():]
            self.suppress = False
        # All carry/suppression decisions operate on ORIGINAL characters. Never
        # save any portion of an inserted '[redacted]' marker in pending.
        matches = list(SECRET_TEXT.finditer(text))
        secret_spans = _known_spans(text, secret_values)
        hold = max((_partial_suffix_length(text, candidate) for candidate in self.prefixes), default=0)
        introducer = re.search(
            r"(?i)(?:authorization|bearer|kt_launch|kt_session|password|passwd|secret|token|api[_-]?key|"
            r"access[_-]?token|refresh[_-]?token|client[_-]?secret)[\s\"':=]*$", text)
        # An Authorization scheme may itself span chunks. Keep the entire label
        # while 'Bearer' is incomplete rather than emitting the label and later
        # mistaking the scheme's whitespace for the credential's delimiter.
        auth_intro = re.search(
            r"(?i)authorization\s*[:=]\s*[\"']?(?:b(?:e(?:a(?:r(?:e(?:r)?)?)?)?)?)?\s*$", text)
        introductions = [m for m in (introducer, auth_intro) if m is not None]
        if auth_intro is not None:
            # 'Authorization: Bea...' is a partial scheme, not a completed
            # labeled value; regex backtracking must not consume it as a token.
            matches = [m for m in matches if m.start() < auth_intro.start()]
        if introductions:
            hold = max(hold, *(len(text) - m.start() for m in introductions))
        cut = len(text) - hold
        if hold:
            # A complete labeled value is emitted through WHOLE-value redaction,
            # never split merely because its tail resembles an introducer.
            cut = max((m.end() for m in matches if m.start() < cut < m.end()), default=cut)
            # Plain known values have no label to cover the continuation. Keep
            # the ENTIRE overlapping span raw until an unambiguous boundary;
            # this also covers repeated self-overlaps such as abcabcabc / abc.
            cut = _overlap_boundary(secret_spans, cut)
        if cut < len(text):
            # Bound raw carry. Any discarded text remains withheld, not output.
            self.pending, text = text[cut:][-16384:], text[:cut]
        if not self.pending and matches and matches[-1].end() == len(text):
            self.suppress = True
        return _sanitize(text, secret_values)


class _Terminal:
    def __init__(self, socket, secret_values):
        self.socket = socket
        self.secrets = secret_values
        self.created = self.touched = time.monotonic()
        self.events = deque()
        self.bytes = 0
        self.dropped = 0
        self.state = "open"
        self.reason = None
        self.task = None
        self.sending = False
        self.redactors = {}

    def enqueue(self, event):
        size = len(_json(event).encode("utf-8"))
        if size > OUTPUT_BYTES:
            self.dropped += 1
            return
        while self.events and (len(self.events) >= OUTPUT_EVENTS or self.bytes + size > OUTPUT_BYTES):
            _, old_size = self.events.popleft()
            self.bytes -= old_size
            self.dropped += 1
        self.events.append((event, size))
        self.bytes += size


class StudioStreams:
    def __init__(self, config_path, sanitizer=None):
        original = Path(config_path).absolute()
        self.config_path = original.resolve()
        self.db_path = self.config_path.parent / "receipts.sqlite3"
        try:
            if original.is_symlink() or original.parent.is_symlink() or original.parent.name != "control":
                raise ValueError
            if self.config_path.stat().st_size > 65536:
                raise ValueError
            cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
            if not isinstance(cfg, dict) or cfg.get("api_base") != API_BASE:
                raise ValueError
            configured_db = Path(cfg["receipts_db"])
            if (not configured_db.is_absolute() or configured_db != self.db_path
                    or self.db_path.is_symlink()):
                raise ValueError
        except (OSError, ValueError, TypeError, KeyError):
            raise ValueError("Invalid private Studio streams configuration") from None
        if sanitizer is not None and not callable(sanitizer):
            raise ValueError("Studio streams sanitizer must be callable")
        self._sanitizer = sanitizer
        self._handles = {}
        self._opening = 0
        self._closed = False
        self._calls = set()

    @property
    def tool_names(self):
        return set(TOOL_SPECS)

    def tools(self):
        return [Tool(name=name, description=desc,
                     inputSchema={"type": "object", "properties": copy.deepcopy(props),
                                  "required": required[:], "additionalProperties": False},
                     annotations=ToolAnnotations(readOnlyHint=name == "studio_watch",
                         destructiveHint=name == "studio_terminal", idempotentHint=False,
                         openWorldHint=False))
                for name, (desc, props, required) in TOOL_SPECS.items()]

    @staticmethod
    def _result(data, error=False):
        return CallToolResult(content=[TextContent(type="text", text=_json(data))],
                              structuredContent=data, isError=error)

    async def call(self, name, arguments):
        task = asyncio.current_task()
        self._calls.add(task)
        try:
            if self._closed:
                raise StreamError("streams_closed", "Studio streams owner has shut down")
            if name not in TOOL_SPECS:
                raise StreamError("unknown_tool", "Unknown Studio stream tool")
            _, props, required = TOOL_SPECS[name]
            _validate(arguments, props, required)
            args = copy.deepcopy(arguments)
            if name == "studio_watch":
                data = await self._watch(args)
            elif name == "studio_memory_build":
                data = await self._memory_build(args)
            else:
                data = await self._terminal(args)
            if "request_id" in arguments:
                data["request_id_sha256"] = hashlib.sha256(arguments["request_id"].encode("utf-8")).hexdigest()
            return self._result(data, "error" in data)
        except StreamError as exc:
            return self._result({"error": exc.data}, True)
        except StudioAuthError:
            return self._result({"error": {"code": "studio_auth_invalid",
                "message": "Studio local credentials unavailable; keep desktop Studio open."}}, True)
        except asyncio.CancelledError:
            raise
        except (ValueError, TypeError, UnicodeError, RecursionError):
            return self._result({"error": {"code": "invalid_arguments",
                "message": "Arguments or native frames must be bounded UTF-8 JSON"}}, True)
        except Exception as exc:
            return self._result({"error": self._error(exc)}, True)
        finally:
            self._calls.discard(task)

    @staticmethod
    def _error(exc):
        if isinstance(exc, StudioAuthError):
            return {"code": "studio_auth_invalid", "message": "Studio local credentials unavailable"}
        if isinstance(exc, InvalidStatus) and exc.response.status_code in (401, 403):
            return {"code": "studio_auth_required", "message": auth_failure_message(launch_gate=True)}
        return {"code": "stream_unavailable", "message": "Native Studio stream disconnected or unavailable"}

    def _snapshot(self):
        credentials = load_credentials(self.config_path.parent / "studio-auth.json")
        return (credentials.headers(), tuple(v for v in (credentials.launch_cookie,
                credentials.session_cookie, credentials.bearer_token) if v))

    def _connect(self, path, headers):
        # Only internally built routes. No caller URL, query, navigation or redirect.
        if (not isinstance(path, str) or not _ALLOWED_ROUTE.fullmatch(path)
                or any(c in path for c in "\\?#") or ".." in path
                or any(ord(c) < 32 or ord(c) == 127 for c in path)):
            raise StreamError("invalid_route", "Non-allowlisted Studio WebSocket route")
        # Do not allow percent-encoded traversal even through this private seam.
        decoded = unquote(path)
        if (any(part in (".", "..") for part in decoded.split("/"))
                or "\\" in decoded or "?" in decoded or "#" in decoded
                or _ALLOWED_ROUTE.fullmatch(decoded) is None):
            raise StreamError("invalid_route", "Unsafe encoded Studio WebSocket route")
        logger = logging.getLogger("kt_mcp_client.private_studio_streams")
        logger.disabled = True
        return _LocalStudioConnect(WS_BASE + path, additional_headers=dict(headers),
            origin=API_BASE, proxy=None, logger=logger, open_timeout=10,
            close_timeout=2, max_size=FRAME_BYTES, max_queue=4, write_limit=32768)

    @staticmethod
    def _decode(raw, secret_values, redactors=None):
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        if len(raw.encode("utf-8")) > FRAME_BYTES:
            raise StreamError("frame_too_large", "Native Studio frame exceeded size limit")
        try:
            event = json.loads(raw)
        except ValueError:
            event = {"type": "text", "data": raw}
        # Error bodies can contain arbitrary reflected headers and runtime data.
        if isinstance(event, dict) and (event.get("type") == "error" or event.get("status") in ("error", "failed")):
            return {"type": "error", "message": "Native Studio reported a stream error"}
        if redactors is not None and isinstance(event, dict):
            for key in ("data", "line", "text", "content"):
                if isinstance(event.get(key), str):
                    redactor = redactors.setdefault(key, _TextRedactor(secret_values))
                    event[key] = redactor.feed(event[key], secret_values)
        return _sanitize(event, secret_values)

    def _event_frame(self, raw, secret_values, redactors):
        event = self._decode(raw, secret_values, redactors)
        if self._sanitizer is not None:
            try:
                event = self._sanitizer(event)
                _json(event).encode("utf-8")
            except Exception:
                raise StreamError("sanitizer_unavailable", "Native Studio output withheld by privacy guard") from None
        # The optional privacy callback must not reintroduce socket credentials.
        return _sanitize(event, secret_values)

    @staticmethod
    async def _close_socket(socket):
        try:
            await asyncio.wait_for(socket.close(), 2.5)
        except (Exception, asyncio.CancelledError):
            # Do not leave an open transport after a close timeout or cancellation.
            transport = getattr(socket, "transport", None)
            if transport is not None:
                transport.abort()

    async def _collect(self, path, args, headers, secret_values):
        limit = args.get("max_events", 30)
        max_bytes = args.get("max_bytes", 65536)
        events, size, stop = [], 0, "duration"
        socket = None
        redactors = {}
        try:
            async with asyncio.timeout(args.get("duration_seconds", 5)):
                socket = await self._connect(path, headers)
                while len(events) < limit:
                    try:
                        event = self._event_frame(await socket.recv(), secret_values, redactors)
                    except ConnectionClosed:
                        stop = "disconnected"
                        break
                    event_size = len(_json(event).encode("utf-8"))
                    if size + event_size > max_bytes:
                        stop = "max_bytes"
                        break
                    events.append(event)
                    size += event_size
                    if isinstance(event, dict) and event.get("type") == "error":
                        stop = "native_error"
                        break
                else:
                    stop = "max_events"
        except TimeoutError:
            pass
        finally:
            if socket is not None:
                await self._close_socket(socket)
        return {"events": events, "utf8_bytes": size, "socket_accepted": socket is not None,
                "stop_reason": stop, "disconnected": True, "complete": False}

    async def _watch(self, args):
        path = _route(args["feed"], args)
        headers, secret_values = self._snapshot()
        return {"feed": args["feed"], **await self._collect(path, args, headers, secret_values)}

    async def _memory_build(self, args):
        path = "/ws/sessions/{}/memory/build".format(_segment(args["saved_name"]))
        mutation = {"action": "memory_build", "saved_name": args["saved_name"],
                    "request_id": args["request_id"]}
        if args.get("dry_run", True):
            return {"action": "memory_build", "dry_run": True, "accepted": False,
                    "complete": False, "would_start_build": True}
        replay = self._claim(mutation)
        if replay is not None:
            return replay
        result = {"action": "memory_build", "accepted": False, "complete": False,
                  "state": "uncertain", "replayed": False,
                  "native_job_may_outlive_disconnect": True}
        try:
            headers, secret_values = self._snapshot()
            collected = await self._collect(path, args, headers, secret_values)
            result.update(accepted=collected["socket_accepted"],
                          state="accepted" if collected["socket_accepted"] else "uncertain")
            # Do not persist progress/output; the replay is admission metadata only.
            self._finish(mutation, result)
            return {**result, **collected}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            result["error"] = exc.data if isinstance(exc, StreamError) else self._error(exc)
            return self._finish(mutation, result)

    def _db(self):
        # Refuse changed/symlinked locations; never honor a runtime caller DB path.
        if (self.db_path.is_symlink() or self.db_path.parent.is_symlink()
                or self.db_path.resolve().parent != self.config_path.parent):
            raise StreamError("receipts_unavailable", "Private Studio receipts path is unsafe")
        db = sqlite3.connect(self.db_path, timeout=2)
        try:
            db.execute("CREATE TABLE IF NOT EXISTS studio_stream_receipts "
                       "(request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, result TEXT NOT NULL)")
            db.commit()
        except BaseException:
            db.close()
            raise
        return db

    def _replayed_result(self, row, fingerprint):
        if row[0] != fingerprint:
            raise StreamError("request_id_conflict", "request_id already describes a different Studio operation")
        result = json.loads(row[1])
        result["replayed"] = True
        handle = result.get("handle")
        if handle:
            terminal = self._handles.get(handle)
            result["handle_available"] = terminal is not None and terminal.state == "open"
        return result

    def _existing_claim(self, args):
        """Read recovery only, before requiring volatile handles or credentials."""
        if (self.db_path.is_symlink() or self.db_path.parent.is_symlink()
                or self.db_path.resolve().parent != self.config_path.parent):
            raise StreamError("receipts_unavailable", "Private Studio receipts path is unsafe")
        if not self.db_path.is_file():
            return None
        with closing(sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='studio_stream_receipts'").fetchone() is None:
                return None
            key = hashlib.sha256(args["request_id"].encode("utf-8")).hexdigest()
            row = db.execute("SELECT fingerprint,result FROM studio_stream_receipts WHERE request_id=?", (key,)).fetchone()
        return self._replayed_result(row, hashlib.sha256(_json(args).encode("utf-8")).hexdigest()) if row else None

    def _claim(self, args, secret_values=()):
        # Never persist input, output, headers or credential fields. Only a hash
        # of the exact action/identity/data, and a small admission receipt.
        # Headers/cookies are not arguments. Hash exact input, never a redacted
        # version: distinct commands must conflict even when they contain secrets.
        fingerprint = hashlib.sha256(_json(args).encode("utf-8")).hexdigest()
        request_key = hashlib.sha256(args["request_id"].encode("utf-8")).hexdigest()
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT fingerprint,result FROM studio_stream_receipts WHERE request_id=?",
                             (request_key,)).fetchone()
            if row:
                return self._replayed_result(row, fingerprint)
            pending = {"action": args["action"],
                       "accepted": False, "complete": False, "state": "uncertain",
                       "replayed": False}
            db.execute("INSERT INTO studio_stream_receipts VALUES (?,?,?)",
                       (request_key, fingerprint, _json(pending)))
        return None

    def _finish(self, args, result):
        request_key = hashlib.sha256(args["request_id"].encode("utf-8")).hexdigest()
        with closing(self._db()) as db, db:
            db.execute("UPDATE studio_stream_receipts SET result=? WHERE request_id=?",
                       (_json(result), request_key))
        return result

    async def _pump(self, terminal):
        try:
            while terminal.state == "open":
                now = time.monotonic()
                remaining = min(IDLE_SECONDS - (now - terminal.touched),
                                LIFETIME_SECONDS - (now - terminal.created))
                if remaining <= 0:
                    terminal.reason = "expired"
                    break
                try:
                    raw = await asyncio.wait_for(terminal.socket.recv(), remaining)
                except TimeoutError:
                    # A caller may have refreshed touched while recv was waiting.
                    continue
                terminal.enqueue(self._event_frame(raw, terminal.secrets, terminal.redactors))
        except asyncio.CancelledError:
            terminal.reason = terminal.reason or "closed_by_owner"
            raise
        except Exception:
            terminal.reason = "disconnected"
        finally:
            terminal.state = "closed"
            await self._close_socket(terminal.socket)
            terminal.secrets = ()
            terminal.redactors.clear()

    async def _stop(self, terminal, reason="closed_by_owner"):
        terminal.reason = terminal.reason or reason
        terminal.state = "closed"
        if terminal.task is not None:
            terminal.task.cancel()
            await asyncio.gather(terminal.task, return_exceptions=True)
        await self._close_socket(terminal.socket)
        terminal.secrets = ()
        terminal.redactors.clear()

    def _owned(self, handle):
        terminal = self._handles.get(handle)
        if terminal is None:
            raise StreamError("unknown_handle", "Terminal handle is not owned by this process")
        return terminal

    async def _terminal(self, args):
        action = args["action"]
        if action in ("read", "status") and "dry_run" in args:
            raise StreamError("invalid_arguments", "dry_run applies only to terminal mutations")
        requested_dry_run = args.pop("dry_run", True)
        required = {"open": {"session_id", "creature_id", "request_id"},
                    "write": {"handle", "data", "request_id"},
                    "resize": {"handle", "rows", "cols", "request_id"},
                    "read": {"handle"}, "status": {"handle"}, "close": {"handle", "request_id"}}[action]
        allowed = required | {"action"} | ({"max_events", "max_bytes"} if action == "read" else set())
        if not required <= args.keys() or args.keys() - allowed:
            raise StreamError("invalid_arguments", "Fields do not match the selected terminal action")
        if action == "write" and len(args["data"].encode("utf-8")) > INPUT_BYTES:
            raise StreamError("input_too_large", "Terminal input exceeds UTF-8 byte limit")
        path = None
        if action == "open":
            path = "/ws/sessions/{}/creatures/{}/pty".format(
                _segment(args["session_id"]), _segment(args["creature_id"]))
        terminal = self._handles.get(args.get("handle"))
        if action in ("open", "write", "resize", "close"):
            if requested_dry_run:
                if action != "open":
                    self._owned(args["handle"])
                return {"action": action, "dry_run": True, "accepted": False,
                        "complete": False, "would_mutate": True}
            replay = self._claim(args, terminal.secrets if terminal else ())
            if replay is not None:
                return replay
            result = {"action": action, "accepted": False,
                      "complete": False, "state": "uncertain", "replayed": False}
            try:
                if action == "open":
                    if self._opening + sum(t.state == "open" for t in self._handles.values()) >= MAX_HANDLES:
                        raise StreamError("terminal_limit", "Too many owned interactive terminals")
                    # Only closed output may be evicted; active handles never are.
                    while len(self._handles) >= MAX_HANDLES * 4:
                        old = next((k for k, t in self._handles.items() if t.state != "open"), None)
                        if old is None:
                            break
                        del self._handles[old]
                    self._opening += 1
                    try:
                        headers, secret_values = self._snapshot()
                        socket = await self._connect(path, headers)
                    finally:
                        self._opening -= 1
                    if self._closed:
                        await self._close_socket(socket)
                        raise StreamError("streams_closed", "Studio streams owner has shut down")
                    handle = secrets.token_urlsafe(24)
                    terminal = _Terminal(socket, secret_values)
                    self._handles[handle] = terminal
                    terminal.task = asyncio.create_task(self._pump(terminal))
                    result.update(handle=handle, handle_available=True)
                elif action == "close":
                    terminal = self._owned(args["handle"])
                    await self._stop(terminal)
                    result["handle"] = args["handle"]
                else:
                    terminal = self._owned(args["handle"])
                    await self._check_expiry(terminal)
                    if terminal.state != "open":
                        raise StreamError("terminal_closed", "Terminal closed; input is never reconnected or resent")
                    if terminal.sending:
                        raise StreamError("terminal_busy", "A terminal frame is already being sent")
                    terminal.touched = time.monotonic()
                    frame = ({"type": "input", "data": args["data"]} if action == "write" else
                             {"type": "resize", "rows": args["rows"], "cols": args["cols"]})
                    terminal.sending = True
                    try:
                        await asyncio.wait_for(terminal.socket.send(_json(frame)), SEND_SECONDS)
                    except BaseException:
                        await self._stop(terminal, "send_uncertain")
                        raise
                    finally:
                        terminal.sending = False
                    result["handle"] = args["handle"]
                result.update(accepted=True, state="accepted")
            except asyncio.CancelledError:
                raise  # Durable uncertain reservation remains; never replay.
            except Exception as exc:
                result["error"] = exc.data if isinstance(exc, StreamError) else self._error(exc)
            try:
                return self._finish(args, result)
            except BaseException:
                if action == "open" and terminal is not None:
                    await self._stop(terminal, "receipt_uncertain")
                raise
        terminal = self._owned(args["handle"])
        await self._check_expiry(terminal)
        if action == "close":
            await self._stop(terminal)
        else:
            terminal.touched = time.monotonic()
        result = {"handle": args["handle"], "state": terminal.state, "reason": terminal.reason,
                  "complete": False, "buffered_events": len(terminal.events),
                  "buffered_bytes": terminal.bytes, "dropped_events": terminal.dropped}
        if action == "read":
            events, size = [], 0
            while terminal.events and len(events) < args.get("max_events", 30):
                event, event_size = terminal.events[0]
                if size + event_size > args.get("max_bytes", 65536):
                    break
                terminal.events.popleft()
                terminal.bytes -= event_size
                events.append(event)
                size += event_size
            result.update(events=events, utf8_bytes=size, buffered_events=len(terminal.events),
                          buffered_bytes=terminal.bytes)
            if terminal.events and not events:
                result["next_event_bytes"] = terminal.events[0][1]
        return result

    async def _check_expiry(self, terminal):
        now = time.monotonic()
        if terminal.state == "open" and (now - terminal.touched >= IDLE_SECONDS
                                         or now - terminal.created >= LIFETIME_SECONDS):
            await self._stop(terminal, "expired")

    async def aclose(self):
        """Close only sockets owned by this instance, e.g. on MCP shutdown."""
        self._closed = True
        current = asyncio.current_task()
        pending = [task for task in self._calls if task is not current]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        for terminal in list(self._handles.values()):
            await self._stop(terminal)

    async def close(self):
        """Lifespan-compatible alias; idempotent, never touches foreign sockets."""
        await self.aclose()
