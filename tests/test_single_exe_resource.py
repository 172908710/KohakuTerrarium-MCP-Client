from __future__ import annotations

import ctypes
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[1]


def launcher_module():
    spec = importlib.util.spec_from_file_location("resource_launcher", ROOT / "scripts/single_exe_launcher.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def manifest_for(module, raw):
    return {
        "version": 1, "storage": "pe-resource",
        "resource_type": module.PAYLOAD_RESOURCE_TYPE, "resource_id": module.PAYLOAD_RESOURCE_ID,
        "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
    }


def test_resource_reader_bounds_seeks_and_releases_once():
    module = launcher_module()
    buffer = ctypes.create_string_buffer(b"prefixPAYLOADsuffix")
    releases = []
    reader = module._ResourceReader(ctypes.addressof(buffer) + 6, 7, lambda: releases.append(True))
    with reader:
        assert reader.read(3) == b"PAY"
        assert reader.tell() == 3
        assert reader.seek(-2, os.SEEK_END) == 5
        assert reader.read(1000) == b"AD"
        assert reader.read() == b""
        assert reader.seek(-3, os.SEEK_CUR) == 4
        assert reader.read() == b"OAD"
        assert reader.seek(1000) == 1000
        assert reader.read() == b""
        assert reader.seek(0) == 0
        assert reader.read(0) == b""
        assert reader.read(-1) == b"PAYLOAD"
        with pytest.raises(ValueError):
            reader.seek(-1)
        with pytest.raises(ValueError):
            reader.seek(0, 999)
    reader.close()
    assert releases == [True]
    with pytest.raises(ValueError):
        reader.read()


def test_zipfile_reads_mapped_resource_without_touching_prefix_suffix():
    module = launcher_module()
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("test.txt", "synthetic program content")
        archive.comment = b"supported zip comment"
    raw = output.getvalue()
    buffer = ctypes.create_string_buffer(b"not-a-zip" + raw + b"not-part-of-zip")
    with module._ResourceReader(ctypes.addressof(buffer) + 9, len(raw), lambda: None) as reader:
        with zipfile.ZipFile(reader) as archive:
            assert archive.read("test.txt") == b"synthetic program content"
            assert archive.comment == b"supported zip comment"


@pytest.mark.parametrize("mutation", [
    {"version": 2}, {"storage": "path"}, {"resource_type": 9}, {"resource_id": 102},
    {"size": 0}, {"size": -1}, {"size": True}, {"size": 2**32},
    {"sha256": "not-a-digest"}, {"sha256": 1},
])
def test_invalid_frozen_manifest_fails_closed(tmp_path, monkeypatch, mutation):
    module = launcher_module()
    expected = manifest_for(module, b"payload")
    expected.update(mutation)
    folder = tmp_path / "payload"
    folder.mkdir()
    (folder / module.PAYLOAD_MANIFEST).write_text(json.dumps(expected), encoding="utf-8")
    monkeypatch.setattr(module.sys, "frozen", True, raising=False)
    monkeypatch.setattr(module.sys, "_MEIPASS", str(tmp_path), raising=False)
    with pytest.raises(RuntimeError, match="元数据损坏"):
        module._payload_manifest()


def test_missing_or_oversized_frozen_manifest_never_falls_back(tmp_path, monkeypatch):
    module = launcher_module()
    monkeypatch.setattr(module.sys, "frozen", True, raising=False)
    monkeypatch.setattr(module.sys, "_MEIPASS", str(tmp_path), raising=False)
    with pytest.raises(RuntimeError, match="元数据损坏"):
        module._payload_manifest()
    folder = tmp_path / "payload"
    folder.mkdir()
    (folder / module.PAYLOAD_MANIFEST).write_text(" " * 4097)
    with pytest.raises(RuntimeError, match="元数据损坏"):
        module._payload_manifest()


def test_valid_manifest_reads_only_metadata(tmp_path, monkeypatch):
    module = launcher_module()
    expected = manifest_for(module, b"synthetic resource")
    folder = tmp_path / "payload"
    folder.mkdir()
    (folder / module.PAYLOAD_MANIFEST).write_text(json.dumps(expected), encoding="utf-8")
    monkeypatch.setattr(module.sys, "frozen", True, raising=False)
    monkeypatch.setattr(module.sys, "_MEIPASS", str(tmp_path), raising=False)
    assert module._payload_manifest() == expected


@pytest.mark.parametrize("actual", [b"truncated", b"correct resource altered", b""])
def test_resource_hash_or_size_failure_closes_view(monkeypatch, actual):
    module = launcher_module()
    manifest = manifest_for(module, b"correct resource")
    stream = io.BytesIO(actual)
    monkeypatch.setattr(module, "_open_resource_payload", lambda size: stream)
    with pytest.raises(RuntimeError, match="校验失败"):
        with module._verified_payload(manifest, None):
            pytest.fail("unverified resource must not be consumed")
    assert stream.closed


def test_resource_verification_rewinds_and_closes_same_view(monkeypatch):
    module = launcher_module()
    raw = b"correct resource"
    manifest = manifest_for(module, raw)
    stream = io.BytesIO(raw)
    monkeypatch.setattr(module, "_open_resource_payload", lambda size: stream)
    with module._verified_payload(manifest, None) as verified:
        assert verified is stream
        assert verified.tell() == 0
        assert verified.read() == raw
    assert stream.closed


def test_builder_embeds_resource_not_large_add_data(tmp_path, monkeypatch):
    tmp_path = tmp_path / "client,release with spaces"
    tmp_path.mkdir()
    spec = importlib.util.spec_from_file_location("resource_builder", ROOT / "scripts/build_single_exe.py")
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    payload = tmp_path / "portable.zip"
    payload.write_bytes(b"synthetic portable payload")
    entry = tmp_path / "launcher.py"
    entry.write_text("pass")
    monkeypatch.setattr(builder, "ROOT", tmp_path)
    monkeypatch.setattr(builder, "PAYLOAD", payload)
    monkeypatch.setattr(builder, "ENTRY", entry)
    import types
    import sys
    monkeypatch.setitem(sys.modules, "PyInstaller", types.SimpleNamespace(__version__=builder.PYINSTALLER_VERSION))
    commands = []
    manifests = []

    def run(command):
        commands.append(command)
        built = tmp_path / ".single-exe-build/dist/KohakuTerrarium-MCP-Client.exe"
        built.parent.mkdir(parents=True)
        built.write_bytes(b"synthetic exe")

    monkeypatch.setattr(builder, "_run", run)
    monkeypatch.setattr(builder, "_verify_built_payload", lambda built, path: manifests.append(json.loads(path.read_text())))
    output = tmp_path / "release.exe"
    assert builder.build(output) == output
    command = commands[0]
    resource_fields = command[command.index("--resource") + 1].split(",")
    assert resource_fields[1:] == ["10", "101", "0"]
    assert (tmp_path / ".single-exe-build/spec" / resource_fields[0]).resolve() == payload.resolve()
    assert not Path(resource_fields[0]).is_absolute()
    assert command[command.index("--add-data") + 1].endswith("portable-payload.json;payload")
    assert str(payload) not in command[command.index("--add-data") + 1]
    assert manifests[0]["sha256"] == hashlib.sha256(payload.read_bytes()).hexdigest()
    assert output.with_suffix(".exe.sha256").is_file()


@pytest.mark.skipif(os.name != "nt", reason="real Windows resource mapping")
def test_real_windows_resource_mapping_hash_zip_and_handle_release(tmp_path, monkeypatch):
    import shutil
    pyinstaller = pytest.importorskip("PyInstaller")
    from PyInstaller.utils.win32 import winresource
    module = launcher_module()
    image = tmp_path / "tiny,资源 with spaces.exe"
    bootloader = Path(pyinstaller.__file__).parent / "bootloader/Windows-64bit-intel/runw.exe"
    shutil.copy2(bootloader, image)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("program.txt", b"synthetic resource content")
    raw = output.getvalue()
    payload = tmp_path / "tiny.zip"
    payload.write_bytes(raw)
    winresource.add_or_update_resource(str(image), raw, 10, [101], [0])
    monkeypatch.setattr(module.sys, "executable", str(image))
    with module._verified_payload(manifest_for(module, raw), None) as stream:
        with zipfile.ZipFile(stream) as archive:
            assert archive.read("program.txt") == b"synthetic resource content"
    assert stream.closed
    with pytest.raises(ValueError):
        stream.read()
    with pytest.raises(RuntimeError, match="大小不一致"):
        module._open_resource_payload(len(raw) + 1)
    # Write access would fail if either successful or failed map leaked its
    # LOAD_LIBRARY_AS_DATAFILE_EXCLUSIVE handle.
    with image.open("r+b") as handle:
        assert handle.read(2) == b"MZ"
    image.unlink()


@pytest.mark.skipif(os.name != "nt", reason="real Windows resource mapping")
def test_real_windows_missing_resource_and_image_fail_cleanly(tmp_path, monkeypatch):
    import shutil
    pyinstaller = pytest.importorskip("PyInstaller")
    module = launcher_module()
    image = tmp_path / "no-payload.exe"
    bootloader = Path(pyinstaller.__file__).parent / "bootloader/Windows-64bit-intel/runw.exe"
    shutil.copy2(bootloader, image)
    monkeypatch.setattr(module.sys, "executable", str(image))
    with pytest.raises(RuntimeError, match="大小不一致"):
        module._open_resource_payload(1)
    with image.open("r+b") as handle:
        assert handle.read(2) == b"MZ"
    image.unlink()
    with pytest.raises(RuntimeError, match="无法读取"):
        module._open_resource_payload(1)
