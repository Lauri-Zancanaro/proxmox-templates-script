#!/usr/bin/env python3
"""Integração local real ISO -> qemu-img -> parser -> state -> senha.

Somente PVE e o guest administrativo são simulados. Não há acesso de rede,
VM, credencial de cliente, /dev ou alteração de permissões do sistema.
"""
from __future__ import annotations

import copy
import importlib.util
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


BASE = load("cloudinit_integration_base", ROOT / "tests/test-truenas-provision.py")
HOST = BASE.MODULE
READER = load("cloudinit_integration_reader", ROOT / "scripts/truenas-cloudinit.py")
ADMIN = load("cloudinit_integration_admin", ROOT / "scripts/truenas-provision-cloudinit-admin.py")
NATIVE = load("cloudinit_integration_native", ROOT / "scripts/truenas-provision-admin.py")


class LocalMediaRunner(BASE.FakeRunner):
    """Mantém qm/pvesm em memória; xorriso/qemu-img são processos reais."""

    def __init__(self, root):
        super().__init__(source=BASE.source_config_with_data())
        self.iso = root / "official-placeholder.iso"
        self.iso.write_bytes(b"official checksum explicitly stubbed; no guest boot")
        self.seed_path = root / "cloudinit.raw"
        self.aux_iso = root / "tools.iso"
        self.ci_volume = "cephfs-lvm:vm-9017-cloudinit"

    def pvesm_path(self, volume):
        self.calls.append(("pvesm_path", volume))
        if volume == "cephfs:iso/TrueNAS-SCALE-25.10.8.iso":
            return str(self.iso)
        if volume == self.ci_volume:
            return str(self.seed_path)
        if volume.startswith("cephfs:iso/truenas-provision-"):
            return str(self.aux_iso)
        raise AssertionError("unexpected volume identifier")

    def qm_set(self, vmid, option, value=None):
        if option == "--ide0" and value == "cephfs-lvm:cloudinit":
            value = self.ci_volume + ",media=cdrom,size=4M"
        elif option == "--ide2" and value and "size=" not in value:
            value += ",size=2286108K"
        elif option == "--ide3" and value and "size=" not in value:
            value += ",size=512K"
        return super().qm_set(vmid, option, value)

    def run(self, args, **kwargs):
        if args[0] in {"qemu-img", "xorriso", "genisoimage"}:
            self.calls.append(("run", list(args)))
            result = subprocess.run(args, capture_output=True, text=True,
                                    timeout=kwargs.get("timeout", 60), check=True)
            return result.stdout.strip()
        return super().run(args, **kwargs)

    def _build_seed_iso(self, data, size=4 * 1024 * 1024):
        subprocess.run(["xorriso", "-as", "mkisofs", "-quiet", "-V", "CIDATA",
                        "-o", str(self.seed_path), str(data)],
                       check=True, capture_output=True)
        with self.seed_path.open("ab") as stream:
            stream.truncate(size)

    def write_seed(self, root, stored_hash=None, *, password_kind="hash"):
        config = self.configs[9017]
        if password_kind == "hash":
            config["cipassword"] = stored_hash
        elif password_kind == "unset":
            config.pop("cipassword", None)
        else:
            raise AssertionError("fixture só grava hash ou unset inicialmente")
        config.update({"ipconfig0": "ip=192.0.2.51/24,gw=192.0.2.1",
                       "nameserver": "192.0.2.53", "searchdomain": "lab.example"})
        data = root / "seed-files"
        data.mkdir()
        (data / "meta-data").write_text("instance-id: 0123456789abcdef0123456789abcdef01234567\n")
        password_line = f"password: {stored_hash}\n" if password_kind == "hash" else ""
        (data / "user-data").write_text(
            "#cloud-config\n"
            f"hostname: {config['name']}\nmanage_etc_hosts: true\n"
            f"fqdn: {config['name']}.lab.example\nuser: truenas_admin\n"
            + password_line
            + "chpasswd:\n  expire: false\n"
            "users:\n  - default\npackage_upgrade: false\n")
        (data / "network-config").write_text(
            "version: 1\nconfig:\n  - type: physical\n    name: eth0\n"
            f"    mac_address: '{HOST._get_mac(config)}'\n"
            "    subnets:\n      - type: static\n        address: '192.0.2.51'\n"
            "        netmask: '255.255.255.0'\n        gateway: '192.0.2.1'\n"
            "  - type: nameserver\n    address:\n      - '192.0.2.53'\n"
            "    search:\n      - 'lab.example'\n")
        self.seed_data = data
        self._build_seed_iso(data)

    def rebuild_seed(self, *, password_kind="unset", password=None, network_ip="192.0.2.51",
                     size=4 * 1024 * 1024):
        """Reconstruir somente a mídia, sem tocar em qm/state, para simular PVE."""
        data = self.seed_data
        config = self.configs[9017]
        if password_kind == "unset":
            password_line = ""
        elif password_kind == "plaintext" and isinstance(password, str) and password:
            password_line = f"password: {password}\n"
        else:
            raise AssertionError("fixture de senha inválido")
        (data / "user-data").write_text(
            "#cloud-config\n"
            f"hostname: {config['name']}\nmanage_etc_hosts: true\n"
            f"fqdn: {config['name']}.lab.example\nuser: truenas_admin\n"
            + password_line
            + "chpasswd:\n  expire: false\n"
            "users:\n  - default\npackage_upgrade: false\n")
        (data / "network-config").write_text(
            "version: 1\nconfig:\n  - type: physical\n    name: eth0\n"
            f"    mac_address: '{HOST._get_mac(config)}'\n"
            f"    subnets:\n      - type: static\n        address: '{network_ip}'\n"
            "        netmask: '255.255.255.0'\n        gateway: '192.0.2.1'\n"
            "  - type: nameserver\n    address:\n      - '192.0.2.53'\n"
            "    search:\n      - 'lab.example'\n")
        # xorriso records source mtimes in the ISO directory records. Changing
        # them keeps the three parsed files identical while forcing a new raw
        # byte hash, without relying on an unverified timestamp-only claim.
        for item in data.iterdir():
            os.utime(item, (1, 1))
        self._build_seed_iso(data, size=size)


