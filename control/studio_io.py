"""Owned, bounded unified Studio chat IO (native 2.2.1.dev20261102).

This is not the PTY. Native io.py/input_ops.py/widget_frames.py accept input,
UI replies, pending-input edits/cancels, and widget messages on the unified chat
socket. Input (including slash commands) can wake a creature and native turns
outlive attachment closure. This module never reconnects or replays a send.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import re
import secrets
import time

from jsonschema import Draft202012Validator
from mcp.types import Tool, ToolAnnotations

from studio_streams import (
    StudioStreams, StreamError, _Terminal, _json, _segment, _string, _int,
    REQUEST, INPUT_BYTES, MAX_HANDLES, SEND_SECONDS,
)

TEXT = {"type": "string", "maxLength": INPUT_BYTES}
NATIVE_ID = _string(maxLength=512)
OBJECT = {"type": "object"}
COMMON = {"target": NATIVE_ID}


def _frame(kind, properties, required=()):
    return {"type": "object", "properties": {"type": {"const": kind}, **properties},
            "required": ["type", *required], "additionalProperties": False}


CONTENT = {"oneOf": [TEXT, {"type": "array", "minItems": 1, "maxItems": 64,
    "items": {"type": "object", "required": ["type"],
              "properties": {"type": _string()}, "additionalProperties": True}}]}
FRAME_VARIANTS = [
    _frame("input", {**COMMON, "event_id": NATIVE_ID, "content": CONTENT,
                     "branch_view": OBJECT}, ["event_id", "content"]),
    _frame("ui_reply", {**COMMON, "event_id": NATIVE_ID, "action_id": TEXT,
                        "values": OBJECT, "user": TEXT, "ts": {"type": "number"}}, ["event_id"]),
    _frame("ui_dismiss", {**COMMON, "event_id": NATIVE_ID}, ["event_id"]),
    _frame("input_edit", {**COMMON, "event_id": NATIVE_ID, "content": CONTENT}, ["event_id", "content"]),
    _frame("input_cancel", {**COMMON, "event_id": NATIVE_ID}, ["event_id"]),
    _frame("client_hello", {"renderers": OBJECT}, ["renderers"]),
    _frame("widget_msg", {**COMMON, "event_id": NATIVE_ID, "name": TEXT, "data": OBJECT,
                          "origin": {"enum": ["app", "renderer"]}, "user": TEXT,
                          "ts": {"type": "number"}}, ["event_id", "name"]),
    _frame("widget_state", {**COMMON, "event_id": NATIVE_ID, "state": OBJECT}, ["event_id", "state"]),
    _frame("inline_ui_state", {**COMMON, "ui_turn": {"type": ["string", "integer"]},
                               "ui_branch": {"type": ["string", "integer"]},
                               "block": {"type": ["string", "integer"]}, "state": OBJECT},
           ["ui_turn", "ui_branch", "block", "state"]),
]
OWNER_FRAMES = [
    {"type": "object", "properties": {"op": {"const": "subscribe"},
        "id": _string(maxLength=128), "owner": _string(maxLength=512),
        "session_id": NATIVE_ID, "creature_id": NATIVE_ID},
     "required": ["op", "id", "owner"], "additionalProperties": False},
    {"type": "object", "properties": {"op": {"const": "unsubscribe"}, "id": _string(maxLength=128)},
     "required": ["op", "id"], "additionalProperties": False},
    {"type": "object", "properties": {"op": {"const": "ping"}},
     "required": ["op"], "additionalProperties": False},
]
OWNER_SCHEMA = {"oneOf": OWNER_FRAMES}
FRAME_SCHEMA = {"oneOf": [*FRAME_VARIANTS, *OWNER_FRAMES]}
PROPERTIES = {
    "action": {"enum": ["open", "read", "write", "close", "status"]},
    "session_id": NATIVE_ID, "creature_id": NATIVE_ID,
    "channel": {"enum": ["chat", "extension_owner", "app_update"], "default": "chat"},
    "handle": _string(maxLength=128), "request_id": REQUEST,
    "dry_run": {"type": "boolean", "default": True}, "frame": FRAME_SCHEMA,
    "max_events": _int(1, 100, 30), "max_bytes": _int(1024, 262144, 65536),
}
SCHEMA = {"type": "object", "properties": PROPERTIES, "required": ["action"],
          "additionalProperties": False}
VALIDATOR = Draft202012Validator(SCHEMA)
DESCRIPTION = (
    "Owned bidirectional native Studio socket. channel=chat (default) is not shell/PTY; open requires native session_id, "
    "creature_id,request_id; write requires handle,request_id,frame; close requires handle,request_id; "
    "read/status require handle. All mutations default dry_run=true; false explicitly admits the operation. "
    "write supports input (including native slash commands), ui_reply (ask_text/selection/confirm via "
    "event_id,action_id,values), input_edit/input_cancel, ui_dismiss, and native widget frames. Input may "
    "WAKE a stopped creature; slash commands have native effects. Use IDs/actions from read events, never "
    "invent prompt IDs. request_id is durable and never automatically resends/reopens, even uncertain. "
    "accepted=true is socket/send admission ONLY, not prompt acceptance, persistence, or completion; read "
    "native acknowledgments separately. 16KiB outbound frames, bounded/drop-oldest output, max8 live handles, "
    "120s caller inactivity/900s hard lifetime. close detaches only; native turns can continue. Handles and "
    "output are process-local, never recovered after restart. No caller URLs, redirects, UI navigation or "
    "automatic reconnect. Sensitive content is returned only when requested, with credential redaction. "
    "channel=extension_owner opens the native owner push bus; write admits ONLY subscribe (id,owner plus optional "
    "session_id/creature_id), unsubscribe(id), ping. Native owner_state/auth checks still apply. "
    "channel=app_update open STARTS a native application update, never a passive watch: omit session/creature IDs, "
    "dry-run first, explicitly set false with durable request_id, then read progress. No writes allowed; closing "
    "does not cancel installation, restart-required remains native authority. Never open a second ID to retry."
)


class StudioIO(StudioStreams):
    """Separate ownership domain; reuse transport, privacy, limits and receipts."""
    @property
    def tool_names(self):
        return {"studio_io"}

    def tools(self):
        return [Tool(name="studio_io", description=DESCRIPTION, inputSchema=copy.deepcopy(SCHEMA),
                     annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True,
                                                 idempotentHint=False, openWorldHint=False))]

    @staticmethod
    def _receipt_args(args):
        # The shared helper keys receipts by request_id alone. Prefix the
        # internal ID (not just fingerprint metadata) to isolate the IO domain.
        return {**args, "request_id": "studio_io:" + args["request_id"]}

    def _existing_claim(self, args):
        return super()._existing_claim(self._receipt_args(args))

    def _claim(self, args, secret_values=()):
        return super()._claim(self._receipt_args(args), secret_values)

    def _finish(self, args, result):
        return super()._finish(self._receipt_args(args), result)

    @staticmethod
    def _allowed_io_route(path):
        return path in {"/ws/extensions/owner", "/ws/app/update"} or re.fullmatch(
            r"/ws/sessions/[^/]+/creatures/[^/]+/chat", path) is not None

    def _connect(self, path, headers):
        if not isinstance(path, str) or not self._allowed_io_route(path):
            raise StreamError("invalid_route", "Only explicitly supported native Studio IO routes are allowed")
        return super()._connect(path, headers)

    def _owned(self, handle):
        owned = self._handles.get(handle)
        if owned is None:
            raise StreamError("unknown_handle", "Chat handle is not owned by this process")
        return owned

    async def call(self, name, arguments):
        task = asyncio.current_task()
        self._calls.add(task)
        try:
            if self._closed:
                raise StreamError("io_closed", "Studio chat owner has shut down")
            if name != "studio_io":
                raise StreamError("unknown_tool", "Unknown Studio chat IO tool")
            # Reject oversized frames before recursively traversing JSON schema.
            raw = _json(arguments).encode("utf-8")
            if len(raw) > INPUT_BYTES + 4096:
                raise StreamError("input_too_large", "Studio chat arguments exceed UTF-8 byte bound")
            if not VALIDATOR.is_valid(arguments):
                raise StreamError("invalid_arguments", "Invalid native Studio chat arguments/frame")
            args = copy.deepcopy(arguments)
            self._validate_action(args)
            data = await self._io(args)
            if "request_id" in args:
                data["request_id_sha256"] = hashlib.sha256(args["request_id"].encode("utf-8")).hexdigest()
            return self._result(data, "error" in data)
        except StreamError as exc:
            return self._result({"error": exc.data}, True)
        except asyncio.CancelledError:
            raise
        except (ValueError, TypeError, UnicodeError, RecursionError):
            return self._result({"error": {"code": "invalid_arguments",
                                           "message": "Chat arguments must be bounded UTF-8 JSON"}}, True)
        except Exception as exc:
            return self._result({"error": self._error(exc)}, True)
        finally:
            self._calls.discard(task)

    @staticmethod
    def _validate_action(args):
        action = args["action"]
        channel = args.get("channel", "chat")
        required = {"open": ({"session_id", "creature_id", "request_id"} if channel == "chat" else {"request_id"}),
                    "write": {"handle", "request_id", "frame"},
                    "close": {"handle", "request_id"}, "read": {"handle"}, "status": {"handle"}}[action]
        optional = ({"max_events", "max_bytes"} if action == "read" else
                    {"dry_run", "channel"} if action == "open" else
                    {"dry_run"} if action in ("write", "close") else set())
        if not required <= args.keys() or args.keys() - (required | optional | {"action"}):
            raise StreamError("invalid_arguments", "Fields do not match selected Studio IO action/channel")
        if action == "open" and channel == "chat":
            _segment(args["session_id"])
            _segment(args["creature_id"])
        if action == "write" and len(_json(args["frame"]).encode("utf-8")) > INPUT_BYTES:
            raise StreamError("input_too_large", "Native IO frame exceeds 16KiB UTF-8 limit")
        if action == "write" and args["frame"].get("type") in ("input", "input_edit"):
            if not args["frame"]["content"]:
                raise StreamError("invalid_arguments", "Native input content must not be empty")

    async def _io(self, args):
        action = args["action"]
        if action in ("read", "status"):
            # Identical drain/expiry semantics; _owned is overridden above.
            return await self._terminal(args)
        identity = {k: v for k, v in args.items() if k != "dry_run"}
        identity["tool"] = "studio_io"
        if not args.get("dry_run", True):
            # Recovery is read-only and precedes volatile-handle/frame checks.
            # New writes still require their owned channel before reservation.
            replay = self._existing_claim(identity)
            if replay is not None:
                return replay
        if action == "write":
            owned = self._owned(args["handle"])
            channel = getattr(owned, "io_channel", "chat")
            schema = OWNER_SCHEMA if channel == "extension_owner" else {"oneOf": FRAME_VARIANTS}
            if channel == "app_update" or not Draft202012Validator(schema).is_valid(args["frame"]):
                raise StreamError("invalid_arguments", "Frame is not allowed on this owned native channel")
        if args.get("dry_run", True):
            if action != "open":
                self._owned(args["handle"])
            channel = args.get("channel", "chat") if action == "open" else getattr(self._owned(args["handle"]), "io_channel", "chat")
            return {"action": action, "channel": channel, "dry_run": True, "accepted": False, "complete": False,
                    "would_mutate": True, "would_start_update": action == "open" and channel == "app_update",
                    "native_turns_may_outlive_disconnect": True}
        replay = self._claim(identity)
        if replay is not None:
            return replay
        result = {"action": action, "state": "uncertain", "accepted": False, "complete": False,
                  "replayed": False, "native_turns_may_outlive_disconnect": True}
        owned = None
        try:
            if action == "open":
                if self._opening + sum(t.state == "open" for t in self._handles.values()) >= MAX_HANDLES:
                    raise StreamError("io_limit", "Too many owned Studio chat attachments")
                while len(self._handles) >= MAX_HANDLES * 4:
                    old = next((k for k, t in self._handles.items() if t.state != "open"), None)
                    if old is None:
                        break
                    del self._handles[old]
                self._opening += 1
                try:
                    headers, secret_values = self._snapshot()
                    channel = args.get("channel", "chat")
                    path = ("/ws/sessions/{}/creatures/{}/chat".format(
                        _segment(args["session_id"]), _segment(args["creature_id"])) if channel == "chat"
                        else {"extension_owner": "/ws/extensions/owner", "app_update": "/ws/app/update"}[channel])
                    socket = await self._connect(path, headers)
                finally:
                    self._opening -= 1
                if self._closed:
                    await self._close_socket(socket)
                    raise StreamError("io_closed", "Studio chat owner has shut down")
                handle = secrets.token_urlsafe(24)
                owned = _Terminal(socket, secret_values)
                owned.io_channel = channel
                self._handles[handle] = owned
                owned.task = asyncio.create_task(self._pump(owned))
                result.update(handle=handle, handle_available=True, channel=channel)
                if channel == "app_update":
                    result.update(would_start_update=True, native_update_may_outlive_disconnect=True)
            else:
                owned = self._owned(args["handle"])
                result["handle"] = args["handle"]
                if action == "close":
                    await self._stop(owned)
                else:
                    await self._check_expiry(owned)
                    if owned.state != "open":
                        raise StreamError("io_disconnected", "Chat attachment closed; frames are never reconnected or resent")
                    if owned.sending:
                        raise StreamError("io_busy", "A native chat frame is already being sent")
                    owned.touched = time.monotonic()
                    owned.sending = True
                    try:
                        await asyncio.wait_for(owned.socket.send(_json(args["frame"])), SEND_SECONDS)
                    except BaseException:
                        await self._stop(owned, "send_uncertain")
                        raise
                    finally:
                        owned.sending = False
            result.update(accepted=True, state="accepted")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            result["error"] = exc.data if isinstance(exc, StreamError) else self._error(exc)
        try:
            return self._finish(identity, result)
        except BaseException:
            if action == "open" and owned is not None:
                await self._stop(owned, "receipt_uncertain")
            raise
