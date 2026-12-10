"""Local-only explicit consent UI for manual or Studio-only automatic authorization."""
from __future__ import annotations

import asyncio
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import ttk, messagebox

from .studio_auth import (
    AUTH_FILENAME, StudioAuthError, clear_credentials, load_credentials,
    parse_credentials, probe_credentials, save_credentials,
)


HELP = (
    "授权范围：允许此 MCP 的会话读取、发送消息及目标工具访问你已有的 Studio。"
    "不会新建会话，也不会关闭 Studio 鉴权。持有 MCP 地址的人可使用这些工具，请妥善保管地址。\n\n"
    "推荐：勾选“自动同步 Studio 本机登录态”，首次明确同意后，仅从当前 Windows 用户的"
    "Studio 专用 WebView 中读取本机 kt_launch。系统保护不允许时会停止，不绕过保护。"
    "后台每 30 秒只读检测，Studio 重启后尝试更新授权；不会自动重发失败消息。\n\n"
    "也可手动授权：在已打开的 Studio 中打开开发者工具"
    "（F12 或 Ctrl+Shift+I；若桌面壳禁用则用官方授权出口），"
    "进入 Application/应用 → Cookies → http://127.0.0.1:8001，复制 kt_launch 的 Value。"
    "也可在 Network/网络的 /api/sessions/open 请求中查看 Cookie 请求头。"
    "不要使用 document.cookie，它读不到 HttpOnly Cookie。\n\n"
    "只粘贴 kt_launch 的值，或 kt_launch=…; kt_session=…；其他 Cookie 不接受。"
    "API token 是 Studio 的可选高级授权，不是公网验证 key。"
    "凭据仅存本机并由当前 Windows 用户的 DPAPI 加密；不读取其他浏览器/网站的 Cookie，不上传公网。"
    "不要发到聊天里，并注意清除剪贴板历史。未启用自动同步时，Studio 重启后需手动更新授权。"
)


