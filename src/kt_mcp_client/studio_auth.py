"""Per-user credentials for the existing localhost Studio, protected by DPAPI.

The storage layer never discovers credentials; the silent Studio-only handoff
uses official WebView2 APIs in studio_auto_auth (no browser DB decryption).
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import urlsplit

import httpx

from .config import canonicalize_config_dir, _dpapi_protect, _dpapi_unprotect

API_BASE = "http://127.0.0.1:8001"
AUTH_FILENAME = "studio-auth.json"
MAX_AUTH_BYTES = 16384
_COOKIE_VALUE = re.compile(r"[A-Za-z0-9._~-]{16,512}\Z", re.ASCII)
_BEARER_VALUE = re.compile(r"[A-Za-z0-9._~+/=-]{16,2048}\Z", re.ASCII)


class StudioAuthError(ValueError):
    """A sanitized local authorization error; never includes supplied values."""


class StudioAuthorizationRequired(StudioAuthError):
    """Only a native 401/403 permits opt-in automatic credential refresh."""


@dataclass(frozen=True)
class StudioCredentials:
    launch_cookie: str = field(default="", repr=False)
    session_cookie: str = field(default="", repr=False)
    bearer_token: str = field(default="", repr=False)

    def __post_init__(self):
        for value in (self.launch_cookie, self.session_cookie):
            if not isinstance(value, str) or (value and not _COOKIE_VALUE.fullmatch(value)):
                raise StudioAuthError("Studio Cookie 格式无效；只接受本机 kt_launch 和 kt_session 的值。")
        if (not isinstance(self.bearer_token, str)
                or (self.bearer_token and not _BEARER_VALUE.fullmatch(self.bearer_token))):
            raise StudioAuthError("Studio API token 格式无效。")

    def headers(self) -> dict[str, str]:
        cookies = []
        if self.launch_cookie:
            cookies.append("kt_launch=" + self.launch_cookie)
        if self.session_cookie:
            cookies.append("kt_session=" + self.session_cookie)
        headers = {"Cookie": "; ".join(cookies)} if cookies else {}
        if self.bearer_token:
            headers["Authorization"] = "Bearer " + self.bearer_token
        return headers


def parse_credentials(cookie: str, bearer: str = "") -> StudioCredentials:
    """Accept an explicitly pasted raw launch cookie or allowlisted Cookie line."""
    if not isinstance(cookie, str) or not isinstance(bearer, str):
        raise StudioAuthError("请在本机输入 Studio 授权。")
    # Check BEFORE strip: whitespace must not conceal header injection.
    if any(ord(c) < 32 or ord(c) == 127 for c in cookie + bearer):
        raise StudioAuthError("Studio 授权不能包含换行或控制字符。")
    text = cookie.strip()
    if text.lower().startswith("cookie:"):
        text = text[7:].strip()
    values = {}
    if text:
        if "=" not in text and ";" not in text:
            values["kt_launch"] = text
        else:
            for pair in text.split(";"):
                name, sep, value = pair.strip().partition("=")
                if not sep or name not in {"kt_launch", "kt_session"} or name in values:
                    raise StudioAuthError("只接受 kt_launch/kt_session；请勿粘贴其他 Cookie 或请求头。")
                values[name] = value
                if not value:
                    raise StudioAuthError("Studio Cookie 值不能为空。")
    token = bearer.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    credentials = StudioCredentials(values.get("kt_launch", ""), values.get("kt_session", ""), token)
    if not credentials.headers():
        raise StudioAuthError("请提供 Studio 授权，或使用“仅检测”检查无需授权的本机服务。")
    return credentials


def _auth_path(path: Path) -> Path:
    path = Path(path)
    if path.name != AUTH_FILENAME or path.parent.name != "control":
        raise StudioAuthError("Studio 授权必须位于独立 data/control 目录。")
    root = canonicalize_config_dir(path.parent.parent)
    expected = root / "control" / AUTH_FILENAME
    if path.is_symlink() or expected.parent.is_symlink() or path.resolve(strict=False) != expected:
        raise StudioAuthError("Studio 授权位置不安全。")
    return expected


def load_credentials(path: Path) -> StudioCredentials:
    filename = _auth_path(path)
    try:
        with filename.open("rb") as handle:
            raw = handle.read(MAX_AUTH_BYTES + 1)
    except FileNotFoundError:
        return StudioCredentials()
    except OSError:
        raise StudioAuthError("无法读取 Studio 授权，请在客户端重新授权。") from None
    try:
        if os.name != "nt" or len(raw) > MAX_AUTH_BYTES:
            raise ValueError
        envelope = json.loads(raw.decode("utf-8"))
        if (not isinstance(envelope, dict) or set(envelope) != {"version", "protected"}
                or type(envelope["version"]) is not int or envelope["version"] != 1
                or not isinstance(envelope["protected"], str)
                or not envelope["protected"].startswith("dpapi:")):
            raise ValueError
        protected = base64.b64decode(envelope["protected"][6:], validate=True)
        plaintext = _dpapi_unprotect(protected)
        if len(plaintext) > MAX_AUTH_BYTES:
            raise ValueError
        payload = json.loads(plaintext.decode("utf-8"))
        if (not isinstance(payload, dict)
                or set(payload) != {"version", "audience", "launch_cookie", "session_cookie", "bearer_token"}
                or type(payload["version"]) is not int or payload["version"] != 1
                or payload["audience"] != API_BASE):
            raise ValueError
        result = StudioCredentials(payload["launch_cookie"], payload["session_cookie"], payload["bearer_token"])
        if not result.headers():
            raise ValueError
        return result
    except Exception:
        raise StudioAuthError("Studio 授权损坏、属于其他 Windows 用户或已无法解密；请重新授权。") from None


def save_credentials(path: Path, credentials: StudioCredentials) -> None:
    filename = _auth_path(path)
    if os.name != "nt" or not credentials.headers():
        raise StudioAuthError("Studio 授权仅支持 Windows DPAPI；未保存凭据。")
    payload = {"version": 1, "audience": API_BASE,
               "launch_cookie": credentials.launch_cookie, "session_cookie": credentials.session_cookie,
               "bearer_token": credentials.bearer_token}
    try:
        protected = _dpapi_protect(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    except Exception:
        raise StudioAuthError("Windows DPAPI 保护 Studio 授权失败；未保存凭据。") from None
    envelope = {"version": 1, "protected": "dpapi:" + base64.b64encode(protected).decode("ascii")}
    filename.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".studio-auth-", suffix=".tmp", dir=filename.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(envelope, handle)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, filename)
    finally:
        try:
            Path(temporary).unlink()
        except FileNotFoundError:
            pass


def clear_credentials(path: Path) -> None:
    filename = _auth_path(path)
    try:
        filename.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        raise StudioAuthError("清除 Studio 本机授权失败。") from None


def validate_studio_http_path(path: str) -> None:
    if (not isinstance(path, str) or not path.startswith("/api/")
            or "\\" in path or "//" in path or "?" in path or "#" in path
            or any(ord(c) < 32 or ord(c) == 127 for c in path)):
        raise StudioAuthError("拒绝向非本机 Studio API 发送授权。")


def validate_studio_websocket(url: str) -> None:
    try:
        parsed = urlsplit(url)
        valid = (parsed.scheme == "ws" and parsed.netloc == "127.0.0.1:8001"
                 and parsed.path.startswith("/ws/sessions/") and "\\" not in parsed.path
                 and not parsed.query and not parsed.fragment
                 and not any(ord(c) < 32 or ord(c) == 127 for c in url))
    except (ValueError, TypeError):
        valid = False
    if not valid:
        raise StudioAuthError("拒绝向非本机 Studio WebSocket 发送授权。")


def auth_failure_message(*, launch_gate: bool = False) -> str:
    if launch_gate:
        return "Studio 当前本机登录态缺失或已过期（kt_launch）；请保持桌面 Studio 打开，客户端会后台自动重连。"
    return "Studio 拒绝当前登录态；客户端会后台检测，不需要填写额外的授权表单。"


async def probe_credentials(credentials: StudioCredentials, *, timeout: float = 5.0) -> None:
    """Read-only admission check; never returns sessions or native response text."""
    try:
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(base_url=API_BASE, headers=credentials.headers(),
                                         trust_env=False, follow_redirects=False, timeout=timeout) as client:
                async with client.stream("GET", "/api/sessions/open") as response:
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        data.extend(chunk)
                        if len(data) > 4 * 1024 * 1024:
                            raise StudioAuthError("Studio 检测响应过大；未保存或替换已有授权。")
                    response = httpx.Response(response.status_code, content=bytes(data))
    except (httpx.HTTPError, OSError, TimeoutError):
        raise StudioAuthError("无法连接本机 Studio（127.0.0.1:8001）；请先启动 Studio。") from None
    if response.status_code == 401:
        raise StudioAuthorizationRequired(auth_failure_message(launch_gate=response.text.strip() == "launch token required"))
    if response.status_code == 403:
        raise StudioAuthorizationRequired("Studio 已拒绝访问（403）；请检查该用户的会话权限。")
    if response.status_code != 200:
        raise StudioAuthError("Studio 检测未通过；未保存或替换已有授权。")
    try:
        payload = response.json()
        if not isinstance(payload, (dict, list)) or len(response.content) > 4 * 1024 * 1024:
            raise ValueError
    except ValueError:
        raise StudioAuthError("Studio 返回的数据格式不兼容；未保存授权。") from None

