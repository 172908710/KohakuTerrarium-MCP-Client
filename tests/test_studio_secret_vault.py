"""Synthetic DPAPI fixtures only: never load a real user's Studio files."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "control/studio_secret_vault.py"


def load_module():
    spec = importlib.util.spec_from_file_location("tested_studio_secret_vault", SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def vault(tmp_path, monkeypatch):
    module = load_module()
    monkeypatch.setattr(module, "_windows_available", lambda: True)
    # Not encryption: an opaque test-only table keeps fixture plaintext off disk
    # while letting tests inspect the exact entire payload DPAPI received.
    table, calls = {}, []
    def protect(raw):
        calls.append(raw)
        token = b"synthetic-ciphertext-" + len(calls).to_bytes(4, "big")
        table[token] = raw
        return token
    def unprotect(raw):
        return table[raw]
    monkeypatch.setattr(module, "_dpapi_protect", protect)
    monkeypatch.setattr(module, "_dpapi_unprotect", unprotect)
    path = tmp_path / "data/control/control.json"
    value = module.StudioSecretVault(path)
    return SimpleNamespace(module=module, value=value, tmp=tmp_path, path=path,
                           calls=calls, table=table, protect=protect)


def refused(call):
    with pytest.raises(ValueError) as error:
        call()
    assert str(error.value) == "Studio secret vault operation refused or unavailable."
    assert error.value.__suppress_context__


def test_import_and_constructor_have_no_io(tmp_path, monkeypatch):
    module = load_module()
    def forbidden(*args, **kwargs):
        pytest.fail("constructor performed I/O")
    monkeypatch.setattr(module.Path, "lstat", forbidden)
    monkeypatch.setattr(module.Path, "mkdir", forbidden)
    monkeypatch.setattr(module.os, "open", forbidden)
    value = module.StudioSecretVault(tmp_path / "data/control/control.json")
    assert value.path == tmp_path / "data/control/studio-secrets.json"


def test_roundtrip_full_payload_encryption_metadata_and_delete(vault):
    value = vault.value
    ref = value.put("synthetic-private-secret-\u03c0", "test account")
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,96}", ref)
    assert value.get(ref) == "synthetic-private-secret-\u03c0"
    metadata = value.list_metadata()
    assert len(metadata) == 1
    assert set(metadata[0]) == {"ref", "label", "created_at", "updated_at"}
    assert metadata[0]["ref"] == ref and metadata[0]["label"] == "test account"
    assert "synthetic-private-secret" not in json.dumps(metadata)
    payload = json.loads(vault.calls[0])
    assert payload["entries"][ref]["value"] == "synthetic-private-secret-\u03c0"
    assert payload["audience"] == vault.module.AUDIENCE
    raw = value.path.read_bytes()
    assert b"synthetic-private-secret" not in raw and b"test account" not in raw
    envelope = json.loads(raw)
    assert set(envelope) == {"version", "audience", "purpose", "protection", "protected"}
    assert envelope["protection"] == "WindowsCurrentUserDPAPI"
    assert envelope["protected"].startswith("dpapi:")
    assert value.delete(ref) is True
    assert value.delete(ref) is False
    assert value.list_metadata() == []
    refused(lambda: value.get(ref))


def test_duplicate_values_reuse_ref_without_rewriting(vault):
    ref = vault.value.put("synthetic-repeated", "first")
    raw = vault.value.path.read_bytes()
    assert vault.value.put("synthetic-repeated", "second") == ref
    assert vault.value.path.read_bytes() == raw
    assert len(vault.calls) == 1
    assert vault.value.list_metadata()[0]["label"] == "first"


@pytest.mark.parametrize("ref", ["", "../secret", "x/y", "x\\y", "x\n", "x%20", "a" * 97, 1, None])
def test_refs_are_validated_before_io(vault, ref):
    refused(lambda: vault.value.get(ref))
    refused(lambda: vault.value.delete(ref))
    assert not vault.path.parent.exists()


@pytest.mark.parametrize("value,label", [("", ""), (None, ""), (1, ""),
    ("x" * 65537, ""), ("secret", "secret"), ("secret", "secret label"),
    ("secret", "x" * 129), ("secret", "unsafe\nlabel"), ("secret", None)])
def test_invalid_values_and_labels_do_not_write(vault, value, label):
    refused(lambda: vault.value.put(value, label))
    assert not vault.path.parent.exists()


def test_metadata_scrubs_other_saved_values_in_caller_labels(vault):
    vault.value.put("synthetic-A", "first")
    vault.value.put("synthetic-B", "prefix synthetic-A suffix")
    raw = json.dumps(vault.value.list_metadata())
    assert "synthetic-A" not in raw and "synthetic-B" not in raw
    assert "[redacted]" in raw


def test_non_windows_fails_closed_without_files_or_dpapi(vault, monkeypatch):
    monkeypatch.setattr(vault.module, "_windows_available", lambda: False)
    for call in (lambda: vault.value.put("private"), vault.value.list_metadata,
                 lambda: vault.value.get("valid"), lambda: vault.value.delete("valid"),
                 lambda: vault.value.import_file(vault.tmp / "private.txt"),
                 lambda: vault.value.protect_response({})):
        refused(call)
    assert not vault.path.parent.exists()
    assert not vault.calls


def test_encrypt_failure_writes_no_plaintext_temp_or_vault(vault, monkeypatch):
    def fail(raw):
        raise OSError(raw.decode())
    monkeypatch.setattr(vault.module, "_dpapi_protect", fail)
    refused(lambda: vault.value.put("synthetic-do-not-echo"))
    assert not vault.value.path.exists()
    assert not list(vault.path.parent.glob(".studio-secrets-*"))
    for path in vault.path.parent.iterdir():
        assert b"synthetic-do-not-echo" not in path.read_bytes()


def test_atomic_failure_preserves_prior_vault_and_cleans_temp(vault, monkeypatch):
    ref = vault.value.put("synthetic-old")
    before = vault.value.path.read_bytes()
    def fail(*args):
        raise OSError("synthetic-new")
    monkeypatch.setattr(vault.module.os, "replace", fail)
    refused(lambda: vault.value.put("synthetic-new"))
    assert vault.value.path.read_bytes() == before
    assert vault.value.get(ref) == "synthetic-old"
    assert not list(vault.path.parent.glob(".studio-secrets-*"))


@pytest.mark.parametrize("mutation", ["audience", "purpose", "version", "protection", "extra", "fallback", "duplicate"])
def test_strict_outer_envelope_rejects_before_decryption(vault, monkeypatch, mutation):
    vault.value.put("synthetic-value")
    data = json.loads(vault.value.path.read_bytes())
    if mutation == "extra":
        data["extra"] = "synthetic-sensitive"
    elif mutation == "fallback":
        data["protected"] = "base64-fallback:c2VjcmV0"
    elif mutation == "version":
        data[mutation] = True
    else:
        data[mutation] = "synthetic-sensitive"
    raw = json.dumps(data)
    if mutation == "duplicate":
        del data["duplicate"]
        raw = json.dumps(data)[:-1] + ',"version":1}'
    vault.value.path.write_text(raw, encoding="utf-8")
    monkeypatch.setattr(vault.module, "_dpapi_unprotect", lambda raw: pytest.fail("invalid envelope decrypted"))
    refused(vault.value.list_metadata)


@pytest.mark.parametrize("mutation", ["audience", "purpose", "version", "extra", "ref", "entry", "stamp", "label", "value"])
def test_strict_inner_payload(vault, mutation):
    ref = vault.value.put("synthetic-value")
    payload = json.loads(vault.calls[-1])
    if mutation in {"audience", "purpose", "extra"}:
        payload[mutation] = "synthetic-sensitive"
    elif mutation == "version":
        payload["version"] = True
    elif mutation == "ref":
        payload["entries"]["../bad"] = payload["entries"].pop(ref)
    elif mutation == "entry":
        payload["entries"][ref]["unknown"] = 1
    elif mutation == "stamp":
        payload["entries"][ref]["created_at"] = "2025-99-99T99:99:99.000000Z"
    elif mutation == "label":
        payload["entries"][ref]["label"] = "x\n"
    else:
        payload["entries"][ref]["value"] = 1
    ciphertext = next(reversed(vault.table))
    vault.table[ciphertext] = json.dumps(payload).encode()
    refused(vault.value.list_metadata)


def test_corrupt_and_oversized_vault_is_not_overwritten(vault, monkeypatch):
    vault.path.parent.mkdir(parents=True)
    vault.value.path.write_bytes(b"synthetic-corrupt-and-sensitive")
    refused(lambda: vault.value.put("another-value"))
    assert vault.value.path.read_bytes() == b"synthetic-corrupt-and-sensitive"
    monkeypatch.setattr(vault.module, "MAX_FILE_BYTES", 5)
    refused(vault.value.list_metadata)
    assert not vault.calls


def test_decrypt_failure_is_static_and_failclosed(vault, monkeypatch):
    vault.value.put("synthetic-value")
    def fail(raw):
        raise OSError("synthetic-sensitive-input")
    monkeypatch.setattr(vault.module, "_dpapi_unprotect", fail)
    refused(vault.value.list_metadata)
    refused(lambda: vault.value.put("new-value"))


def test_import_explicit_utf8_file_strip_newline_only(vault):
    path = vault.tmp / "user-key.txt"
    path.write_bytes("  synthetic-\u03c0  \r\n\n".encode())
    ref = vault.value.import_file(path, "manual key")
    assert vault.value.get(ref) == "  synthetic-\u03c0  "
    assert path.read_bytes() == "  synthetic-\u03c0  \r\n\n".encode()


def test_import_exact_size_and_bounds(vault):
    path = vault.tmp / "key.txt"
    path.write_bytes(b"x" * 65536)
    assert len(vault.value.get(vault.value.import_file(path))) == 65536
    for raw in (b"x" * 65537, b"\xff", b"\r\n"):
        path.write_bytes(raw)
        refused(lambda: vault.value.import_file(path))


@pytest.mark.parametrize("relative", ["data/control/key.txt", "studio-auth.json", "control.json",
    "profile.json", "receipts.sqlite3", "other-receipt.txt", ".env", ".env.local",
    "app.py", "program.exe", "script.rb", "script.pl", "config.yaml", ".netrc", ".git-credentials",
    ".kube/config", ".aws/key.txt", "runtime/key.txt", "other/control/key.txt",
    "Program Files/key.txt", "Windows/key.txt", ".ssh/id_rsa"])
def test_import_forbids_program_auth_control_receipt_files_before_open(vault, monkeypatch, relative):
    path = vault.tmp / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"synthetic-sensitive")
    monkeypatch.setattr(vault.module, "_read_file", lambda *args: pytest.fail("forbidden file read"))
    refused(lambda: vault.value.import_file(path))
    assert not vault.value.path.exists()


def test_import_missing_directory_and_traversal(vault):
    refused(lambda: vault.value.import_file(vault.tmp / "missing.txt"))
    refused(lambda: vault.value.import_file(vault.tmp))
    refused(lambda: vault.value.import_file(vault.tmp / ".." / "key.txt"))


def test_reparse_points_are_denied_even_without_symlink_support(vault, monkeypatch):
    original = vault.module.Path.lstat
    def lstat(path):
        if path == vault.path.parent:
            return SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_file_attributes=0x400)
        return original(path)
    monkeypatch.setattr(vault.module.Path, "lstat", lstat)
    refused(lambda: vault.value.put("synthetic-value"))
    assert not vault.calls


def test_symlink_ancestors_vault_and_import_fail_closed(vault):
    target = vault.tmp / "target"
    target.mkdir()
    link = vault.tmp / "linked"
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("OS does not permit unprivileged symlink creation")
    unsafe = vault.module.StudioSecretVault(link / "control/control.json")
    refused(lambda: unsafe.put("synthetic-value"))
    source = target / "key.txt"
    source.write_bytes(b"synthetic-value")
    refused(lambda: vault.value.import_file(link / "key.txt"))
    vault.path.parent.mkdir(parents=True)
    vault.value.path.symlink_to(source)
    refused(vault.value.list_metadata)
    assert source.read_bytes() == b"synthetic-value"


def test_hardlinked_import_and_vault_denied(vault):
    source = vault.tmp / "key.txt"
    source.write_bytes(b"synthetic-value")
    alias = vault.tmp / "alias.txt"
    try:
        os.link(source, alias)
    except OSError:
        pytest.skip("filesystem has no hardlink support")
    refused(lambda: vault.value.import_file(alias))
    vault.path.parent.mkdir(parents=True)
    os.link(source, vault.value.path)
    refused(vault.value.list_metadata)
    refused(lambda: vault.value.put("different"))


def test_separate_instances_threads_serialize_without_lost_updates(vault):
    def store(index):
        value = vault.module.StudioSecretVault(vault.path)
        return value.put("synthetic-thread-" + str(index))
    with ThreadPoolExecutor(max_workers=8) as pool:
        refs = list(pool.map(store, range(20)))
    assert len(set(refs)) == 20
    assert {item["ref"] for item in vault.value.list_metadata()} == set(refs)


def test_crossprocess_sidecar_lock_times_out(vault, monkeypatch):
    vault.value.put("synthetic-value")
    # Child holds the same sidecar using only a synthetic temp path.
    child = r'''
import os,sys,time
fd=os.open(sys.argv[1],os.O_RDWR)
if os.name == 'nt':
 import msvcrt
 msvcrt.locking(fd,msvcrt.LK_NBLCK,1)
else:
 import fcntl
 fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
print('locked',flush=True)
sys.stdin.readline()
os.close(fd)
'''
    process = subprocess.Popen([sys.executable, "-c", child, str(vault.value._lock_path)],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout.readline().strip() == "locked"
        monkeypatch.setattr(vault.module, "LOCK_TIMEOUT", 0.1)
        started = time.monotonic()
        refused(vault.value.list_metadata)
        assert time.monotonic() - started < 2
    finally:
        process.communicate("unlock\n", timeout=5)
    assert len(vault.value.list_metadata()) == 1


def test_protect_response_scrubs_nested_keys_values_and_extra_without_mutation(vault):
    vault.value.put("synthetic-saved")
    original = {"normal": [{"synthetic-saved": "prefix synthetic-saved suffix"}],
                "other": "synthetic-generated"}
    before = json.dumps(original)
    result = vault.value.protect_response(original, ("synthetic-generated", ""))
    raw = json.dumps(result)
    assert "synthetic-saved" not in raw and "synthetic-generated" not in raw
    assert json.dumps(original) == before
    assert result["normal"][0] == {"[redacted]": "prefix [redacted] suffix"}
    refused(lambda: vault.value.protect_response({}, "raw-sensitive"))


@pytest.mark.parametrize("secret", ["pässwörd-123", "测试凭据-Ω"])
@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "utf-16-be"])
def test_private_binary_guard_checks_saved_and_call_local_encoding_without_disclosure(vault, secret, encoding):
    vault.value.put(secret)
    raw = b"\x89PNG-metadata:" + secret.encode(encoding)
    unchanged = bytes(raw)
    before = vault.value.path.read_bytes()
    assert vault.value.contains_secret_bytes(raw) is True
    assert vault.value.contains_secret_bytes(bytearray(raw)) is True
    assert raw == unchanged
    assert vault.value.path.read_bytes() == before
    assert vault.value.contains_secret_bytes(b"harmless bytes") is False
    call_secret = "synthetic-private-call"
    assert vault.value.contains_secret_bytes(call_secret.encode(encoding), (call_secret,)) is True
    assert vault.value.contains_secret_bytes(b"synthetic-private-call") is False


def test_binary_guard_invalid_input_and_storage_failure_are_static_fail_closed(vault, monkeypatch):
    for data, local in [("not bytes", ()), (b"x", "raw"), (b"x", (None,)), (b"x" * (4 * 1024 * 1024 + 1), ())]:
        refused(lambda: vault.value.contains_secret_bytes(data, local))
    vault.value.put("synthetic-value")
    monkeypatch.setattr(vault.value, "_load", lambda: (_ for _ in ()).throw(ValueError("synthetic-private-content")))
    refused(lambda: vault.value.contains_secret_bytes(b"harmless"))


def test_encrypted_temp_is_fsynced_before_atomic_replace(vault, monkeypatch):
    events = []
    original_sync = vault.module.os.fsync
    original_replace = vault.module.os.replace
    def sync(fd):
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode):
            os.lseek(fd, 0, os.SEEK_SET)
            raw = os.read(fd, info.st_size)
            assert b"synthetic-fsync-secret" not in raw
            assert json.loads(raw)["protection"] == "WindowsCurrentUserDPAPI"
            events.append("fsync")
        return original_sync(fd)
    def replace(source, target):
        assert events == ["fsync"]
        assert Path(source).parent == target.parent
        events.append("replace")
        return original_replace(source, target)
    monkeypatch.setattr(vault.module.os, "fsync", sync)
    monkeypatch.setattr(vault.module.os, "replace", replace)
    vault.value.put("synthetic-fsync-secret")
    assert events == ["fsync", "replace"]


@pytest.mark.skipif(os.name != "nt", reason="Windows directory handle semantics")
def test_windows_pins_ancestors_against_directory_substitution(vault, monkeypatch):
    attempted = []
    original_protect = vault.protect
    def protect(raw):
        with pytest.raises(OSError):
            vault.path.parent.rename(vault.path.parent.with_name("moved-control"))
        attempted.append(True)
        return original_protect(raw)
    monkeypatch.setattr(vault.module, "_dpapi_protect", protect)
    vault.value.put("synthetic-pinned")
    assert attempted == [True]
    assert vault.value.path.exists()


def test_path_fixed_and_does_not_follow_configuration(vault):
    vault.path.parent.mkdir(parents=True)
    vault.path.write_text(json.dumps({"vault_path": str(vault.tmp / "escape.json")}), encoding="utf-8")
    vault.value.put("synthetic-value")
    assert vault.value.path == vault.path.parent / "studio-secrets.json"
    assert not (vault.tmp / "escape.json").exists()
    for path in (vault.tmp / "control.json", vault.tmp / "control/other.json",
                 vault.tmp / "control/../control/control.json"):
        refused(lambda: vault.module.StudioSecretVault(path))
