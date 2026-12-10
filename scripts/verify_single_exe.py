"""Windows EXE acceptance checks, with a copied EXE and synthetic cache only.

No live profile, key or network service is read or changed. First-run workspace
metadata discovery follows the portable initializer's normal policy. Failed
runs clean up only processes whose executables are inside our temporary tree.
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time


def require(value, message):
    if not value:
        raise RuntimeError(message)


def sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def check(exe: Path) -> dict:
    require(not sys.flags.optimize, "Acceptance checks require unoptimized Python")
    require(os.name == "nt", "Run Windows EXE checks on Windows")
    require(exe.is_file(), "EXE does not exist")
    import psutil
    from ctypes import WINFUNCTYPE
    target = Path(tempfile.mkdtemp(prefix="kt-fast-acceptance-", dir=Path(os.environ["LOCALAPPDATA"]) / "Temp"))
    app = target / "KohakuTerrarium/MCPClientSingle/app"
    # Copy first: a valid portable installation beside the original EXE takes
    # precedence over LOCALAPPDATA, regardless of the subprocess working dir.
    release = target / "release"
    release.mkdir()
    isolated_exe = release / exe.name
    durations = {}
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    callback_type = WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]

    def windows(pid):
        found = []

        @callback_type
        def enumerate_window(hwnd, _):
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value == pid:
                name = ctypes.create_unicode_buffer(256)
                user32.GetClassNameW(hwnd, name, 256)
                found.append((hwnd, name.value, bool(user32.IsWindowVisible(hwnd))))
            return True

        user32.EnumWindows(enumerate_window, 0)
        return found

    def owned_processes():
        found = []
        for process in psutil.process_iter(["pid", "exe"]):
            try:
                image = process.info.get("exe")
                if image and Path(image).is_relative_to(target):
                    found.append(process)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        return found

    try:
        shutil.copy2(exe, isolated_exe)
        require(sha256(exe) == sha256(isolated_exe), "Isolated EXE checksum differs")
        env = {**os.environ, "LOCALAPPDATA": str(target),
               "PYTHONPATH": "Z:\\not-python", "PYTHONHOME": "Z:\\not-python"}
        env.pop("KT_MCP_PROVISION_TOKEN", None)

        def run_check(name):
            start = time.monotonic()
            result = subprocess.run([str(isolated_exe), "--check"], cwd=target, env=env,
                                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
            if result.returncode != 0:
                # This is a synthetic installation with no provisioned secrets.
                # Still redact endpoint-like values from diagnostic evidence.
                import re
                detail = re.sub(r"https?://[^\s\"'<>]+/mcp/[^\s\"'<>]+", "<redacted-endpoint>",
                                result.stdout + result.stderr)
                detail = re.sub(r"[A-Za-z0-9_-]{43,128}", "<redacted-value>", detail)
                raise RuntimeError(f"{name} returned {result.returncode}: {detail[-2000:]}")
            durations[name] = round(time.monotonic() - start, 3)

        run_check("fresh_install")
        fixed = (Path(__file__).resolve().parents[1] / "src/kt_mcp_client/provisioning.py").read_bytes()
        require((app / "src/kt_mcp_client/provisioning.py").read_bytes() == fixed, "Wrong source extracted")
        profile_path = app / "data/profile.json"
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
        require(not profile.get("secret_protected") and not profile.get("provision_token_protected"),
                "Fresh synthetic profile unexpectedly has credentials")
        canaries = {"data/device-preservation-canary.txt": b"synthetic device, not a key",
                    # Isolated GUI acceptance must never read the live Studio.
                    "data/control/studio-auto-auth.json": b'{"version":1,"enabled":false,"scope":"studio-webview-localhost-kt_launch-only"}',
                    "workspace/preservation-canary.txt": b"synthetic workspace"}
        for name, raw in canaries.items():
            destination = app / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(raw)
        profile_hash = sha256(profile_path)
        marker = app / ".single-exe-payload-sha256"
        marker.write_text("0" * 64 + "\n", encoding="ascii")
        run_check("forced_version_upgrade")
        require(marker.read_text(encoding="ascii").strip() != "0" * 64, "Upgrade marker unchanged")
        run_check("warm_cache_check")
        (app / "src/kt_mcp_client/gui.py").unlink()
        run_check("repair_missing_program_file")
        require((app / "src/kt_mcp_client/gui.py").is_file(), "Missing GUI was not repaired")
        require((app / "src/kt_mcp_client/provisioning.py").read_bytes() == fixed, "Wrong repair source")
        require(sha256(profile_path) == profile_hash, "Synthetic profile changed")
        for name, raw in canaries.items():
            require((app / name).read_bytes() == raw, "Synthetic canary changed")

        pythonw = app / "runtime/pythonw.exe"
        start = time.monotonic()
        gui = subprocess.Popen([str(isolated_exe)], cwd=target, env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        gui_process = None
        first_visible = None
        tray = None
        while time.monotonic() - start < 40:
            for process in owned_processes():
                try:
                    if Path(process.exe()) == pythonw:
                        gui_process = process
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            if gui_process is not None:
                owned = windows(gui_process.pid)
                tray = next((hwnd for hwnd, name, _ in owned
                             if name.startswith("KohakuTerrariumMCPTray-")), None)
                if tray and any(name == "TkTopLevel" and visible for _, name, visible in owned):
                    first_visible = round(time.monotonic() - start, 3)
                    break
            time.sleep(0.025)
        require(first_visible is not None and gui_process is not None, "Isolated GUI did not become visible")
        posted = user32.PostMessageW(tray, 0x0111, 1002, 0)  # WM_COMMAND, normal tray Exit
        require(posted, "Unable to request normal tray shutdown")
        gui_returncode = gui_process.wait(timeout=30)
        require(gui_returncode == 0, f"GUI shutdown returned {gui_returncode}")
        require(gui.wait(timeout=30) == 0, "Launcher failed")
        report = {
            "exe": str(exe), "sha256": sha256(exe), "copied_exe_and_cache_isolated": True,
            "fresh_install_passed": True, "forced_upgrade_preserved_synthetic_state": True,
            "missing_program_file_repaired": True, "poisoned_python_environment_ignored": True,
            "gui_visible_seconds_on_warm_cache": first_visible,
            "normal_tray_shutdown_exit_code": gui_returncode, "live_profile_not_read": True,
            "studio_auto_import_explicitly_disabled_in_sandbox": True,
            "workspace_metadata_discovery": "normal portable initializer policy (not fully isolated)",
            "durations_seconds": durations, "clean_windows_vm_tested": False,
        }
        return report
    finally:
        # Test-only fallback after bounded graceful checks. Never stop a process
        # outside this unique temporary tree, especially the user's real client.
        for process in owned_processes():
            try:
                for hwnd, name, _ in windows(process.pid):
                    if name.startswith("KohakuTerrariumMCPTray-"):
                        user32.PostMessageW(hwnd, 0x0111, 1002, 0)
                    elif "fast-start" in process.name().lower():
                        user32.PostMessageW(hwnd, 0x0010, 0, 0)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        remaining = owned_processes()
        _, alive = psutil.wait_procs(remaining, timeout=5)
        for process in alive:
            try:
                process.kill()
            except psutil.NoSuchProcess:
                pass
        psutil.wait_procs(alive, timeout=5)
        shutil.rmtree(target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("exe", type=Path)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    report = check(args.exe.resolve())
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
