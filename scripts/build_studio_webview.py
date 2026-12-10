"""Build the invisible Studio helper from a pinned official WebView2 SDK."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SDK_VERSION = "1.0.4314.35"
SDK_SHA256 = "90778deb1b77e36292828b4b5833c9255c27533f40e0ddd55891ae718944edc4"
SDK_URL = f"https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/{SDK_VERSION}/microsoft.web.webview2.{SDK_VERSION}.nupkg"
COMPONENTS = {
    "lib/net462/Microsoft.Web.WebView2.Core.dll": "Microsoft.Web.WebView2.Core.dll",
    "build/native/x64/WebView2Loader.dll": "WebView2Loader.dll",
    "LICENSE.txt": "LICENSE.txt",
    "NOTICE.txt": "NOTICE.txt",
}


def build() -> Path:
    if os.name != "nt":
        raise RuntimeError("Build the Studio helper on Windows x64.")
    cache = ROOT / ".single-exe-build"
    cache.mkdir(exist_ok=True)
    archive = cache / f"Microsoft.Web.WebView2.{SDK_VERSION}.nupkg"
    if not archive.is_file():
        with urllib.request.urlopen(SDK_URL, timeout=60) as src, archive.open("wb") as dst:
            shutil.copyfileobj(src, dst)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != SDK_SHA256:
        raise RuntimeError("Official WebView2 SDK hash mismatch; no helper installed.")
    target = ROOT / "tools/studio-webview"
    target.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as package:
        for source, filename in COMPONENTS.items():
            (target / filename).write_bytes(package.read(source))
    compiler = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    executable = target / "StudioWebViewAuth.exe"
    subprocess.run([str(compiler), "/nologo", "/target:exe", "/platform:x64", "/out:" + str(executable),
                    "/r:System.Windows.Forms.dll", "/r:System.Drawing.dll",
                    "/r:" + str(target / "Microsoft.Web.WebView2.Core.dll"),
                    str(ROOT / "scripts/StudioWebViewAuth.cs")], check=True, timeout=30)
    inventory = {name: hashlib.sha256((target / name).read_bytes()).hexdigest()
                 for name in [*COMPONENTS.values(), executable.name]}
    (target / "source.json").write_text(json.dumps({"sdk_version": SDK_VERSION, "url": SDK_URL,
        "sdk_sha256": SDK_SHA256, "files": inventory}, indent=2) + "\n", encoding="utf-8")
    return executable


if __name__ == "__main__":
    print(build())
