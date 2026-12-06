"""Same-server address migration with synthetic keys; no external connections."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from helpers import set_test_endpoint
from kt_mcp_client import enrollment as e, gui, provisioning as p
from kt_mcp_client.config import DeviceProfile, load, save

ORIGIN = "https://custom.example.invalid"
ENDPOINT = ORIGIN + "/mcp/" + "Q" * 43


def public_key():
    return Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    ).decode("ascii")


class Reply:
    status = 200

    def __init__(self, payload):
        self.payload = payload

    def read(self, size=-1):
        return json.dumps(self.payload).encode("utf-8")

    def close(self):
        pass


@pytest.fixture
def device(tmp_path, monkeypatch):
    for name in ("KT_MCP_PROVISION_URL", "KT_MCP_PROVISION_TOKEN", "KT_MCP_PROVISION_ORIGIN_MAP"):
        monkeypatch.delenv(name, raising=False)
    # All filesystem operations, including real ACL protection, stay in tmp_path.
    monkeypatch.setenv("KT_MCP_PROVISION_URL", ORIGIN + "/provision")
    private, public = e.ensure_device_key(tmp_path)
    host_key = public_key()
    known = private.parent / "known_hosts"
    old_pin = f"[192.0.2.23]:2223 {host_key}\n".encode("ascii")
    known.write_bytes(old_pin)
    profile = DeviceProfile(
        public_origin=ORIGIN, provision_token="synthetic-shared-registration-key",
        kt_python="python.exe", workspace_path=str(tmp_path / "workspace"),
        kt_home=str(tmp_path / "kt-home"), ssh_host="192.0.2.23", ssh_port=2223,
        ssh_user="kt-mcp-devices", ssh_identity_file=str(private), ssh_known_hosts=str(known),
    )
    set_test_endpoint(profile, ENDPOINT)
    save(profile, tmp_path)
    payload = {
        "enrollment_version": 2, "url": ENDPOINT, "remote_port": 18766,
        "ssh": {"host": "relay.example.invalid", "port": 2223, "user": "kt-mcp-devices",
                "host_key": host_key, "client_key_fingerprint": e.fingerprint(public),
                "remote_bind": "127.0.0.1"},
    }
    return SimpleNamespace(root=tmp_path, private=private, known=known, old_pin=old_pin,
                           profile=profile, payload=payload, host_key=host_key)


def enroll(device, **kwargs):
    return e.enroll_and_save(ORIGIN, ENDPOINT, profile=device.profile,
                            config_path=device.root,
                            opener=lambda *a, **k: Reply(device.payload), **kwargs)


def test_migrates_same_server_and_preserves_device_identity_on_retry(device):
    original_private = device.private.read_bytes()
    original_public = device.private.with_suffix(".pub").read_bytes()
    installation_id = p.get_installation_id(device.root)
    seen = []

    def opener(request, **kwargs):
        seen.append(json.loads(request.data))
        return Reply(device.payload)

    for _ in range(2):
        assert e.enroll_and_save(ORIGIN, ENDPOINT, profile=device.profile,
                                config_path=device.root, opener=opener) == ENDPOINT
    assert device.known.read_text("ascii") == f"[relay.example.invalid]:2223 {device.host_key}\n"
    restored = load(device.root)
    assert (restored.ssh_host, restored.ssh_port) == ("relay.example.invalid", 2223)
    assert restored.provision_token == device.profile.provision_token
    assert device.private.read_bytes() == original_private
    assert device.private.with_suffix(".pub").read_bytes() == original_public
    assert {body["installation_id"] for body in seen} == {installation_id}
    assert len({body["ssh_public_key"] for body in seen}) == 1
    assert all("PRIVATE KEY" not in json.dumps(body) for body in seen)


@pytest.mark.parametrize("old_host,new_host", [
    ("[192.0.2.23]:2223", "[relay.example.invalid]:2223"),
    ("[relay.example.invalid]:2223", "relay.example.invalid"),
    ("relay.example.invalid", "[relay.example.invalid]:2224"),
])
def test_host_and_port_only_changes_are_safe(tmp_path, old_host, new_host):
    path = tmp_path / "known_hosts"
    key = public_key()
    path.write_bytes(("\ufeff# migrated client\r\n\t" + old_host + "\t" + key + " saved-comment\r\n\r\n").encode("utf-8"))
    new = f"{new_host} {key}\n"
    e._write_known_hosts(path, new)
    assert path.read_bytes() == new.encode("ascii")


@pytest.mark.parametrize("wrong_device", [False, True])
def test_changed_server_or_wrong_device_preserves_all_trust_state(device, wrong_device):
    before = (device.root / "profile.json").read_bytes()
    if wrong_device:
        device.payload["ssh"]["client_key_fingerprint"] = e.fingerprint(public_key())
    else:
        device.payload["ssh"]["host_key"] = public_key()
    with pytest.raises(p.ProvisioningError, match="设备|主机密钥"):
        enroll(device)
    assert device.known.read_bytes() == device.old_pin
    assert (device.root / "profile.json").read_bytes() == before
    assert device.profile.ssh_host == "192.0.2.23"


@pytest.mark.parametrize("template", [
    "", "garbage", "host ssh-ed25519 AAAA", "host {key}\nother {key}\n",
    "@revoked host {key}\n", "@cert-authority host {key}\n", "*.invalid {key}\n",
    "!host {key}\n", "host,other {key}\n", "|1|hash|hash {key}\n",
    "[host]:0 {key}\n", "[host]:99999 {key}\n",
])
def test_ambiguous_or_invalid_existing_pin_is_not_silently_reset(tmp_path, template):
    key = public_key()
    path = tmp_path / "known_hosts"
    original = template.format(key=key).encode("ascii")
    path.write_bytes(original)
    with pytest.raises(e.HostPinError):
        e._write_known_hosts(path, f"new.invalid {key}\n")
    assert path.read_bytes() == original


@pytest.mark.parametrize("failure", ["protect", "replace"])
def test_atomic_write_failure_preserves_original_pin(tmp_path, monkeypatch, failure):
    path = tmp_path / "known_hosts"
    key = public_key()
    original = f"old.invalid {key}\n".encode("ascii")
    path.write_bytes(original)

    def fail(*args, **kwargs):
        raise OSError("synthetic write failure")

    monkeypatch.setattr(e if failure == "protect" else e.os,
                        "_protect_path" if failure == "protect" else "replace", fail)
    with pytest.raises(OSError):
        e._write_known_hosts(path, f"new.invalid {key}\n")
    assert path.read_bytes() == original
    assert not list(tmp_path.glob(".known_hosts-*"))


def test_first_pin_is_not_published_if_acl_protection_fails(tmp_path, monkeypatch):
    path = tmp_path / "known_hosts"
    monkeypatch.setattr(e, "_protect_path", lambda *a, **k: (_ for _ in ()).throw(OSError("acl")))
    with pytest.raises(OSError):
        e._write_known_hosts(path, f"host.invalid {public_key()}\n")
    assert not path.exists()
    assert not list(tmp_path.glob(".known_hosts-*"))


def test_save_failure_rolls_back_profile_and_pin_and_retry_recovers(device, monkeypatch):
    original_profile = (device.root / "profile.json").read_bytes()
    real_save = e.save
    monkeypatch.setattr(e, "save", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        enroll(device)
    assert device.known.read_bytes() == device.old_pin
    assert (device.root / "profile.json").read_bytes() == original_profile
    assert device.profile.ssh_host == "192.0.2.23"
    monkeypatch.setattr(e, "save", real_save)
    assert enroll(device) == ENDPOINT


def test_strict_device_public_key_writer_does_not_accept_address_migration(tmp_path):
    private, public = e.ensure_device_key(tmp_path)
    original = private.with_suffix(".pub").read_bytes()
    with pytest.raises(ValueError):
        e._write_pinned(private.with_suffix(".pub"), public_key() + "\n")
    assert private.with_suffix(".pub").read_bytes() == original
    assert e.ensure_device_key(tmp_path) == (private, public)


def test_managed_detection_preserves_manual_identity_paths(tmp_path):
    profile = DeviceProfile(ssh_host="manual.invalid", ssh_user="manual",
                            ssh_identity_file=str(tmp_path / "custom-key"),
                            ssh_known_hosts=str(tmp_path / "custom-hosts"))
    assert not e.is_managed_enrollment(profile, tmp_path)
    assert not e.needs_automatic_enrollment(profile, tmp_path)
    profile.ssh_identity_file = str(tmp_path / "device-ssh" / "id_ed25519")
    assert e.is_managed_enrollment(profile, tmp_path)


def test_enrollment_lock_prevents_concurrent_pin_rollback(device, monkeypatch):
    real_save = e.save
    rejected = []

    def failing_save(*args, **kwargs):
        # Re-enter while the first caller has published its pin but not saved.
        # Without an enrollment-wide lock the second caller can commit and
        # then lose its trusted pin to the first caller's rollback.
        with pytest.raises(p.ProvisioningError, match="锁定|另一客户端"):
            enroll(device)
        rejected.append(True)
        raise OSError("first caller failed")

    monkeypatch.setattr(e, "save", failing_save)
    with pytest.raises(OSError, match="first caller failed"):
        enroll(device)
    assert rejected == [True]
    assert device.known.read_bytes() == device.old_pin
    monkeypatch.setattr(e, "save", real_save)
    assert enroll(device) == ENDPOINT


def test_enrollment_lock_excludes_another_process_and_releases(tmp_path):
    source = str(Path(e.__file__).resolve().parents[1])
    code = """
