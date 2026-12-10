"""Silent Studio-only handoff using Windows' official WebView2 CookieManager.

No cookie databases, encryption keys, process memory or native launch tokens are
read. Only an already-running, same-user Studio's exact WebView session/profile
is eligible; the helper never navigates or shows a window. The owner requested
automatic Studio connection as part of using this local MCP client.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import subprocess
import threading
import time

import psutil

from .studio_auth import StudioAuthError, StudioCredentials, probe_credentials

HELPER_DIRECTORY = "studio-webview"
HELPER_FILENAME = "StudioWebViewAuth.exe"


def _check_permission(consented: bool, cancel: threading.Event) -> None:
    if consented is not True:
        raise StudioAuthError("Studio 自动连接未启用。")
    if cancel.is_set():
        raise StudioAuthError("Studio 自动连接已取消。")


def _helper_path() -> Path:
    directory = Path(__file__).resolve().parents[2] / "tools" / HELPER_DIRECTORY
    helper = directory / HELPER_FILENAME
    if directory.is_symlink() or directory.is_junction() or not helper.is_file() or helper.is_symlink():
        raise StudioAuthError("Studio 自动连接组件缺失；请更新客户端，无需复制 Cookie。")
    return helper


def _studio_browser() -> tuple[int, str]:
    """Inspect process identity/options, NEVER environment/URLs/launch secrets."""
    if os.name != "nt" or not os.environ.get("LOCALAPPDATA"):
        raise StudioAuthError("Studio 自动连接仅支持当前 Windows 用户。")
    app = Path(os.environ["LOCALAPPDATA"]) / "com.kohaku.terrarium"
    profile = app / "EBWebView"
    for path in (app, profile, profile / "Default"):
        if not path.is_dir() or path.is_symlink() or path.is_junction():
            raise StudioAuthError("尚未找到当前用户的 Studio 桌面登录态；请先打开 Studio。")
    current_user = psutil.Process().username()
    matches = []
    for process in psutil.process_iter(["pid", "name", "exe", "username"]):
        try:
            if (process.info.get("name") or "").casefold() != "kohakuterrarium.exe":
                continue
            if (process.info.get("username") or "").casefold() != current_user.casefold():
                continue
            executable = Path(process.info.get("exe") or "")
            if executable.name.casefold() != "kohakuterrarium.exe":
                continue
            for browser in process.children():
                if browser.name().casefold() != "msedgewebview2.exe":
                    continue
                arguments = browser.cmdline()
                # Only these non-secret options are inspected. Never log a
                # command line or use arbitrary browser flags from a process.
                binding = [a.partition("=")[2] for a in arguments if a.startswith("--user-data-dir=")]
                if len(binding) != 1 or Path(binding[0]).resolve() != profile.resolve():
                    continue
                if any(a.startswith("--type=") for a in arguments):
                    continue
                languages = [a.partition("=")[2] for a in arguments if a.startswith("--lang=")]
                language = languages[0] if len(languages) == 1 else ""
                if not language or len(language) > 35 or not all(c.isascii() and (c.isalnum() or c == "-") for c in language):
                    continue
                matches.append((browser.pid, language))
        except (psutil.Error, OSError, ValueError):
            continue
    if len(matches) != 1:
        raise StudioAuthError("未找到唯一的当前用户 Studio 桌面进程；请先打开 Studio，客户端会自动重试。")
    return matches[0]


def discover_credentials(*, consented: bool, cancel: threading.Event) -> StudioCredentials:
    """Privately capture just Studio's kt_launch; never expose child output."""
    _check_permission(consented, cancel)
    helper = _helper_path()
    browser_pid, language = _studio_browser()
    _check_permission(consented, cancel)
    # Prevent WebView debugging/profile overrides from redirecting the helper
    # to another browser or exposing authenticated views. Do not change parent
    # environment, registry policy or Studio's existing environment.
    environment = {name: value for name, value in os.environ.items()
                   if not name.upper().startswith("WEBVIEW2_")}
    try:
        with subprocess.Popen([str(helper), str(browser_pid), language], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=helper.parent,
                              env=environment, creationflags=subprocess.CREATE_NO_WINDOW) as child:
            try:
                # Polling the OWNED helper permits cancellation and a hard parent
                # deadline even if the helper's COM STA blocks.
                deadline = time.monotonic() + 15
                while True:
                    if cancel.is_set() or time.monotonic() >= deadline:
                        child.kill()
                        child.communicate()
                        raise StudioAuthError("Studio 自动连接暂未完成；将后台重试，无需填写授权表单。")
                    try:
                        output, _ = child.communicate(timeout=0.1)
                        break
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=2)
            if child.returncode != 0 or not 16 <= len(output) <= 512:
                raise StudioAuthError("暂未取得当前 Studio 登录态；客户端会自动重试，无需复制 Cookie。")
        _check_permission(consented, cancel)
        return StudioCredentials(launch_cookie=output.decode("ascii"))
    except StudioAuthError:
        raise
    except Exception:
        raise StudioAuthError("Studio 自动连接暂不可用；未更改 Studio 鉴权或已有授权。") from None


async def discover_verified_credentials(*, consented: bool, cancel: threading.Event,
                                        existing: StudioCredentials | None = None) -> StudioCredentials:
    result = await asyncio.to_thread(discover_credentials, consented=consented, cancel=cancel)
    if existing is not None:
        result = StudioCredentials(result.launch_cookie, existing.session_cookie, existing.bearer_token)
    _check_permission(consented, cancel)
    await probe_credentials(result)
    _check_permission(consented, cancel)
    return result
