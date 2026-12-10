"""Build one Windows EXE launcher around the verified portable payload.

One-file builds store the large offline ZIP as a Windows data resource rather
than PyInstaller extract-on-every-launch data. Only small version metadata and
the bootstrap runtime are extracted on warm launches. KT/SSH behavior is unchanged.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
PAYLOAD = ROOT / "dist" / "KohakuTerrarium-MCP-Client-Windows-x64-portable.zip"
ENTRY = ROOT / "scripts" / "single_exe_launcher.py"
PYINSTALLER_NAME = "PyInstaller"
PYINSTALLER_VERSION = "6.22.0"
PAYLOAD_MANIFEST = "portable-payload.json"
PAYLOAD_RESOURCE_TYPE = 10
PAYLOAD_RESOURCE_ID = 101


def _write_payload_manifest(path: Path) -> None:
    with PAYLOAD.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    path.write_text(json.dumps({
        "version": 1, "storage": "pe-resource", "sha256": digest,
        "size": PAYLOAD.stat().st_size,
        "resource_type": PAYLOAD_RESOURCE_TYPE, "resource_id": PAYLOAD_RESOURCE_ID,
    }, sort_keys=True) + "\n", encoding="utf-8")


def _verify_built_payload(built: Path, manifest: Path) -> None:
    """Keep the large ZIP out of PyInstaller's per-launch extraction list."""
    import pefile
    from PyInstaller.archive.readers import CArchiveReader

    archive = CArchiveReader(str(built))
    if any(name.replace("\\", "/").endswith(PAYLOAD.name) for name in archive.toc):
        raise RuntimeError("portable ZIP must not be in the one-file extraction archive")
    manifest_entries = [name for name in archive.toc
                        if name.replace("\\", "/") == "payload/" + PAYLOAD_MANIFEST]
    if len(manifest_entries) != 1 or archive.extract(manifest_entries[0]) != manifest.read_bytes():
        raise RuntimeError("payload metadata was not bundled correctly")
    expected = json.loads(manifest.read_text(encoding="utf-8"))
    with pefile.PE(str(built), fast_load=True) as pe:
        pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_RESOURCE"]])
        matches = [language.data.struct
                   for resource in pe.DIRECTORY_ENTRY_RESOURCE.entries
                   if resource.id == PAYLOAD_RESOURCE_TYPE
                   for name in resource.directory.entries if name.id == PAYLOAD_RESOURCE_ID
                   for language in name.directory.entries]
        if len(matches) != 1 or matches[0].Size != expected["size"]:
            raise RuntimeError("portable payload resource size mismatch")
        offset = pe.get_offset_from_rva(matches[0].OffsetToData)
    digest = hashlib.sha256()
    with built.open("rb") as handle:
        handle.seek(offset)
        remaining = expected["size"]
        while remaining:
            block = handle.read(min(1024 * 1024, remaining))
            if not block:
                raise RuntimeError("truncated payload resource")
            digest.update(block)
            remaining -= len(block)
    if digest.hexdigest() != expected["sha256"]:
        raise RuntimeError("portable payload resource checksum mismatch")


def _run(command: list[str]) -> None:
    subprocess.run(command, cwd=ROOT, check=True)


def build(output: Path) -> Path:
    if not PAYLOAD.is_file():
        _run([sys.executable, str(ROOT / "scripts" / "build_portable.py"), "--zip-only"])
    if not PAYLOAD.is_file():
        raise RuntimeError("portable payload was not built")
    try:
        import PyInstaller
    except ImportError as exc:
        raise RuntimeError(
            "PyInstaller is required in the build venv; install "
            "pyinstaller==6.22.0 first"
        ) from exc
    if PyInstaller.__version__ != PYINSTALLER_VERSION:
        raise RuntimeError(f"Build with pyinstaller=={PYINSTALLER_VERSION}")

    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    work = ROOT / ".single-exe-build"
    dist = work / "dist"
    spec = work / "spec"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    manifest = work / PAYLOAD_MANIFEST
    _write_payload_manifest(manifest)
    try:
        _run([
            sys.executable,
            "-m",
            PYINSTALLER_NAME,
            "--noconfirm",
            "--clean",
            "--onefile",
            "--windowed",
            "--name",
            "KohakuTerrarium-MCP-Client",
            "--distpath",
            str(dist),
            "--workpath",
            str(work / "work"),
            "--specpath",
            str(spec),
            "--add-data",
            f"{manifest};payload",
            "--resource",
            # PyInstaller splits --resource on commas. Anchor a relative path
            # to the generated spec so commas in the checkout path are safe.
            f"{os.path.relpath(PAYLOAD, spec)},{PAYLOAD_RESOURCE_TYPE},{PAYLOAD_RESOURCE_ID},0",
            str(ENTRY),
        ])
        built = dist / "KohakuTerrarium-MCP-Client.exe"
        if not built.is_file():
            raise RuntimeError("PyInstaller did not produce the EXE")
        _verify_built_payload(built, manifest)
        shutil.copy2(built, output)
        # Compute the digest in Python so the build does not depend on a
        # second shell (and so paths containing quotes cannot alter a command).
        with output.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        output.with_suffix(output.suffix + ".sha256").write_text(
            f"{digest}  {output.name}\n", encoding="ascii"
        )
        return output
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "dist" / "KohakuTerrarium-MCP-Client.exe",
    )
    args = parser.parse_args()
    result = build(args.output)
    print(result)


if __name__ == "__main__":
    main()