import sys
sys.path.insert(0, sys.argv[1])
from kt_mcp_client import enrollment as e, provisioning as p
try:
    with e._enrollment_lock(sys.argv[2]):
        print('acquired')
except p.ProvisioningError:
    print('blocked')
"""
    command = [sys.executable, "-I", "-c", code, source, str(tmp_path)]
    with e._enrollment_lock(tmp_path):
        result = subprocess.run(command, capture_output=True, text=True, timeout=20, check=True)
        assert result.stdout.strip() == "blocked"
    result = subprocess.run(command, capture_output=True, text=True, timeout=20, check=True)
    assert result.stdout.strip() == "acquired"


@pytest.mark.parametrize("response_failure", [None, "host_key", "network"])
def test_silent_resume_refreshes_custom_origin_before_any_ssh(device, monkeypatch, response_failure):
    """Exercise real GUI/provisioning/enrollment order with fake local processes."""
    monkeypatch.delenv("KT_MCP_PROVISION_URL", raising=False)
    monkeypatch.setattr(gui, "schedule_studio_auto_auth", lambda **kwargs: None, raising=False)
    if response_failure == "host_key":
        device.payload["ssh"]["host_key"] = public_key()
    events = []
    value = gui.ClientGUI.__new__(gui.ClientGUI)
    value.config_path = str(device.root)
    value._supervisor = value._runtime = value._tunnel = None
    value._shutdown_requested = False
    value._report_progress = lambda text: None
    value._pause_monitoring = lambda: None
    value._wait_for_public = lambda *a, **k: events.append("public")

    class Runtime:
        def __init__(self, profile, *a, **k):
            self.profile = profile

        def setup(self):
            events.append("setup")

        def start(self, *, wait_for_public):
            assert wait_for_public is False
            events.append("local")
            return SimpleNamespace(cli_status="ready", local_ready=True)

        def url(self):
            events.append("endpoint-proof")
            return set_test_endpoint(self.profile, ENDPOINT)

    def opener(request, **kwargs):
        assert request.full_url == ORIGIN + "/provision"
        assert request.get_header("X-kt-provision-token") == "synthetic-shared-registration-key"
        assert events == ["setup", "local", "endpoint-proof"]
        events.append("enrollment")
        if response_failure == "network":
            raise p.URLError("synthetic unavailable")
        return Reply(device.payload)

    class Tunnel:
        def __init__(self, profile, *a, **k):
            assert profile.ssh_host == "relay.example.invalid"
            assert profile.ssh_port == 2223
            self.profile = profile

        def start(self):
            events.append("ssh-new-host")
            return SimpleNamespace(configured=True, process=SimpleNamespace(running=True, identity_ok=True))

    class Supervisor:
        def __init__(self, profile, *a, runtime, tunnel):
            self.runtime, self.tunnel = runtime, tunnel

        def monitor(self):
            events.append("monitor")

    monkeypatch.setattr(gui, "KTRuntime", Runtime)
    monkeypatch.setattr(gui, "SSHTunnel", Tunnel)
    monkeypatch.setattr(gui, "Supervisor", Supervisor)
    monkeypatch.setattr(p, "_no_redirect_opener", opener)
    if response_failure:
        with pytest.raises(p.ProvisioningError):
            value._resume_saved_services()
        assert events == ["setup", "local", "endpoint-proof", "enrollment"]
        assert device.known.read_bytes() == device.old_pin
    else:
        assert value._resume_saved_services() == ENDPOINT
        assert events == ["setup", "local", "endpoint-proof", "enrollment", "ssh-new-host", "monitor", "public"]
        assert load(device.root).ssh_host == "relay.example.invalid"
    assert "KT_MCP_PROVISION_URL" not in e.os.environ
