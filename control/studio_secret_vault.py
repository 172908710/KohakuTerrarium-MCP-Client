"""Private, tool-independent Studio secret storage.

Only opaque references and metadata may cross a tool/history boundary. ``get``
returns plaintext solely for an in-process HTTP request builder. Importing this
module or constructing a vault performs no I/O. There is deliberately no
plaintext, environment-variable, or non-Windows encryption fallback.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import wraps
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import tempfile
import threading
import time

from kt_mcp_client.config import _dpapi_protect, _dpapi_unprotect

AUDIENCE = "http://127.0.0.1:8001"
PURPOSE = "studio-secret-vault"
PROTECTION = "WindowsCurrentUserDPAPI"
MAX_SECRET_BYTES = 65536
MAX_PAYLOAD_BYTES = 4 * 1024 * 1024
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_ENTRIES = 1024
LOCK_TIMEOUT = 5.0
_REF = re.compile(r"[A-Za-z0-9_-]{1,96}\Z", re.ASCII)
_STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z\Z", re.ASCII)
_ERROR = "Studio secret vault operation refused or unavailable."
_IMPORT_SUFFIXES = {".txt", ".key", ".token", ".secret", ".pem", ".credential"}
_IMPORT_FORBIDDEN_PARTS = {
    "program files", "program files (x86)", "windows", ".ssh", ".aws",
    ".azure", ".kube", ".config", ".git", ".gnupg", ".docker",
    "control", "runtime", "site-packages", "node_modules", "__pycache__",
}


def _safe(method):
    @wraps(method)
    def invoke(*args, **kwargs):
        try:
            return method(*args, **kwargs)
        except Exception:
            # OS/JSON/DPAPI exceptions can contain paths or entire input values.
            raise ValueError(_ERROR) from None
    return invoke


def _windows_available():
    return sys.platform == "win32"


def _ref(value):
    if not isinstance(value, str) or not _REF.fullmatch(value):
        raise ValueError
    return value


def _label(value):
    if (not isinstance(value, str) or len(value) > 128
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError
    value.encode("utf-8")
    return value


def _secret(value):
    if (not isinstance(value, str) or not value
            or len(value.encode("utf-8")) > MAX_SECRET_BYTES):
        raise ValueError
    return value


def _absolute(path):
    path = Path(path)
    if ".." in path.parts:
        raise ValueError
    path = Path(os.path.abspath(path))
    # Reject Windows alternate data streams and device/UNC paths. No expanduser
    # or environment expansion: callers must explicitly select a local file.
    if str(path).startswith(("\\\\", "//")):
        raise ValueError
    if any(":" in part for part in path.parts[1:]):
        raise ValueError
    return path


def _check_path(path):
    """Reject links, junctions and all other Windows reparse points in ancestry."""
    for item in reversed((path, *path.parents)):
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise ValueError
        if item != path and not stat.S_ISDIR(info.st_mode):
            raise ValueError


def _regular(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & 0x400):
        raise ValueError


@contextmanager
def _pinned_directory(path):
    """On Windows deny rename/delete of every ancestor while using paths.

    OPEN_REPARSE_POINT inspects junctions rather than following them. Handles
    live only for the operation, and deliberately omit FILE_SHARE_DELETE.
    """
    if os.name != "nt":  # Portable synthetic-DPAPI tests only.
        _check_path(path)
        yield
        return
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                       wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    get_info = kernel.GetFileInformationByHandleEx
    get_info.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    get_info.restype = wintypes.BOOL
    class AttributeTag(ctypes.Structure):
        _fields_ = [("attributes", wintypes.DWORD), ("tag", wintypes.DWORD)]
    handles = []
    try:
        for item in reversed((path, *path.parents)):
            handle = create(str(item), 0x80, 0x1 | 0x2, None, 3,
                            0x02000000 | 0x00200000, None)
            if handle == wintypes.HANDLE(-1).value:
                raise ValueError
            handles.append(handle)
            info = AttributeTag()
            if (not get_info(handle, 9, ctypes.byref(info), ctypes.sizeof(info))
                    or info.attributes & 0x400 or not info.attributes & 0x10):
                raise ValueError
        _check_path(path)
        yield
    finally:
        for handle in reversed(handles):
            close(handle)


@contextmanager
def _open_file(path, flags, mode=0o600):
    _check_path(path)
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0), mode)
    try:
        info = os.fstat(fd)
        _regular(info)
        _check_path(path)
        if not os.path.samestat(info, path.lstat()):
            raise ValueError
        yield fd
    finally:
        os.close(fd)


def _read_file(path, maximum):
    with _pinned_directory(path.parent), _open_file(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)) as fd:
        if os.fstat(fd).st_size > maximum:
            raise ValueError
        chunks, size = [], 0
        while size <= maximum:
            block = os.read(fd, min(65536, maximum + 1 - size))
            if not block:
                break
            chunks.append(block)
            size += len(block)
        if size > maximum:
            raise ValueError
        return b"".join(chunks)


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _decode(raw):
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs)


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _header(value, keys):
    if (not isinstance(value, dict) or set(value) != set(keys)
            or type(value["version"]) is not int or value["version"] != 1
            or value["audience"] != AUDIENCE or value["purpose"] != PURPOSE):
        raise ValueError


class StudioSecretVault:
    """DPAPI CurrentUser vault at ``config_path.parent/studio-secrets.json``.

    ``config_path`` must name the private ``data/control/control.json`` (the
    data directory itself may have any name). Config contents never redirect
    storage. Existing parent directories are trusted only after link checks.
    Separate instances/processes serialize read-modify-write using a bounded
    sidecar lock; the sidecar intentionally remains in place after unlocking.
    """

    @_safe
    def __init__(self, config_path):
        self.config_path = _absolute(config_path)
        if self.config_path.name != "control.json" or self.config_path.parent.name != "control":
            raise ValueError
        self.path = self.config_path.parent / "studio-secrets.json"
        self._lock_path = self.path.with_suffix(".json.lock")
        self._thread_lock = threading.RLock()

    @contextmanager
    def _locked(self):
        if not _windows_available():
            raise ValueError
        if not self._thread_lock.acquire(timeout=LOCK_TIMEOUT):
            raise ValueError
        try:
            _check_path(self.config_path)
            _check_path(self.path)
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            _check_path(self.path)
            with _pinned_directory(self.path.parent), _open_file(self._lock_path, os.O_RDWR | os.O_CREAT) as fd:
                # msvcrt locks a byte range, including beyond EOF. Initializing
                # a byte is unnecessary and could race with another writer.
                if os.name == "nt":
                    import msvcrt
                    def lock():
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    def unlock():
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:  # Test portability only; encryption is still gated above.
                    import fcntl
                    def lock():
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    def unlock():
                        fcntl.flock(fd, fcntl.LOCK_UN)
                deadline = time.monotonic() + LOCK_TIMEOUT
                while True:
                    try:
                        lock()
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise ValueError from None
                        time.sleep(0.01)
                try:
                    _check_path(self.path)
                    yield
                finally:
                    unlock()
        finally:
            self._thread_lock.release()

    def _load(self):
        try:
            raw = _read_file(self.path, MAX_FILE_BYTES)
        except FileNotFoundError:
            return {}
        envelope = _decode(raw)
        _header(envelope, {"version", "audience", "purpose", "protection", "protected"})
        if (envelope["protection"] != PROTECTION
                or not isinstance(envelope["protected"], str)
                or not envelope["protected"].startswith("dpapi:")):
            raise ValueError
        ciphertext = base64.b64decode(envelope["protected"][6:], validate=True)
        if not ciphertext:
            raise ValueError
        plaintext = _dpapi_unprotect(ciphertext)
        if not isinstance(plaintext, bytes) or len(plaintext) > MAX_PAYLOAD_BYTES:
            raise ValueError
        payload = _decode(plaintext)
        _header(payload, {"version", "audience", "purpose", "entries"})
        entries = payload["entries"]
        if not isinstance(entries, dict) or len(entries) > MAX_ENTRIES:
            raise ValueError
        for ref, item in entries.items():
            _ref(ref)
            if not isinstance(item, dict) or set(item) != {"value", "label", "created_at", "updated_at"}:
                raise ValueError
            _secret(item["value"])
            _label(item["label"])
            for key in ("created_at", "updated_at"):
                stamp = item[key]
                if not isinstance(stamp, str) or not _STAMP.fullmatch(stamp):
                    raise ValueError
                datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S.%fZ")
        return entries

    def _save(self, entries):
        payload = _encode({"version": 1, "audience": AUDIENCE, "purpose": PURPOSE, "entries": entries})
        if len(entries) > MAX_ENTRIES or len(payload) > MAX_PAYLOAD_BYTES:
            raise ValueError
        ciphertext = _dpapi_protect(payload)
        if not isinstance(ciphertext, bytes) or not ciphertext or ciphertext == payload:
            raise ValueError
        envelope = _encode({"version": 1, "audience": AUDIENCE, "purpose": PURPOSE,
                            "protection": PROTECTION,
                            "protected": "dpapi:" + base64.b64encode(ciphertext).decode("ascii")})
        if len(envelope) > MAX_FILE_BYTES:
            raise ValueError
        # Never create a temporary file until encryption has succeeded.
        _check_path(self.path)
        fd, temporary = tempfile.mkstemp(prefix=".studio-secrets-", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                temporary_info = os.fstat(handle.fileno())
                handle.write(envelope)
                handle.flush()
                os.fsync(handle.fileno())
            _check_path(self.path)
            _check_path(Path(temporary))
            _regular(Path(temporary).lstat())
            if not os.path.samestat(temporary_info, Path(temporary).lstat()):
                raise ValueError
            if self.path.exists():
                _regular(self.path.lstat())
            os.replace(temporary, self.path)
            if os.name != "nt":
                directory = os.open(self.path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            try:
                Path(temporary).unlink()
            except FileNotFoundError:
                pass

    @_safe
    def put(self, value: str, label: str = "") -> str:
        """Store privately; return an opaque reference (reuse identical values)."""
        _secret(value)
        _label(label)
        if value in label:
            raise ValueError
        with self._locked():
            entries = self._load()
            # Repeated configuration reads must not create duplicate records.
            # Keep the original caller label/timestamps for an existing secret.
            for existing_ref, item in entries.items():
                if secrets.compare_digest(item["value"].encode("utf-8"), value.encode("utf-8")):
                    return existing_ref
            ref = secrets.token_urlsafe(24)
            while ref in entries:
                ref = secrets.token_urlsafe(24)
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            entries[ref] = {"value": value, "label": label, "created_at": stamp, "updated_at": stamp}
            self._save(entries)
            return ref

    @_safe
    def get(self, ref: str) -> str:
        """PRIVATE plaintext accessor. Never expose this method as an MCP tool."""
        _ref(ref)
        with self._locked():
            return self._load()[ref]["value"]

    @_safe
    def list_metadata(self) -> list[dict]:
        """Return references, caller labels and timestamps, never secret values."""
        with self._locked():
            entries = self._load()
            values = tuple(item["value"] for item in entries.values())
            return [{"ref": ref, "label": self._scrub(item["label"], values),
                     "created_at": item["created_at"], "updated_at": item["updated_at"]}
                    for ref, item in sorted(entries.items())]

    @_safe
    def delete(self, ref: str) -> bool:
        """Delete exactly one reference; missing references return False."""
        _ref(ref)
        with self._locked():
            entries = self._load()
            if ref not in entries:
                return False
            del entries[ref]
            self._save(entries)
            return True

    @_safe
    def import_file(self, path, label: str = "") -> str:
        """Import an explicitly selected UTF-8 user file, at most 64 KiB.

        No environment expansion, process inspection, auth/config/receipt reads,
        or executable/program-file imports. Only explicit .txt/.key/.token/
        .secret/.pem/.credential user files; only trailing CR/LF is removed.
        """
        if not _windows_available():
            raise ValueError
        _label(label)
        path = _absolute(path)
        _check_path(path)
        if path == self.config_path.parent or self.config_path.parent in path.parents:
            raise ValueError
        name = path.name.casefold()
        if (path.suffix.casefold() not in _IMPORT_SUFFIXES or name.startswith(".env")
                or any(word in name for word in ("studio-auth", "control.json", "receipt", "profile.json"))
                or any(part.casefold() in _IMPORT_FORBIDDEN_PARTS for part in path.parts)):
            raise ValueError
        value = _read_file(path, MAX_SECRET_BYTES).decode("utf-8").rstrip("\r\n")
        return self.put(value, label)

    @staticmethod
    def _scrub(value, sensitive):
        if isinstance(value, str):
            # Longest first prevents a short secret obscuring a longer match.
            for secret in sorted(set(sensitive), key=len, reverse=True):
                value = value.replace(secret, "[redacted]")
            return value
        if isinstance(value, dict):
            return {StudioSecretVault._scrub(k, sensitive): StudioSecretVault._scrub(v, sensitive)
                    for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [StudioSecretVault._scrub(item, sensitive) for item in value]
        if value is None or type(value) in (bool, int, float):
            return value
        raise ValueError

    @_safe
    def contains_secret_bytes(self, data, sensitive_values=()) -> bool:
        """PRIVATE pre-inline screening, returning only a boolean.

        Inspect raw binary for known local and per-call credentials in UTF-8,
        UTF-16 LE/BE and Latin-1. Decoding arbitrary bytes once as Latin-1 loses
        the identity of non-ASCII UTF-8 credentials. Never export vault values
        to an adapter, MCP result or journal to perform this check.
        """
        if not isinstance(data, (bytes, bytearray)) or len(data) > 4 * 1024 * 1024:
            raise ValueError
        if (not isinstance(sensitive_values, (tuple, list))
                or any(not isinstance(item, str) for item in sensitive_values)):
            raise ValueError
        with self._locked():
            sensitive = tuple(item["value"] for item in self._load().values())
            sensitive += tuple(item for item in sensitive_values if item)
            for secret in set(sensitive):
                for encoding in ("utf-8", "utf-16-le", "utf-16-be", "latin-1"):
                    try:
                        encoded = secret.encode(encoding)
                    except UnicodeEncodeError:
                        continue
                    if encoded and encoded in data:
                        return True
            return False

    @_safe
    def protect_response(self, value, sensitive_values=()):
        """Copy a JSON-shaped response, scrubbing saved and call-local secrets.

        Call this BEFORE persistence, errors, history, or MCP serialization.
        Generated credentials should first be removed/stored by the API adapter;
        this method is a defense against echoes, not credential-field discovery.
        """
        if not isinstance(sensitive_values, (list, tuple)):
            raise ValueError
        if any(not isinstance(item, str) for item in sensitive_values):
            raise ValueError
        with self._locked():
            sensitive = tuple(item["value"] for item in self._load().values())
            sensitive += tuple(item for item in sensitive_values if item)
            return self._scrub(value, sensitive)
