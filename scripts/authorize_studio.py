"""Open explicit local Studio consent without restarting any MCP/SSH service.

Run with the bundled pythonw.exe -I -X utf8. No credential access occurs unless
the user opts in through the local confirmation dialog. Prints only a boolean
read-only tool check, never cookies, tokens, session identities or content.
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
from pathlib import Path
import queue
import sys
import threading
import tkinter as tk
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kt_mcp_client.config import canonicalize_config_dir
from kt_mcp_client.studio_auth_gui import StudioAuthDialog
from kt_mcp_client.studio_auth_sync import StudioAutoAuthManager


def run(config_root: Path) -> None:
    config_root = canonicalize_config_dir(config_root)
    root = tk.Tk()
    root.withdraw()
    owner = SimpleNamespace(root=root, _closing=False, _studio_auth_dialog=None)
    owner._studio_auth_sync = StudioAutoAuthManager(owner, config_root)
    owner._studio_auth_sync.start()
    dialog = StudioAuthDialog(owner, config_root)
    owner._studio_auth_dialog = dialog
    results = queue.SimpleQueue()
    checking = False
    checked = False

    def check_tool():
        try:
            config = config_root / "control/control.json"
            if not config.is_file():
                results.put(False)
                return
            spec = importlib.util.spec_from_file_location("explicit_studio_check", ROOT / "control/studio_control.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            result = asyncio.run(module.StudioControl(config).call("sessions_list", {}))
            results.put(not result.isError)
        except Exception:
            results.put(False)

    def monitor():
        nonlocal checking, checked
        if dialog.closed:
            owner._closing = True
            owner._studio_auth_sync.close()
            root.destroy()
            return
        try:
            success = results.get_nowait()
        except queue.Empty:
            pass
        else:
            checking, checked = False, True
            dialog.status_var.set("Studio 已接通，实际 sessions_list 只读工具验证成功。" if success
                                  else "本机授权已保存，但 sessions_list 验证失败；请保留错误状态继续检查。")
            print(json.dumps({"studio_sessions_list_verified": success, "credentials_disclosed": False,
                              "mcp_or_studio_restarted": False}), flush=True)
        if (not checked and not checking and owner._studio_auth_sync.enabled
                and "成功" in owner._studio_auth_sync.status):
            checking = True
            threading.Thread(target=check_tool, name="kt-studio-explicit-tool-check", daemon=True).start()
        root.after(250, monitor)

    root.after(250, monitor)
    dialog.show()
    root.mainloop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--config-root", required=True, type=Path)
    args = parser.parse_args()
    run(args.config_root)
