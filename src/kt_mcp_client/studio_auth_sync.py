"""Silent, GUI-owned Studio connection management; no extra authorization UI."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import queue
import tempfile
import threading
import time

from .config import canonicalize_config_dir
from .studio_auth import (AUTH_FILENAME, StudioAuthError, StudioAuthorizationRequired,
                          clear_credentials, load_credentials, probe_credentials, save_credentials)

CONSENT_FILENAME = "studio-auto-auth.json"
CONSENT = {"version": 1, "enabled": True, "scope": "studio-webview-localhost-kt_launch-only"}


def _consent_path(config_root: Path) -> Path:
    root = canonicalize_config_dir(config_root)
    folder = root / "control"
    path = folder / CONSENT_FILENAME
    if folder.is_symlink() or folder.is_junction() or path.is_symlink() or path.is_junction():
        raise StudioAuthError("Studio 自动授权设置位置不安全。")
    return path


def consent_enabled(config_root: Path) -> bool:
    try:
        path = _consent_path(config_root)
        if not path.exists():
            return True  # Studio connects automatically; explicit opt-out wins.
        with path.open("rb") as handle:
            data = handle.read(4097)
        if len(data) > 4096:
            return False
        result = json.loads(data)
        return (isinstance(result, dict) and result == CONSENT
                and type(result.get("version")) is int and result.get("enabled") is True)
    except (ValueError, OSError):
        return False


def write_consent(config_root: Path, enabled: bool) -> None:
    path = _consent_path(config_root)
    envelope = {**CONSENT, "enabled": bool(enabled)}
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".studio-auto-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(envelope, handle)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


async def _refresh(config_root: Path, cancel: threading.Event):
    if cancel.is_set() or not consent_enabled(config_root):
        return None
    try:
        credentials = load_credentials(config_root / "control" / AUTH_FILENAME)
    except StudioAuthError:
        # Repairing an unreadable client cache is allowed, but discovery still
        # requires a live authentication rejection; failures never relax gates.
        from .studio_auth import StudioCredentials
        credentials = StudioCredentials()
    if cancel.is_set() or not consent_enabled(config_root):
        return None
    try:
        await probe_credentials(credentials)
    except StudioAuthorizationRequired:
        if cancel.is_set() or not consent_enabled(config_root):
            return None
        # Read the existing Studio login via official WebView2 only after an
        # auth-specific rejection. Network/format failures never trigger it.
        from .studio_auto_auth import discover_verified_credentials
        return await discover_verified_credentials(consented=True, cancel=cancel, existing=credentials)
    return None


class StudioAutoAuthManager:
    """All commits occur on Tk's thread, after generation and consent checks."""

    def __init__(self, owner, config_root: Path):
        self.owner = owner
        self.config_root = Path(config_root)
        self.path = self.config_root / "control" / AUTH_FILENAME
        self.status = "Studio 自动连接就绪"
        self._generation = 0
        self._worker = None
        self._cancel = threading.Event()
        self._queue = queue.SimpleQueue()
        self._after = None
        self._next_check = 0.0
        self._closed = False

    @property
    def enabled(self):
        return not self._closed and consent_enabled(self.config_root)

    def start(self):
        if self._after is None and not self._closed and self.enabled:
            # Only the normal Tk event loop starts background read-only work.
            self._after = self.owner.root.after(100, self._tick)

    def _notify(self):
        dialog = getattr(self.owner, "_studio_auth_dialog", None)
        if dialog is not None and not dialog.closed:
            dialog.status_var.set(self.status)

    def enable(self):
        if self._closed or self.owner._closing:
            return
        write_consent(self.config_root, True)
        self._generation += 1
        self._cancel.set()
        self._next_check = 0.0
        self.status = "已允许仅 Studio 登录态同步，正在检测…"
        self._notify()
        self.start()

    def disable(self):
        # Invalidate work BEFORE I/O; a failed opt-out write is reported and
        # never followed by pretending credentials have been forgotten.
        self._generation += 1
        self._cancel.set()
        self._next_check = float("inf")
        write_consent(self.config_root, False)
        self.status = "Studio 自动授权已关闭"
        self._notify()

    def forget(self):
        self.disable()
        clear_credentials(self.path)

    def pause_pending(self):
        """Manual save owns the next commit; discard any earlier auto result."""
        self._generation += 1
        self._cancel.set()
        self._next_check = time.monotonic() + 30

    def _tick(self):
        self._after = None
        if self._closed or self.owner._closing:
            return
        while True:
            try:
                generation, credentials, error = self._queue.get_nowait()
            except queue.Empty:
                break
            if generation != self._generation or not self.enabled:
                continue
            if error:
                self.status = error
            elif credentials is None:
                self.status = "Studio 已连接；自动授权已开启"
            else:
                try:
                    save_credentials(self.path, credentials)
                except (OSError, StudioAuthError):
                    self.status = "Studio 授权检测通过，但加密保存失败。"
                else:
                    self.status = "Studio 自动授权成功；下次会话/目标工具调用生效。"
            self._notify()
        running = self._worker is not None and self._worker.is_alive()
        if not running and self.enabled and time.monotonic() >= self._next_check:
            self._cancel = threading.Event()
            cancel, generation = self._cancel, self._generation
            self._next_check = time.monotonic() + 30
            def worker():
                try:
                    result = asyncio.run(_refresh(self.config_root, cancel))
                except StudioAuthError as exc:
                    self._queue.put((generation, None, str(exc)))
                except Exception:
                    self._queue.put((generation, None, "Studio 自动授权暂不可用；未改动已有授权或 Studio 配置。"))
                else:
                    self._queue.put((generation, result, None))
            self._worker = threading.Thread(target=worker, name="kt-studio-auto-auth", daemon=True)
            self._worker.start()
        if self.enabled or running:
            self._after = self.owner.root.after(250, self._tick)

    def suspend(self):
        """Cancel pending work but keep the persisted opt-in for recovery."""
        self._generation += 1
        self._cancel.set()
        if self._after is not None:
            self.owner.root.after_cancel(self._after)
            self._after = None

    def resume(self):
        if not self._closed:
            self._next_check = 0.0
            self.start()

    def close(self):
        self._closed = True
        self._generation += 1
        self._cancel.set()
        if self._after is not None:
            self.owner.root.after_cancel(self._after)
            self._after = None