@unittest.skipUnless(shutil.which("xorriso") and shutil.which("qemu-img") and READER.yaml,
                     "xorriso, qemu-img e PyYAML necessários")
class RealMediaIntegrationTests(unittest.TestCase):
    def prepare(self, root, *, password_kind="hash"):
        runner = LocalMediaRunner(root)
        work = root / "work"
        with mock.patch.object(HOST, "_ensure_root"), mock.patch.object(HOST, "_check_dependencies"), \
             mock.patch.object(HOST, "verify_official_iso", return_value=HOST.EXPECTED_ISO_SHA256):
            created = HOST._run_create_cloudinit(
                source_vmid=9014, vmid=9017, name="truenas-media-test", bridge="vmbr0",
                storage="cephfs-lvm", iso_volume="cephfs:iso/TrueNAS-SCALE-25.10.8.iso",
                tools_storage="cephfs", work_dir=str(work), runner=runner,
                pve_config_root=str(root / "fake-pve"), apply=True)
            self.assertEqual(created["phase"], "cloudinit_pending")
            password = "test-" + secrets.token_hex(12)
            stored = None
            if password_kind == "hash":
                stored = READER._crypt_with_python(password, "$6$integration$")
                if stored is None:
                    stored = READER._crypt_with_ctypes(password, "$6$integration$")
                if not stored or not stored.startswith("$6$"):
                    self.skipTest("libcrypt SHA512 ausente")
                runner.write_seed(root, stored)
            else:
                password = None
                runner.write_seed(root, password_kind="unset")
            result = HOST._run_prepare_cloudinit(str(work / "state.json"), apply=True, runner=runner)
        self.assertEqual(result["phase"], "tools_attached")
        return runner, work, password, stored

    def test_real_iso_export_parser_freeze_and_password_channel(self):
        with tempfile.TemporaryDirectory(prefix="tn-ci-integration-") as directory:
            root = Path(directory)
            runner, work, password, stored = self.prepare(root)
            state_path = work / "state.json"
            state = HOST.read_state(state_path)
            self.assertEqual(state["cloudinit"]["volume"], runner.ci_volume)
            self.assertEqual(state["request"]["hostname"], "truenas-media-test")
            self.assertEqual(state["request"]["validation"], {"tcp_host": "192.0.2.53", "tcp_port": 53})
            self.assertEqual(state["manifest"]["hostname"], "truenas-media-test")
            self.assertEqual(state["target"]["data_serial"], "MANUS-TN-DATA-9017")
            for path in work.rglob("*"):
                if path.is_file():
                    self.assertNotIn(password.encode(), path.read_bytes())
                    self.assertNotIn(stored.encode(), path.read_bytes())
            self.assertNotIn(password.encode(), runner.aux_iso.read_bytes())
            self.assertNotIn(stored.encode(), runner.aux_iso.read_bytes())
            self.assertFalse(list(work.glob(".cloudinit-media-*")))
            before = len(runner.calls)
            seed = HOST.read_cloudinit_seed(state_path, runner=runner)
            self.assertTrue(READER.verify_password(password, seed["password"]))
            self.assertEqual(seed["media_validation"], "byte_exact")
            self.assertEqual(seed["frozen_media_sha256"], state["cloudinit"]["media_sha256"])
            self.assertNotIn(("run", ["qm", "cloudinit", "update", "9017"]), runner.calls[before:])
            self.assertEqual(sum(call[0] == "run" and call[1][:2] == ["qm", "clone"]
                                 for call in runner.calls), 1)
            self.assertFalse(any(call[0] == "run" and call[1][:2] == ["qm", "start"] for call in runner.calls))
            with mock.patch.object(ADMIN, "modules", return_value=(HOST, NATIVE, READER)):
                stream = ADMIN.PasswordSource(seed, cloud=READER, native=NATIVE,
                                              prompt=lambda _: password)
                self.assertEqual(NATIVE.read_password_stdin(stream), password)
            self.assertNotIn(stored, repr(stream))

            # Fixture de uma fase posterior: só exercita o preflight, sem
            # executar nem simular sucesso de identidade/rede em TrueNAS.
            admin_config = dict(runner.configs[9017])
            admin_config.pop("ide2")
            admin_config["boot"] = "order=scsi0"
            admin_state = copy.deepcopy(state)
            admin_state["phase"] = "network_applied"
            admin_state["target"]["config"] = HOST._redact_config(admin_config)
            runner.statuses[9017] = "status: running"
            self.assertNotEqual(admin_config["cipassword"], admin_state["target"]["config"]["cipassword"])
            preflight = NATIVE.validate_admin_preflight(admin_state, admin_config, runner)
            self.assertTrue(preflight["checks"]["qm_config_exact"])
            admin_config["cipassword"] = "changed-after-freeze"
            with self.assertRaises(NATIVE.StateError):
                NATIVE.validate_admin_preflight(admin_state, admin_config, runner)

    def test_unset_rebuilt_iso_accepts_semantic_match_and_rejects_credential_request_or_size_drift(self):
        with tempfile.TemporaryDirectory(prefix="tn-ci-unset-") as directory:
            root = Path(directory)
            runner, work, _, _ = self.prepare(root, password_kind="unset")
            state_path = work / "state.json"
            frozen_state_bytes = state_path.read_bytes()
            frozen = HOST.read_state(state_path)
            frozen_hash = frozen["cloudinit"]["media_sha256"]

            runner.rebuild_seed()
            rebuilt_hash = HOST.sha256_file(runner.seed_path)
            self.assertNotEqual(rebuilt_hash, frozen_hash)
            before = len(runner.calls)
            seed = HOST.read_cloudinit_seed(state_path, runner=runner)
            self.assertEqual(seed["password_kind"], "unset")
            self.assertIsNone(seed["password"])
            self.assertEqual(seed["media_validation"], "credential_free_semantic_match")
            self.assertEqual(seed["frozen_media_sha256"], frozen_hash)
            self.assertEqual(state_path.read_bytes(), frozen_state_bytes)
            self.assertFalse(
                any(
                    call[0] == "run" and call[1][:3] == ["qm", "cloudinit", "update"]
                    for call in runner.calls[before:]
                )
            )

            for label, kwargs in (
                ("password_introduced", {"password_kind": "plaintext", "password": "not-written-to-state"}),
                ("request_changed", {"network_ip": "192.0.2.52"}),
                ("wrong_size", {"size": 8 * 1024 * 1024}),
            ):
                with self.subTest(mutation=label):
                    runner.rebuild_seed(**kwargs)
                    before = len(runner.calls)
                    with self.assertRaises(HOST.StateError) as raised:
                        HOST.read_cloudinit_seed(state_path, runner=runner)
                    self.assertNotIn("not-written-to-state", str(raised.exception))
                    self.assertEqual(state_path.read_bytes(), frozen_state_bytes)
                    self.assertFalse(
                        any(
                            call[0] == "run" and call[1][:3] == ["qm", "cloudinit", "update"]
                            for call in runner.calls[before:]
                        )
                    )

    def test_real_media_tamper_is_refused_without_regeneration(self):
        with tempfile.TemporaryDirectory(prefix="tn-ci-integration-") as directory:
            runner, work, _, stored = self.prepare(Path(directory))
            with runner.seed_path.open("r+b") as stream:
                stream.seek(-1, 2)
                stream.write(b"X")
            before = len(runner.calls)
            with self.assertRaises(HOST.StateError) as raised:
                HOST.read_cloudinit_seed(work / "state.json", runner=runner)
            self.assertNotIn(stored, str(raised.exception))
            self.assertNotIn(("run", ["qm", "cloudinit", "update", "9017"]), runner.calls[before:])
            self.assertFalse(list(work.glob(".cloudinit-media-*")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