class StudioAuthDialog:
    def __init__(self, owner, config_root: Path):
        self.owner = owner
        self.path = Path(config_root) / "control" / AUTH_FILENAME
        self.window = tk.Toplevel(owner.root)
        self.window.title("Studio 授权（仅本机）")
        # A transient whose owner is withdrawn remains invisible on Windows.
        # The standalone consent helper intentionally has a hidden root.
        if owner.root.state() != "withdrawn":
            self.window.transient(owner.root)
        self.window.resizable(False, False)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.closed = False
        self._generation = 0
        self._queue = queue.SimpleQueue()
        self._poll_id = None
        self._busy = False
        self.cookie_var = tk.StringVar()
        self.token_var = tk.StringVar()
        self.status_var = tk.StringVar(value=(
            "已保存本机授权（尚未检测有效性）。" if self.path.is_file() else "尚未保存 Studio 授权；文件工具不受影响。"))
        frame = ttk.Frame(self.window, padding=12)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=HELP, wraplength=620, justify="left").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))
        self.sync = getattr(owner, "_studio_auth_sync", None)
        self.auto_var = tk.BooleanVar(value=bool(self.sync is not None and self.sync.enabled))
        self.auto_check = ttk.Checkbutton(frame, text="自动同步 Studio 本机登录态（首次需同意）",
                                          variable=self.auto_var, command=self.toggle_auto)
        self.auto_check.grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 6))
        ttk.Label(frame, text="Studio Cookie（手动）").grid(row=2, column=0, sticky="w", padx=(0, 8))
        self.cookie_entry = ttk.Entry(frame, textvariable=self.cookie_var, show="*", width=62)
        self.cookie_entry.grid(row=2, column=1, sticky="ew", pady=4)
        ttk.Label(frame, text="API token（可选）").grid(row=3, column=0, sticky="w", padx=(0, 8))
        self.token_entry = ttk.Entry(frame, textvariable=self.token_var, show="*", width=62)
        self.token_entry.grid(row=3, column=1, sticky="ew", pady=4)
        actions = ttk.Frame(frame)
        actions.grid(row=4, column=0, columnspan=2, sticky="ew", pady=8)
        self.save_button = ttk.Button(actions, text="验证并保存授权", command=self.verify_save)
        self.save_button.pack(side="left")
        self.check_button = ttk.Button(actions, text="仅检测已保存授权", command=self.check_saved)
        self.check_button.pack(side="left", padx=8)
        ttk.Button(actions, text="删除此客户端保存的授权", command=self.forget).pack(side="left")
        ttk.Label(frame, textvariable=self.status_var, wraplength=620).grid(
            row=5, column=0, columnspan=2, sticky="w", pady=(2, 6))
        ttk.Label(frame, text="删除仅让此客户端忘记凭据，不撤销 Studio 会话；已进行的调用可能仍使用旧授权。",
                  wraplength=620).grid(row=6, column=0, columnspan=2, sticky="w")
        ttk.Button(frame, text="关闭", command=self.close).grid(row=7, column=1, sticky="e", pady=(8, 0))
        self.cookie_entry.focus_set()

    def toggle_auto(self):
        if self.closed or self.owner._closing or self.sync is None:
            return
        if self.auto_var.get():
            allowed = messagebox.askyesno("允许自动导入 Studio 登录态？",
                "仅从当前 Windows 用户的 Studio 专用 WebView 中读取本机 kt_launch，"
                "验证后由 Windows DPAPI 加密保存，并在 Studio 重启后尝试自动更新。\n\n"
                "这允许此 MCP 使用会话读取、消息发送和目标工具。"
                "不读取其他浏览器/网站 Cookie，不上传凭据，不关闭 Studio 鉴权；"
                "系统保护不支持时停止，不绕过保护。\n\n是否允许？", parent=self.window)
            if not allowed:
                self.auto_var.set(False)
                return
        self._generation += 1  # An older manual probe cannot overwrite auto.
        self._set_busy(False)
        try:
            if self.auto_var.get():
                self.sync.enable()
            else:
                self.sync.disable()
        except (StudioAuthError, OSError):
            self.auto_var.set(self.sync.enabled)
            self.status_var.set("自动授权设置未能保存；未更改 Studio 配置。")

    def show(self):
        if not self.closed:
            self.window.deiconify()
            self.window.lift()

    def _set_busy(self, value):
        self._busy = value
        state = "disabled" if value else "normal"
        for widget in (self.save_button, self.check_button, self.cookie_entry, self.token_entry):
            widget.configure(state=state)

    def verify_save(self):
        if self.closed or self._busy or self.owner._closing:
            return
        try:
            credentials = parse_credentials(self.cookie_var.get(), self.token_var.get())
        except StudioAuthError as exc:
            self.status_var.set(str(exc))
            return
        self.cookie_var.set("")
        self.token_var.set("")
        if getattr(self, "sync", None) is not None:
            self.sync.pause_pending()
        self._begin(credentials, save=True)

    def check_saved(self):
        if self.closed or self._busy or self.owner._closing:
            return
        try:
            credentials = load_credentials(self.path)
        except StudioAuthError as exc:
            self.status_var.set(str(exc))
            return
        self._begin(credentials, save=False)

    def _begin(self, credentials, *, save):
        self._generation += 1
        generation = self._generation
        self._set_busy(True)
        self.status_var.set("正在只读检测 Studio 授权…（不发送消息或修改目标）")
        # Worker only probes. Saving happens on Tk's thread after the current
        # generation is checked, serializing save/forget/close without a race.
        def worker():
            try:
                asyncio.run(probe_credentials(credentials))
            except StudioAuthError as exc:
                self._queue.put((generation, None, save, str(exc)))
            except Exception:
                self._queue.put((generation, None, save, "Studio 授权检测失败；未替换已有授权。"))
            else:
                self._queue.put((generation, credentials, save, None))
        threading.Thread(target=worker, name="kt-studio-auth-probe", daemon=True).start()
        if self._poll_id is None:
            self._poll_id = self.window.after(75, self._poll)

    def _poll(self):
        self._poll_id = None
        if self.closed or self.owner._closing:
            return
        while True:
            try:
                generation, credentials, save, error = self._queue.get_nowait()
            except queue.Empty:
                break
            if generation != self._generation:
                continue
            self._set_busy(False)
            if error:
                self.status_var.set(error)
                continue
            try:
                if save:
                    save_credentials(self.path, credentials)
            except (StudioAuthError, OSError):
                self.status_var.set("Studio 检测通过，但加密保存失败；未替换已有授权。")
            else:
                self.status_var.set("Studio 只读检测通过；授权已加密保存，下次工具调用生效。" if save
                                    else "Studio 只读检测通过；未修改保存的授权。")
        if self._busy:
            self._poll_id = self.window.after(75, self._poll)

    def forget(self):
        if self.closed or self.owner._closing:
            return
        self._generation += 1
        self._set_busy(False)
        self.cookie_var.set("")
        self.token_var.set("")
        try:
            if getattr(self, "sync", None) is not None:
                self.sync.forget()
                self.auto_var.set(False)
            else:
                clear_credentials(self.path)
        except (StudioAuthError, OSError):
            self.status_var.set("清除本机授权或自动同步许可失败；请重试，未宣称已撤销许可。")
        else:
            self.status_var.set("已删除此客户端保存的授权；Studio 本身及文件工具未改动。")

    def close(self):
        if self.closed:
            return
        self.closed = True
        self._generation += 1
        self.cookie_var.set("")
        self.token_var.set("")
        if self._poll_id is not None:
            self.window.after_cancel(self._poll_id)
            self._poll_id = None
        self.window.destroy()
