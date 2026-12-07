#!/usr/bin/env python3
"""Testes locais do provisionador TrueNAS; nenhum teste acessa PVE real."""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "truenas-provision-clone.py"
SPEC = importlib.util.spec_from_file_location("truenas_provision_clone", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)


REQUEST = {
    "source_vmid": 9014,
    "vmid": 9017,
    "hostname": "truenas-provision-test-9017",
    "domain": "local",
    "ipv4": "192.0.2.50/24",
    "gateway": "192.0.2.1",
    "dns": ["192.0.2.53"],
    "validation": {"tcp_host": "192.0.2.53", "tcp_port": 53},
}


def request(**changes):
    value = json.loads(json.dumps(REQUEST))
    value.update(changes)
    return value


def source_config():
    return {
        "name": "truenas-ce-2510-install",
        "template": "1",
        "bios": "ovmf",
        "machine": "q35",
        "boot": "order=scsi0",
        "scsi0": "cephfs-lvm:vm-9014-disk-0,discard=on,size=32G,serial=MANUS-TN-9014",
        "efidisk0": "cephfs-lvm:vm-9014-disk-0,efitype=4m,pre-enrolled-keys=0",
        "net0": "virtio=02:aa:bb:cc:dd:ee,bridge=vmbr1,firewall=1,link_down=1",
        "onboot": "0",
        "agent": "enabled=0",
        "serial0": "socket",
        "smbios1": "uuid=11111111-2222-3333-4444-555555555555",
    }


def source_config_with_data():
    config = source_config()
    config["scsi1"] = "cephfs-lvm:vm-9014-disk-1,discard=on,size=32G,serial=MANUS-TN-DATA-9014"
    return config


def qm_text(config, status="stopped"):
    lines = [f"{key}: {value}" for key, value in config.items()]
    return "status: " + status + "\n" + "\n".join(lines)


def console_target_config(*, official_iso=False):
    config = source_config()
    config.pop("template")
    config.update(
        {
            "name": "truenas-provision-test-9017",
            "scsi0": config["scsi0"].replace("vm-9014", "vm-9017").replace("MANUS-TN-9014", "MANUS-TN-9017"),
            "efidisk0": config["efidisk0"].replace("vm-9014", "vm-9017"),
            "smbios1": "uuid=22222222-3333-4444-5555-666666666666",
            "net0": "virtio=02:11:22:33:44:55,bridge=vmbr0,firewall=1,link_down=1",
            "boot": "order=ide2" if official_iso else "order=scsi0",
            "ide3": "cephfs:iso/tools.iso,media=cdrom",
        }
    )
    if official_iso:
        config["ide2"] = "cephfs:iso/TrueNAS-SCALE-25.10.8.iso,media=cdrom"
    return config


def console_state(config, *, phase, tools_sha256):
    manifest = MODULE.materialize_manifest(
        MODULE.normalize_request(REQUEST),
        "22222222-3333-4444-5555-666666666666",
        "02:11:22:33:44:55",
    )
    return {
        "schema": "truenas-provision-clone/v1",
        "phase": phase,
        "source_vmid": 9014,
        "vmid": 9017,
        "bridge": "vmbr0",
        "iso_volume": "cephfs:iso/TrueNAS-SCALE-25.10.8.iso",
        "manifest": manifest,
        "manifest_sha256": MODULE.manifest_digest(manifest),
        "tools_iso": {"volume": "cephfs:iso/tools.iso", "sha256": tools_sha256},
        "target": {
            "vmid": 9017,
            "name": config["name"],
            "uuid": "22222222-3333-4444-5555-666666666666",
            "mac": "02:11:22:33:44:55",
            "serial": "MANUS-TN-9017",
            "config": config,
        },
        "output": {},
    }


def console_fixture(root, *, phase, official_iso=False):
    work = root / "work"
    work.mkdir()
    official = root / "official.iso"
    official.write_bytes(b"official placeholder")
    tools = root / "tools.iso"
    tools.write_bytes(b"tools placeholder")
    fake = FakeRunner()
    fake.iso = official
    fake.aux_iso = tools
    config = console_target_config(official_iso=official_iso)
    fake.configs[9017] = config
    fake.statuses[9017] = "status: running"
    state_path = work / "state.json"
    MODULE.atomic_write_json(
        state_path,
        console_state(config, phase=phase, tools_sha256=MODULE.sha256_file(tools)),
    )
    return work, state_path, fake, config


def media_attachment_fixture():
    config = console_target_config(official_iso=False)
    config.pop("ide3")
    state = console_state(config, phase="cloned", tools_sha256="b" * 64)
    attached = dict(config)
    attached.update(
        {
            "ide2": "cephfs:iso/TrueNAS-SCALE-25.10.8.iso,media=cdrom",
            "ide3": "cephfs:iso/tools.iso,media=cdrom",
            "boot": "order=scsi0;ide3;ide2",
        }
    )
    return state, attached


def framed_guest_result(result, rc_marker):
    return (
        "MANUS_BOOTSTRAP_BEGIN\n"
        + json.dumps(result)
        + "\nMANUS_BOOTSTRAP_END\n"
        + rc_marker
        + "0"
    )


class FakeRunner:
    def __init__(self, *, fail_clone=False, fail_qm_set=False, source=None):
        self.calls = []
        self.fail_clone = fail_clone
        self.fail_qm_set = fail_qm_set
        self.configs = {9014: source or source_config()}
        self.statuses = {9014: "status: stopped"}
        self.iso = None
        self.aux_iso = None
        self.after_media = None

    def qm_status(self, vmid):
        self.calls.append(("qm_status", vmid))
        return self.statuses.get(vmid, "status: stopped")

    def qm_config(self, vmid):
        self.calls.append(("qm_config", vmid))
        return "\n".join(f"{key}: {value}" for key, value in self.configs[vmid].items())

    def pvesm_path(self, volume):
        self.calls.append(("pvesm_path", volume))
        if volume == "cephfs:iso/TrueNAS-SCALE-25.10.8.iso":
            return str(self.iso)
        if self.aux_iso is None:
            self.aux_iso = (self.iso.parent / "tools.iso") if self.iso else Path("tools.iso")
        return str(self.aux_iso)

    def run(self, args, **kwargs):
        self.calls.append(("run", list(args)))
        if args[:2] == ["qm", "clone"] and self.fail_clone:
            raise MODULE.CommandError("clone falhou")
        if args[:2] == ["qm", "clone"]:
            source_vmid, target_vmid = int(args[2]), int(args[3])
            clone = dict(self.configs[source_vmid])
            clone.pop("template", None)
            clone["smbios1"] = "uuid=cd35e3ae-fa6e-479c-bcfc-fe46a44c39aa"
            clone["net0"] = clone["net0"].replace("02:aa:bb:cc:dd:ee", "02:ab:cd:ef:12:34")
            for key in ("scsi0", "scsi1", "efidisk0"):
                if key in clone:
                    clone[key] = clone[key].replace(f"vm-{source_vmid}", f"vm-{target_vmid}")
            if "--name" in args:
                clone["name"] = args[args.index("--name") + 1]
            self.configs[target_vmid] = clone
            self.statuses[target_vmid] = "status: stopped"
        if args[:2] == ["qm", "set"]:
            vmid = int(args[2])
            pairs = [(args[index], args[index + 1]) for index in range(3, len(args), 2)]
            media_keys = [option[2:] for option, _ in pairs if option in {"--ide2", "--ide3"}]
            previous_boot = self.configs[vmid].get("boot")
            for option, value in pairs:
                self.qm_set(vmid, option, value)
            if media_keys and previous_boot and previous_boot.startswith("order="):
                previous_devices = previous_boot[6:].split(";")
                appended = [key for key in reversed(media_keys) if key not in previous_devices]
                # PVE derives the transient order from the boot value read
                # before the command and can ignore --boot in that same call.
                self.configs[vmid]["boot"] = "order=" + ";".join(previous_devices + appended)
                if self.after_media is not None:
                    self.after_media(vmid)
        if args and args[0] in {"xorriso", "genisoimage"}:
            output = Path(args[args.index("-o") + 1])
            output.write_bytes(b"mock iso")
        return ""

    def qm_set(self, vmid, option, value=None):
        self.calls.append(("qm_set", vmid, option, value))
        if self.fail_qm_set:
            raise MODULE.CommandError("primeiro qm set falhou")
        key = option[2:] if option.startswith("--") else option
        if key == "delete":
            self.configs[vmid].pop(str(value), None)
        elif value is None:
            self.configs[vmid].pop(key, None)
        else:
            if key == "ide0" and value.endswith(":cloudinit"):
                storage = value.rsplit(":", 1)[0]
                suffix = ",media=cdrom" if getattr(self, "omit_cloudinit_size", False) else ",media=cdrom,size=4M"
                value = f"{storage}:vm-{vmid}-cloudinit{suffix}"
            self.configs[vmid][key] = value
            if key in {"ide2", "ide3"}:
                boot = self.configs[vmid].get("boot", "order=scsi0")
                if boot.startswith("order=") and key not in boot[6:].split(";"):
                    self.configs[vmid]["boot"] = boot + ";" + key


class CloudInitFakeRunner(FakeRunner):
    """Runner PVE mínimo: qemu-img e seed são totalmente injetáveis."""

    def __init__(self, *, source=None):
        super().__init__(source=source)
        self.omit_cloudinit_size = False
        self.cloudinit_source = "/dev/fake-cloudinit-drive"
        self.aux_path = None
        self.qemu_info = {"format": "raw", "virtual-size": 4 * 1024 * 1024}
        self.seed_bytes = b"CIDATA-RAW-MOCK"

    def pvesm_path(self, volume):
        self.calls.append(("pvesm_path", volume))
        if volume == "cephfs:iso/TrueNAS-SCALE-25.10.8.iso":
            return str(self.iso)
        if volume in {"cephfs-lvm:cloudinit", "cephfs-lvm:vm-9017-cloudinit"}:
            return self.cloudinit_source
        if self.aux_path is None:
            self.aux_path = self.iso.parent / "tools-cloudinit.iso"
        return str(self.aux_path)

    def run(self, args, **kwargs):
        if args[:3] == ["qemu-img", "info", "--output=json"]:
            self.calls.append(("run", list(args)))
            return json.dumps(self.qemu_info)
        if args[:2] == ["qemu-img", "convert"] and "-O" in args:
            self.calls.append(("run", list(args)))
            Path(args[-1]).write_bytes(self.seed_bytes)
            return ""
        return super().run(args, **kwargs)


def cloudinit_request(hostname="ci-9017"):
    return {
        "source_vmid": 9014,
        "vmid": 9017,
        "hostname": hostname,
        "domain": "local",
        "ipv4": "192.0.2.51/24",
        "gateway": "192.0.2.1",
        "dns": ["192.0.2.53"],
        "validation": {"tcp_host": "192.0.2.53", "tcp_port": 53},
    }


class ContractTests(unittest.TestCase):
    def test_cloudinit_target_name_is_idempotent_lowercase_and_bounded_after_prefix(self):
        self.assertEqual(MODULE.target_name("cliente01"), "truenas-cliente01")
        self.assertEqual(MODULE.target_name("TrUeNaS-Cliente01"), "truenas-cliente01")
        with self.assertRaises(MODULE.ProvisionError):
            MODULE._validate_cloudinit_name("a" * 56)

    def test_request_has_only_host_fields_and_materializes_full_manifest(self):
        normalized = MODULE.normalize_request(REQUEST)
        self.assertEqual(set(normalized), MODULE.MANIFEST_KEYS)
        self.assertEqual(normalized["product_uuid"], MODULE.PLACEHOLDER_UUID)
        self.assertEqual(normalized["mac"], MODULE.PLACEHOLDER_MAC)
        self.assertEqual(normalized["bootdisk_serial"], "MANUS-TN-9017")
        materialized = MODULE.materialize_manifest(
            normalized, "22222222-3333-4444-5555-666666666666", "02:11:22:33:44:55"
        )
        self.assertEqual(materialized["product_uuid"], "22222222-3333-4444-5555-666666666666")
        self.assertEqual(MODULE.manifest_digest(materialized), MODULE.manifest_digest(materialized))

    def test_request_unknown_duplicate_and_invalid_network_values_rejected(self):
        with self.assertRaises(MODULE.ProvisionError):
            MODULE.normalize_request(request(extra=True))
        with self.assertRaises(MODULE.ProvisionError):
            MODULE.normalize_request(request(vmid=True))
        with self.assertRaises(MODULE.ProvisionError):
            MODULE.normalize_request(request(gateway="172.16.47.1"))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "request.json"
            path.write_text('{"source_vmid":9014,"source_vmid":9015}', encoding="utf-8")
            with self.assertRaises(MODULE.ProvisionError):
                MODULE.load_request(path)

    def test_full_manifest_uuid_mac_serial_guards_are_delegated(self):
        normalized = MODULE.normalize_request(REQUEST)
        with self.assertRaises(Exception):
            MODULE.materialize_manifest(normalized, "not-a-uuid", "02:11:22:33:44:55")
        with self.assertRaises(Exception):
            MODULE.materialize_manifest(normalized, "22222222-3333-4444-5555-666666666666", "01:11:22:33:44:55")


class PureGuardTests(unittest.TestCase):
    def test_source_and_target_config_guards(self):
        source = source_config()
        MODULE.validate_source_config(source, 9014)
        target = dict(source)
        target.pop("template")
        target["name"] = "truenas-truenas-provision-test-9017"
        target["scsi0"] = target["scsi0"].replace("vm-9014", "vm-9017").replace(
            "MANUS-TN-9014", "MANUS-TN-9017"
        )
        MODULE.validate_only_serial_changed(source["scsi0"], target["scsi0"], "MANUS-TN-9017")
        with self.assertRaises(MODULE.RefusalError):
            bad = target["scsi0"] + ",cache=writeback"
            MODULE.validate_only_serial_changed(source["scsi0"], bad, "MANUS-TN-9017")
        with self.assertRaises(MODULE.RefusalError):
            MODULE.validate_source_config({**source, "scsi1": source["scsi0"]}, 9014)

    def test_optional_data_disk_requires_exact_serial_size_and_target_fingerprint(self):
        source = source_config_with_data()
        MODULE.validate_source_config(source, 9014)

        target = dict(source)
        target.pop("template")
        target.update(
            {
                "name": "truenas-truenas-provision-test-9017",
                "scsi0": target["scsi0"].replace("vm-9014", "vm-9017").replace(
                    "MANUS-TN-9014", "MANUS-TN-9017"
                ),
                "scsi1": target["scsi1"].replace("vm-9014", "vm-9017").replace(
                    "MANUS-TN-DATA-9014", "MANUS-TN-DATA-9017"
                ),
            }
        )
        MODULE.validate_target_config(
            target,
            vmid=9017,
            name=target["name"],
            data_serial="MANUS-TN-DATA-9017",
        )
        self.assertEqual(MODULE._get_disk_serial(target, "scsi1"), "MANUS-TN-DATA-9017")

        for mutation in (
            {"scsi1": target["scsi1"].replace("MANUS-TN-DATA-9017", "MANUS-TN-DATA-9018")},
            {"scsi1": target["scsi1"].replace("size=32G", "size=31G")},
            {"scsi1": target["scsi1"].replace("MANUS-TN-DATA-9017", "MANUS-TN-9017")},
        ):
            invalid = dict(target)
            invalid.update(mutation)
            with self.assertRaises(MODULE.StateError):
                MODULE.validate_target_config(
                    invalid,
                    vmid=9017,
                    name=target["name"],
                    data_serial="MANUS-TN-DATA-9017",
                )

    def test_media_attachment_guard_rejects_unexpected_topology_mutations(self):
        state, attached = media_attachment_fixture()
        mutations = {
            "wrong_iso": lambda value: value.update(
                ide2="cephfs:iso/wrong.iso,media=cdrom"
            ),
            "changed_uuid": lambda value: value.update(
                smbios1="uuid=33333333-4444-5555-6666-777777777777"
            ),
            "extra_disk": lambda value: value.update(scsi1=value["scsi0"]),
            "changed_nic": lambda value: value.update(
                net0="virtio=02:99:88:77:66:55,bridge=vmbr0,firewall=1,link_down=1"
            ),
            "boot_net0": lambda value: value.update(boot="order=scsi0;ide3;ide2;net0"),
            "extra_cd": lambda value: value.update(
                ide4="cephfs:iso/extra.iso,media=cdrom"
            ),
            "enabled_agent": lambda value: value.update(agent="enabled=1"),
        }
        for name, mutate in mutations.items():
            with self.subTest(mutation=name):
                candidate = dict(attached)
                mutate(candidate)
                with self.assertRaises(MODULE.StateError):
                    MODULE.validate_media_attachment(state, candidate)

    def test_source_requires_template_ovmf_and_q35(self):
        source = source_config()
        for field, value in (("template", "0"), ("bios", "seabios"), ("machine", "i440fx")):
            invalid = dict(source)
            invalid[field] = value
            with self.assertRaises(MODULE.RefusalError):
                MODULE.validate_source_config(invalid, 9014)

    def test_target_accepts_real_qm_agent_disabled_syntax_but_not_enabled(self):
        target = dict(source_config())
        target.pop("template")
        target["name"] = "truenas-truenas-provision-test-9017"
        target["scsi0"] = target["scsi0"].replace("vm-9014", "vm-9017").replace(
            "MANUS-TN-9014", "MANUS-TN-9017"
        )
        MODULE.validate_target_config(target, vmid=9017, name=target["name"])
        target["agent"] = "enabled=0,fstrim_cloned_disks=1"
        MODULE.validate_target_config(target, vmid=9017, name=target["name"])
        target["agent"] = "enabled=1"
        with self.assertRaises(MODULE.StateError):
            MODULE.validate_target_config(target, vmid=9017, name=target["name"])

    def test_cloudinit_drive_accepts_missing_size_but_rejects_wrong_or_extra_options(self):
        canonical = "cephfs-lvm:vm-9017-cloudinit"
        self.assertEqual(
            MODULE._validate_cloudinit_drive(
                canonical + ",media=cdrom",
                vmid=9017,
                storage="cephfs-lvm",
                expected_volume=canonical,
            ),
            canonical,
        )
        self.assertEqual(
            MODULE._validate_cloudinit_drive(
                canonical + ",media=cdrom,size=4M",
                vmid=9017,
                storage="cephfs-lvm",
                expected_volume=canonical,
            ),
            canonical,
        )
        for value in (
            canonical + ",media=cdrom,size=16M",
            canonical + ",media=cdrom,cache=none",
            canonical + ",size=4M",
        ):
            with self.subTest(value=value), self.assertRaises(MODULE.StateError):
                MODULE._validate_cloudinit_drive(
                    value,
                    vmid=9017,
                    storage="cephfs-lvm",
                    expected_volume=canonical,
                )

    def test_guest_commands_use_matching_audit_and_noncolliding_network_markers(self):
        offline = MODULE._offline_command(9017)
        audit = "/run/tn-offline-9017.json"
        self.assertIn(f"rm -f -- {audit}", offline)
        self.assertIn("--audit /run/tn-offline.json", offline)
        self.assertIn(f"cat {audit}", offline)
        self.assertNotIn(f"--audit {audit}", offline)
        network = MODULE._network_command(9017, "apply")
        self.assertIn("MANUS_NETWORK_RC=%s", network)
        self.assertNotIn("MANUS_GUEST_RC_", network)

    def test_console_handshake_is_sent_on_serial_after_qmp_redirect(self):
        serials = []
        qmps = []

        class FakeSerial:
            def __init__(self, vmid, socket_dir):
                self.sent = []
                self.collected = []
                serials.append(self)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return None

            def send(self, text):
                self.sent.append(text)

            def collect_until(self, markers, timeout, limit=256 * 1024):
                self.collected.append(list(markers))
                marker = markers[0]
                return marker if marker.startswith("MANUS_CONSOLE_READY_") else marker + "0"

        class FakeQMP:
            def __init__(self, vmid, socket_dir):
                self.typed = []
                qmps.append(self)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return None

            def type_text(self, text):
                self.typed.append(text)

        with mock.patch.object(MODULE, "SerialConsole", FakeSerial), mock.patch.object(
            MODULE, "QMPClient", FakeQMP
        ), mock.patch.object(MODULE.secrets, "token_hex", return_value="1234567890abcdef"), mock.patch.object(
            MODULE.time, "sleep"
        ):
            output = MODULE._console_run(9017, "printf ok", timeout=2, console_ready=True)
        self.assertEqual(output, "MANUS_GUEST_RC_1234567890abcdef=0")
        self.assertEqual(len(qmps[0].typed), 1)
        self.assertEqual(len(serials[0].sent), 2)
        handshake = serials[0].sent[0]
        self.assertTrue(handshake.startswith("stty -echo; printf %s%s"))
        self.assertIn("'MANUS_CONSOLE_' 'READY_1234567890abcdef'", handshake)
        self.assertNotIn("MANUS_CONSOLE_READY_1234567890abcdef", handshake)

    def test_existing_serial_root_shell_never_types_on_vga(self):
        serial = mock.MagicMock()
        serial.__enter__.return_value = serial
        serial.collect_until.side_effect = ["ready", "MANUS_GUEST_RC_1234567890abcdef=0\n"]
        with mock.patch.object(MODULE, "SerialConsole", return_value=serial), mock.patch.object(
            MODULE, "QMPClient", side_effect=AssertionError("VGA must not be used")
        ), mock.patch.object(MODULE.secrets, "token_hex", return_value="1234567890abcdef"):
            output = MODULE._console_run(9017, "true", timeout=2, console_ready=True, serial_shell=True)
        self.assertIn("=0\n", output)
        self.assertEqual(serial.send.call_count, 2)

    def test_serial_completion_waits_for_entire_return_code_line(self):
        serial = MODULE.SerialConsole(9017)
        serial.sock = mock.MagicMock()
        serial.sock.recv.side_effect = [b"MANUS_GUEST_RC_nonce=", b"0\n"]
        output = serial.collect_until(["MANUS_GUEST_RC_nonce="], timeout=2)
        self.assertEqual(output, "MANUS_GUEST_RC_nonce=0\n")
        self.assertEqual(serial.sock.recv.call_count, 2)

    def test_process_lock_refuses_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            real = root / "real.lock"
            real.write_text("", encoding="ascii")
            link = root / ".lock"
            link.symlink_to(real)
            with self.assertRaises(MODULE.RefusalError):
                with MODULE.ProcessLock(link):
                    pass

    def test_target_id_free_checks_qemu_and_lxc_paths_without_cluster_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "nodes/a/qemu-server").mkdir(parents=True)
            (root / "nodes/a/lxc").mkdir(parents=True)
            MODULE.ensure_target_free(9017, root)
            (root / "nodes/a/lxc/9017.conf").write_text("", encoding="utf-8")
            with self.assertRaises(MODULE.RefusalError):
                MODULE.ensure_target_free(9017, root)

    def test_parse_markers_rejects_duplicate_wrong_order_and_bad_json(self):
        good = "noise\nMANUS_BOOTSTRAP_BEGIN\n{\"mode\":\"verify\",\"result\":\"verify_ok\"}\nMANUS_BOOTSTRAP_END\nMANUS_GUEST_RC_abc=0"
        result, rc = MODULE.parse_framed_guest_result(good, "MANUS_GUEST_RC_abc=")
        self.assertEqual(result["result"], "verify_ok")
        self.assertEqual(rc, 0)
        with self.assertRaises(MODULE.GuestOutputError):
            MODULE.parse_marked_json("MANUS_BOOTSTRAP_END {} MANUS_BOOTSTRAP_BEGIN")
        with self.assertRaises(MODULE.GuestOutputError):
            MODULE.parse_marked_json("MANUS_BOOTSTRAP_BEGIN {} MANUS_BOOTSTRAP_END MANUS_BOOTSTRAP_END")
        with self.assertRaises(MODULE.GuestOutputError):
            MODULE.parse_marked_json("MANUS_BOOTSTRAP_BEGIN NaN MANUS_BOOTSTRAP_END")

    def test_phase_guard_rejects_offline_after_identity_prepared(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            config = source_config()
            config.pop("template")
            config.update(
                {
                    "name": "truenas-truenas-provision-test-9017",
                    "scsi0": config["scsi0"].replace("vm-9014", "vm-9017").replace("MANUS-TN-9014", "MANUS-TN-9017"),
                    "smbios1": "uuid=22222222-3333-4444-5555-666666666666",
                    "net0": "virtio=02:11:22:33:44:55,bridge=vmbr0,firewall=1,link_down=1",
                    "boot": "order=scsi0",
                }
            )
            state = {
                "schema": "truenas-provision-clone/v1",
                "phase": "identity_prepared",
                "vmid": 9017,
                "source_vmid": 9014,
                "bridge": "vmbr0",
                "iso_volume": "cephfs:iso/TrueNAS-SCALE-25.10.8.iso",
                "target": {
                    "vmid": 9017,
                    "name": config["name"],
                    "uuid": "22222222-3333-4444-5555-666666666666",
                    "mac": "02:11:22:33:44:55",
                    "serial": "MANUS-TN-9017",
                    "config": config,
                },
            }
            path = work / "state.json"
            MODULE.atomic_write_json(path, state)
            fake = FakeRunner()
            fake.configs[9017] = config
            with mock.patch.object(MODULE, "_ensure_root"):
                with self.assertRaises(MODULE.StateError):
                    MODULE.run_offline(str(path), apply=True, console_ready=True, runner=fake)
            self.assertFalse(any(call[0] == "qm_set" for call in fake.calls))

    def test_state_identity_mismatch_is_refused_before_mutation(self):
        config = source_config()
        config.pop("template")
        config.update(
            {
                "name": "truenas-provision-test-9017",
                "scsi0": config["scsi0"].replace("vm-9014", "vm-9017").replace("MANUS-TN-9014", "MANUS-TN-9017"),
                "smbios1": "uuid=22222222-3333-4444-5555-666666666666",
                "net0": "virtio=02:11:22:33:44:55,bridge=vmbr0,firewall=1,link_down=1",
            }
        )
        state = {
            "schema": "truenas-provision-clone/v1",
            "phase": "identity_prepared",
            "vmid": 9017,
            "bridge": "vmbr0",
            "target": {
                "vmid": 9017,
                "name": config["name"],
                "uuid": "33333333-4444-5555-6666-777777777777",
                "mac": "02:11:22:33:44:55",
                "serial": "MANUS-TN-9017",
                "config": config,
            },
        }
        with self.assertRaises(MODULE.StateError):
            MODULE.validate_owned_state(state, config)


class DryRunAndStateTests(unittest.TestCase):
    def test_plan_calls_no_external_commands_and_emits_deterministic_plan(self):
        with tempfile.TemporaryDirectory() as directory:
            request_path = Path(directory) / "request.json"
            request_path.write_text(json.dumps(REQUEST), encoding="utf-8")
            with mock.patch.object(MODULE.subprocess, "run", side_effect=AssertionError("external command")):
                rc = MODULE.main(
                    [
                        "plan",
                        "--request",
                        str(request_path),
                        "--bridge",
                        "vmbr0",
                        "--storage",
                        "cephfs-lvm",
                        "--iso-volume",
                        "cephfs:iso/TrueNAS-SCALE-25.10.8.iso",
                        "--tools-storage",
                        "cephfs",
                        "--work-dir",
                        str(Path(directory) / "work"),
                    ]
                )
            self.assertEqual(rc, 0)

    def test_apply_network_requires_cli_apply_flag_before_calling_runner(self):
        with mock.patch.object(MODULE, "run_network") as run_network, mock.patch.object(MODULE, "_emit"):
            rc = MODULE.main(["apply-network", "--state", "/tmp/does-not-matter.json", "--console-ready"])
        self.assertEqual(rc, 1)
        run_network.assert_not_called()

    def test_offline_success_shuts_down_removes_official_iso_atomically_and_records_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work, state_path, runner, config = console_fixture(
                root, phase="tools_attached", official_iso=True
            )
            report = work / "offline-report.json"
            output = framed_guest_result(
                {"result": "success", "status": "ok"}, "MANUS_OFFLINE_RC_"
            )
            original_run = runner.run

            def shutdown_and_run(args, **kwargs):
                if list(args[:2]) == ["qm", "shutdown"]:
                    runner.statuses[9017] = "status: stopped"
                return original_run(args, **kwargs)

            with mock.patch.object(MODULE, "_ensure_root"), mock.patch.object(
                MODULE, "_console_run", return_value=output
            ) as console, mock.patch.object(
                runner, "run", side_effect=shutdown_and_run
            ):
                result = MODULE.run_offline(
                    str(state_path),
                    apply=True,
                    console_ready=True,
                    report_path=str(report),
                    serial_shell=True,
                    runner=runner,
                )

            self.assertEqual(result["result"], "offline_success")
            self.assertEqual(result["phase"], "identity_prepared")
            self.assertEqual(console.call_args.kwargs["serial_shell"], True)
            self.assertIn(
                ("run", ["qm", "shutdown", "9017", "--timeout", "120"]),
                runner.calls,
            )
            self.assertIn(
                (
                    "run",
                    ["qm", "set", "9017", "--delete", "ide2", "--boot", "order=scsi0"],
                ),
                runner.calls,
            )
            self.assertEqual(runner.statuses[9017], "status: stopped")
            self.assertEqual(json.loads(report.read_text(encoding="utf-8"))["result"], "success")
            self.assertEqual(Path(result["raw_output"]).read_text(encoding="utf-8"), output)
            saved = MODULE.read_state(state_path)
            self.assertEqual(saved["phase"], "identity_prepared")
            self.assertEqual(saved["output"]["offline_report"], str(report))
            self.assertTrue(Path(saved["output"]["offline_raw"]).is_file())
            self.assertNotIn("ide2", runner.configs[9017])
            self.assertEqual(runner.configs[9017]["boot"], "order=scsi0")

    def test_network_verify_success_records_report_raw_and_forwards_serial_shell(self):
        with tempfile.TemporaryDirectory() as directory:
            work, state_path, runner, config = console_fixture(
                Path(directory), phase="identity_prepared"
            )
            digest = MODULE.read_state(state_path)["manifest_sha256"]
            before = dict(config)
            report = work / "network-verify-report.json"
            output = framed_guest_result(
                {"result": "verify_ok", "status": "ok", "manifestsha": digest},
                "MANUS_NETWORK_RC=",
            )
            with mock.patch.object(MODULE, "_ensure_root"), mock.patch.object(
                MODULE, "_console_run", return_value=output
            ) as console:
                result = MODULE.run_network(
                    str(state_path),
                    mode="verify",
                    console_ready=True,
                    report_path=str(report),
                    serial_shell=True,
                    runner=runner,
                )

            self.assertEqual(result["result"], "network_verified")
            self.assertEqual(result["phase"], "identity_prepared")
            self.assertEqual(console.call_args.kwargs["serial_shell"], True)
            self.assertEqual(console.call_args.args[1], MODULE._network_command(9017, "verify"))
            self.assertEqual(runner.configs[9017], before)
            self.assertFalse(any(call[0] == "qm_set" for call in runner.calls))
            self.assertEqual(json.loads(report.read_text(encoding="utf-8"))["result"], "verify_ok")
            self.assertEqual(Path(result["raw_output"]).read_text(encoding="utf-8"), output)
            saved = MODULE.read_state(state_path)
            self.assertEqual(saved["phase"], "identity_prepared")
            self.assertTrue(Path(saved["output"]["network_raw"]).is_file())

    def test_network_verify_manifest_mismatch_refuses_without_nic_or_phase_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            work, state_path, runner, config = console_fixture(
                Path(directory), phase="identity_prepared"
            )
            before = dict(config)
            output = framed_guest_result(
                {"result": "verify_ok", "status": "ok", "manifestsha": "b" * 64},
                "MANUS_NETWORK_RC=",
            )
            with mock.patch.object(MODULE, "_ensure_root"), mock.patch.object(
                MODULE, "_console_run", return_value=output
            ), mock.patch.object(MODULE, "_network_failure_disable") as disable:
                with self.assertRaises(MODULE.GuestOutputError):
                    MODULE.run_network(
                        str(state_path),
                        mode="verify",
                        console_ready=True,
                        serial_shell=True,
                        runner=runner,
                    )

            self.assertEqual(runner.configs[9017], before)
            self.assertFalse(any(call[0] == "qm_set" for call in runner.calls))
            disable.assert_not_called()
            saved = MODULE.read_state(state_path)
            self.assertEqual(saved["phase"], "identity_prepared")
            self.assertTrue(Path(saved["output"]["network_raw"]).is_file())

    def test_network_accepts_no_op_and_rejects_stale_manifest_hash_with_raw_evidence(self):
        digest = "a" * 64
        config = {
            "name": "truenas-truenas-provision-test-9017",
            "scsi0": "cephfs-lvm:vm-9017-disk-0,size=32G,serial=MANUS-TN-9017",
            "efidisk0": "cephfs-lvm:vm-9017-disk-0,efitype=4m",
            "net0": "virtio=02:11:22:33:44:55,bridge=vmbr0,link_down=0",
            "boot": "order=scsi0",
            "agent": "enabled=0",
            "onboot": "0",
            "serial0": "socket",
            "smbios1": "uuid=22222222-3333-4444-5555-666666666666",
        }

        def state_for(work):
            return {
                "schema": "truenas-provision-clone/v1",
                "phase": "identity_prepared",
                "vmid": 9017,
                "bridge": "vmbr0",
                "manifest_sha256": digest,
                "tools_iso": {"volume": "cephfs:iso/tools.iso", "sha256": "b" * 64},
                "target": {
                    "vmid": 9017,
                    "name": config["name"],
                    "uuid": "22222222-3333-4444-5555-666666666666",
                    "mac": "02:11:22:33:44:55",
                    "serial": "MANUS-TN-9017",
                    "config": config,
                },
                "output": {},
            }

        def framed(result):
            return (
                "MANUS_BOOTSTRAP_BEGIN\n"
                + json.dumps(result)
                + "\nMANUS_BOOTSTRAP_END\nMANUS_NETWORK_RC=0"
            )

        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory) / "work"
            work.mkdir()
            state_path = work / "state.json"
            state = state_for(work)
            MODULE.atomic_write_json(state_path, state)
            runner = FakeRunner()
            runner.configs[9017] = config
            with mock.patch.object(MODULE, "_ensure_root"), mock.patch.object(
                MODULE, "_state_and_config", return_value=(state, config)
            ), mock.patch.object(MODULE, "verify_tools_iso_unchanged"), mock.patch.object(
                MODULE, "_require_running"
            ), mock.patch.object(
                MODULE,
                "_console_run",
                return_value=framed({"result": "no_op", "status": "ok", "manifestsha": digest}),
            ):
                result = MODULE.run_network(
                    str(state_path),
                    mode="apply",
                    restricted_network=True,
                    console_ready=True,
                    runner=runner,
                )
            self.assertEqual(result["result"], "network_applied")
            saved = MODULE.read_state(state_path)
            self.assertEqual(saved["phase"], "network_applied")
            self.assertEqual(saved["output"]["network_raw"].split("/")[-1], "network-apply-serial-9017.log")
            self.assertEqual(Path(saved["output"]["network_raw"]).stat().st_mode & 0o777, 0o600)

            state = state_for(work)
            state["phase"] = "identity_prepared"
            MODULE.atomic_write_json(state_path, state)
            with mock.patch.object(MODULE, "_ensure_root"), mock.patch.object(
                MODULE, "_state_and_config", return_value=(state, config)
            ), mock.patch.object(MODULE, "verify_tools_iso_unchanged"), mock.patch.object(
                MODULE, "_require_running"
            ), mock.patch.object(
                MODULE,
                "_console_run",
                return_value=framed({"result": "success_apply", "status": "ok", "manifestsha": "c" * 64}),
            ), mock.patch.object(MODULE, "_network_failure_disable") as disable:
                with self.assertRaises(MODULE.GuestOutputError):
                    MODULE.run_network(
                        str(state_path),
                        mode="apply",
                        restricted_network=True,
                        console_ready=True,
                        runner=runner,
                    )
            disable.assert_called_once()
            failed = MODULE.read_state(state_path)
            self.assertEqual(failed["phase"], "failed")
            self.assertTrue(Path(failed["output"]["network_raw"]).is_file())

    def test_prepare_failure_preserves_partial_resource_and_atomic_error_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = root / "work"
            iso = root / "official.iso"
            iso.write_bytes(b"official placeholder")
            fake = FakeRunner(fail_clone=True)
            fake.iso = iso
            with mock.patch.object(MODULE, "_ensure_root"), mock.patch.object(MODULE, "_check_dependencies"), mock.patch.object(
                MODULE, "verify_official_iso", return_value=MODULE.EXPECTED_ISO_SHA256
            ):
                with self.assertRaises(MODULE.CommandError):
                    MODULE._run_prepare(
                        REQUEST,
                        bridge="vmbr0",
                        storage="cephfs-lvm",
                        iso_volume="cephfs:iso/TrueNAS-SCALE-25.10.8.iso",
                        tools_storage="cephfs",
                        work_dir=str(work),
                        runner=fake,
                        pve_config_root=str(root / "pve"),
                        apply=True,
                    )
            state = MODULE.read_state(work / "state.json")
            self.assertEqual(state["phase"], "failed")
            self.assertIn("clone", state["error"]["message"])
            self.assertFalse(any(call[0] == "destroy" for call in fake.calls))
            self.assertFalse(any(call[0] == "qm_set" for call in fake.calls))
            self.assertEqual((work / "state.json").stat().st_mode & 0o777, 0o600)

    def test_full_prepare_uses_requested_bridge_after_clone_and_attaches_all_media(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = root / "work"
            iso = root / "official.iso"
            iso.write_bytes(b"official placeholder")
            fake = FakeRunner()
            fake.iso = iso
            source_before = dict(fake.configs[9014])
            with mock.patch.object(MODULE, "_ensure_root"), mock.patch.object(
                MODULE, "_check_dependencies"
            ), mock.patch.object(
                MODULE, "verify_official_iso", return_value=MODULE.EXPECTED_ISO_SHA256
            ), mock.patch.object(
                MODULE.shutil,
                "which",
                side_effect=lambda name: "/usr/bin/xorriso" if name == "xorriso" else None,
            ):
                result = MODULE._run_prepare(
                    REQUEST,
                    bridge="vmbr0",
                    storage="cephfs-lvm",
                    iso_volume="cephfs:iso/TrueNAS-SCALE-25.10.8.iso",
                    tools_storage="cephfs",
                    work_dir=str(work),
                    runner=fake,
                    pve_config_root=str(root / "pve"),
                    apply=True,
                )
            self.assertEqual(result["phase"], "tools_attached")
            self.assertTrue(any(call[0] == "run" and call[1][:2] == ["qm", "clone"] for call in fake.calls))
            media_calls = [
                call[1]
                for call in fake.calls
                if call[0] == "run"
                and call[1][:3] == ["qm", "set", "9017"]
                and "--ide2" in call[1]
            ]
            self.assertEqual(len(media_calls), 1)
            self.assertNotIn("--boot", media_calls[0])
            target = fake.configs[9017]
            self.assertEqual(
                media_calls[0][3:],
                [
                    "--ide2",
                    "cephfs:iso/TrueNAS-SCALE-25.10.8.iso,media=cdrom",
                    "--ide3",
                    target["ide3"],
                ],
            )
            boot_calls = [
                (index, call)
                for index, call in enumerate(fake.calls)
                if call == ("qm_set", 9017, "--boot", "order=ide2")
            ]
            self.assertEqual(len(boot_calls), 1)
            media_index = next(
                index
                for index, call in enumerate(fake.calls)
                if call[0] == "run" and call[1] == media_calls[0]
            )
            self.assertLess(media_index, boot_calls[0][0])
            self.assertFalse(any(call[0] == "run" and call[1][:2] == ["qm", "start"] for call in fake.calls))
            self.assertEqual(fake.statuses[9017], "status: stopped")
            self.assertIn("vm-9017", target["scsi0"])
            self.assertEqual(MODULE._get_bridge(target), "vmbr0")
            self.assertEqual(target["ide2"].split(",", 1)[0], "cephfs:iso/TrueNAS-SCALE-25.10.8.iso")
            self.assertEqual(target["ide3"].split(",", 1)[0], "cephfs:iso/truenas-provision-9017-" + target["ide3"].split("truenas-provision-9017-", 1)[1].split(",", 1)[0])
            self.assertEqual(target["boot"], "order=ide2")
            self.assertIn("link_down=1", target["net0"])
            self.assertEqual(fake.configs[9014], source_before)
            saved = MODULE.read_state(work / "state.json")
            self.assertEqual(saved["phase"], "tools_attached")
            self.assertIsNone(saved["error"])

    def test_full_prepare_rekeys_optional_data_disk_and_bundles_its_serial(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = root / "work"
            iso = root / "official.iso"
            iso.write_bytes(b"official placeholder")
            fake = FakeRunner(source=source_config_with_data())
            fake.iso = iso
            with mock.patch.object(MODULE, "_ensure_root"), mock.patch.object(
                MODULE, "_check_dependencies"
            ), mock.patch.object(
                MODULE, "verify_official_iso", return_value=MODULE.EXPECTED_ISO_SHA256
            ), mock.patch.object(
                MODULE.shutil,
                "which",
                side_effect=lambda name: "/usr/bin/xorriso" if name == "xorriso" else None,
            ):
                result = MODULE._run_prepare(
                    REQUEST,
                    bridge="vmbr0",
                    storage="cephfs-lvm",
                    iso_volume="cephfs:iso/TrueNAS-SCALE-25.10.8.iso",
                    tools_storage="cephfs",
                    work_dir=str(work),
                    runner=fake,
                    pve_config_root=str(root / "pve"),
                    apply=True,
                )

            self.assertEqual(result["phase"], "tools_attached")
            target = fake.configs[9017]
            self.assertEqual(MODULE._get_disk_serial(target, "scsi1"), "MANUS-TN-DATA-9017")
            self.assertEqual(
                target["scsi1"].split(",", 1)[0], "cephfs-lvm:vm-9017-disk-1"
            )
            data_calls = [
                call
                for call in fake.calls
                if call == ("qm_set", 9017, "--scsi1", target["scsi1"])
            ]
            self.assertEqual(len(data_calls), 1)
            saved = MODULE.read_state(work / "state.json")
            self.assertEqual(saved["target"]["data_serial"], "MANUS-TN-DATA-9017")
            identity = json.loads((work / "iso-root" / "identity.json").read_text(encoding="utf-8"))
            self.assertEqual(identity["datadisk_serial"], "MANUS-TN-DATA-9017")

    def test_prepare_refuses_running_target_before_boot_normalization(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = root / "work"
            iso = root / "official.iso"
            iso.write_bytes(b"official placeholder")
            fake = FakeRunner()
            fake.iso = iso
            fake.after_media = lambda vmid: fake.statuses.__setitem__(vmid, "status: running")
            with mock.patch.object(MODULE, "_ensure_root"), mock.patch.object(
                MODULE, "_check_dependencies"
            ), mock.patch.object(
                MODULE, "verify_official_iso", return_value=MODULE.EXPECTED_ISO_SHA256
            ), mock.patch.object(
                MODULE.shutil,
                "which",
                side_effect=lambda name: "/usr/bin/xorriso" if name == "xorriso" else None,
            ):
                with self.assertRaises(MODULE.RefusalError):
                    MODULE._run_prepare(
                        REQUEST,
                        bridge="vmbr0",
                        storage="cephfs-lvm",
                        iso_volume="cephfs:iso/TrueNAS-SCALE-25.10.8.iso",
                        tools_storage="cephfs",
                        work_dir=str(work),
                        runner=fake,
                        pve_config_root=str(root / "pve"),
                        apply=True,
                    )
            self.assertEqual(fake.statuses[9017], "status: running")
            self.assertEqual(fake.configs[9017]["boot"], "order=scsi0;ide3;ide2")
            self.assertFalse(
                any(call == ("qm_set", 9017, "--boot", "order=ide2") for call in fake.calls)
            )
            self.assertFalse(any(call[0] == "run" and call[1][:2] == ["qm", "start"] for call in fake.calls))
            failed = MODULE.read_state(work / "state.json")
            self.assertEqual(failed["phase"], "failed")

    def test_resume_cloned_recovers_without_clone_and_records_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = root / "work"
            iso = root / "official.iso"
            iso.write_bytes(b"official placeholder")
            fake = FakeRunner(fail_qm_set=True)
            fake.iso = iso
            patches = [
                mock.patch.object(MODULE, "_ensure_root"),
                mock.patch.object(MODULE, "_check_dependencies"),
                mock.patch.object(MODULE, "verify_official_iso", return_value=MODULE.EXPECTED_ISO_SHA256),
                mock.patch.object(
                    MODULE.shutil,
                    "which",
                    side_effect=lambda name: "/usr/bin/xorriso" if name == "xorriso" else None,
                ),
            ]
            with patches[0], patches[1], patches[2], patches[3]:
                with self.assertRaises(MODULE.CommandError):
                    MODULE._run_prepare(
                        REQUEST,
                        bridge="vmbr0",
                        storage="cephfs-lvm",
                        iso_volume="cephfs:iso/TrueNAS-SCALE-25.10.8.iso",
                        tools_storage="cephfs",
                        work_dir=str(work),
                        runner=fake,
                        pve_config_root=str(root / "pve"),
                        apply=True,
                    )
                failed = MODULE.read_state(work / "state.json")
                self.assertEqual(failed["phase"], "failed")
                fake.fail_qm_set = False
                fake.calls.clear()
                result = MODULE._run_prepare(
                    REQUEST,
                    bridge="vmbr0",
                    storage="cephfs-lvm",
                    iso_volume="cephfs:iso/TrueNAS-SCALE-25.10.8.iso",
                    tools_storage="cephfs",
                    work_dir=str(work),
                    runner=fake,
                    pve_config_root=str(root / "pve"),
                    apply=True,
                    resume_cloned=True,
                )
            self.assertEqual(result["phase"], "tools_attached")
            self.assertFalse(any(call[0] == "run" and call[1][:2] == ["qm", "clone"] for call in fake.calls))
            self.assertTrue(any(call[0] == "qm_set" for call in fake.calls))
            recovered = MODULE.read_state(work / "state.json")
            self.assertEqual(recovered["phase"], "tools_attached")
            self.assertIsNone(recovered["error"])
            self.assertTrue(recovered.get("resume_utc"))

    def test_resume_cloned_rejects_changed_config_forbidden_phase_and_any_iso(self):
        def make_failed(root, work, fake, iso):
            fake.iso = iso
            with mock.patch.object(MODULE, "_ensure_root"), mock.patch.object(
                MODULE, "_check_dependencies"
            ), mock.patch.object(
                MODULE, "verify_official_iso", return_value=MODULE.EXPECTED_ISO_SHA256
            ):
                with self.assertRaises(MODULE.CommandError):
                    MODULE._run_prepare(
                        REQUEST,
                        bridge="vmbr0",
                        storage="cephfs-lvm",
                        iso_volume="cephfs:iso/TrueNAS-SCALE-25.10.8.iso",
                        tools_storage="cephfs",
                        work_dir=str(work),
                        runner=fake,
                        pve_config_root=str(root / "pve"),
                        apply=True,
                    )

        def try_resume(root, work, fake):
            fake.calls.clear()
            with mock.patch.object(MODULE, "_ensure_root"), mock.patch.object(
                MODULE, "_check_dependencies"
            ), mock.patch.object(
                MODULE, "verify_official_iso", return_value=MODULE.EXPECTED_ISO_SHA256
            ):
                with self.assertRaises(MODULE.StateError):
                    MODULE._run_prepare(
                        REQUEST,
                        bridge="vmbr0",
                        storage="cephfs-lvm",
                        iso_volume="cephfs:iso/TrueNAS-SCALE-25.10.8.iso",
                        tools_storage="cephfs",
                        work_dir=str(work),
                        runner=fake,
                        pve_config_root=str(root / "pve"),
                        apply=True,
                        resume_cloned=True,
                    )
            self.assertFalse(any(call[0] == "run" and call[1][:2] == ["qm", "clone"] for call in fake.calls))
            self.assertFalse(any(call[0] == "qm_set" for call in fake.calls))

        for mutation in ("config", "identity_prepared", "network_applied", "ide2", "ide3"):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                work = root / "work"
                iso = root / "official.iso"
                iso.write_bytes(b"official placeholder")
                fake = FakeRunner(fail_qm_set=True)
                make_failed(root, work, fake, iso)
                if mutation == "config":
                    fake.configs[9017]["agent"] = "enabled=1"
                else:
                    state_path = work / "state.json"
                    state = MODULE.read_state(state_path)
                    if mutation in {"identity_prepared", "network_applied"}:
                        state["phase"] = mutation
                    else:
                        fake.configs[9017][mutation] = "cephfs:iso/forbidden.iso,media=cdrom"
                        state["target"]["config"] = dict(fake.configs[9017])
                    MODULE.atomic_write_json(state_path, state)
                try_resume(root, work, fake)

    def test_resume_cloned_without_apply_is_dry_run(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = FakeRunner()
            result = MODULE._run_prepare(
                REQUEST,
                bridge="vmbr0",
                storage="cephfs-lvm",
                iso_volume="cephfs:iso/TrueNAS-SCALE-25.10.8.iso",
                tools_storage="cephfs",
                work_dir=str(Path(directory) / "work"),
                runner=fake,
                resume_cloned=True,
                apply=False,
            )
            self.assertEqual(result["result"], "plan")
            self.assertEqual(fake.calls, [])

    def test_aux_iso_snapshot_contains_exact_identity_and_all_hashes(self):
        manifest = MODULE.materialize_manifest(
            MODULE.normalize_request(REQUEST), "22222222-3333-4444-5555-666666666666", "02:11:22:33:44:55"
        )
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory) / "work"
            fake = FakeRunner()
            fake.iso = Path(directory) / "unused"
            with mock.patch.object(MODULE.shutil, "which", side_effect=lambda name: "/usr/bin/xorriso" if name == "xorriso" else None):
                output = MODULE.build_aux_iso(
                    work_dir=work,
                    vmid=9017,
                    manifest=manifest,
                    tools_storage="cephfs",
                    runner=fake,
                    token="deadbeef",
                )
            root = work / "iso-root"
            identity = json.loads((root / "identity.json").read_text(encoding="utf-8"))
            self.assertEqual(set(identity), {"vmid", "product_uuid", "bootdisk_serial"})
            self.assertEqual(json.loads((root / "network.json").read_text(encoding="utf-8")), manifest)
            self.assertEqual(len((root / "SHA256SUMS").read_text(encoding="ascii").splitlines()), 5)
            self.assertEqual(output["filename"], "truenas-provision-9017-deadbeef.iso")
            self.assertIn(["xorriso", "-as", "mkisofs"], [call[1][:3] for call in fake.calls if call[0] == "run"])

    def test_aux_iso_includes_optional_data_serial_only_in_identity(self):
        manifest = MODULE.materialize_manifest(
            MODULE.normalize_request(REQUEST), "22222222-3333-4444-5555-666666666666", "02:11:22:33:44:55"
        )
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory) / "work"
            fake = FakeRunner()
            fake.iso = Path(directory) / "unused"
            with mock.patch.object(MODULE.shutil, "which", side_effect=lambda name: "/usr/bin/xorriso" if name == "xorriso" else None):
                MODULE.build_aux_iso(
                    work_dir=work,
                    vmid=9017,
                    manifest=manifest,
                    tools_storage="cephfs",
                    datadisk_serial="MANUS-TN-DATA-9017",
                    runner=fake,
                    token="deadfeed01",
                )
            identity = json.loads((work / "iso-root" / "identity.json").read_text(encoding="utf-8"))
            self.assertEqual(identity["datadisk_serial"], "MANUS-TN-DATA-9017")
            self.assertEqual(json.loads((work / "iso-root" / "network.json").read_text(encoding="utf-8")), manifest)
            with self.assertRaises(MODULE.ProvisionError):
                MODULE.build_aux_iso(
                    work_dir=Path(directory) / "wrong-work",
                    vmid=9017,
                    manifest=manifest,
                    tools_storage="cephfs",
                    datadisk_serial="MANUS-TN-DATA-9018",
                    runner=fake,
                    token="badf00d1",
                )

    def test_aux_iso_refuses_existing_output_without_overwrite(self):
        manifest = MODULE.materialize_manifest(
            MODULE.normalize_request(REQUEST), "22222222-3333-4444-5555-666666666666", "02:11:22:33:44:55"
        )
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory) / "work"
            existing = Path(directory) / "existing.iso"
            existing.write_bytes(b"keep")
            fake = FakeRunner()
            fake.pvesm_path = lambda volume: str(existing)
            with mock.patch.object(MODULE.shutil, "which", return_value="/usr/bin/xorriso"):
                with self.assertRaises(MODULE.RefusalError):
                    MODULE.build_aux_iso(work_dir=work, vmid=9017, manifest=manifest, tools_storage="cephfs", runner=fake, token="deadbeef")
            self.assertEqual(existing.read_bytes(), b"keep")

    def test_aux_iso_uses_genisoimage_fallback_without_apt(self):
        manifest = MODULE.materialize_manifest(
            MODULE.normalize_request(REQUEST), "22222222-3333-4444-5555-666666666666", "02:11:22:33:44:55"
        )
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory) / "work"
            fake = FakeRunner()
            fake.iso = Path(directory) / "fallback.iso"
            with mock.patch.object(
                MODULE.shutil,
                "which",
                side_effect=lambda name: "/usr/bin/genisoimage" if name == "genisoimage" else None,
            ):
                MODULE.build_aux_iso(
                    work_dir=work,
                    vmid=9017,
                    manifest=manifest,
                    tools_storage="cephfs",
                    runner=fake,
                    token="fadeb001",
                )
            self.assertTrue(any(call[0] == "run" and call[1][0] == "genisoimage" for call in fake.calls))


class CloudInitFlowTests(unittest.TestCase):
    def _create(self, root, *, source=None, name="ci-9017", omit_cloudinit_size=False):
        work = root / "work"
        iso = root / "official.iso"
        iso.write_bytes(b"official placeholder")
        fake = CloudInitFakeRunner(source=source)
        fake.omit_cloudinit_size = omit_cloudinit_size
        fake.cloudinit_source = str(root / "cloudinit.raw")
        Path(fake.cloudinit_source).write_bytes(b"raw cloud-init fixture")
        fake.iso = iso
        with mock.patch.object(MODULE, "_ensure_root"), mock.patch.object(
            MODULE, "_check_dependencies"
        ), mock.patch.object(
            MODULE, "verify_official_iso", return_value=MODULE.EXPECTED_ISO_SHA256
        ):
            result = MODULE._run_create_cloudinit(
                source_vmid=9014,
                vmid=9017,
                name=name,
                bridge="vmbr0",
                storage="cephfs-lvm",
                iso_volume="cephfs:iso/TrueNAS-SCALE-25.10.8.iso",
                tools_storage="cephfs",
                work_dir=str(work),
                runner=fake,
                pve_config_root=str(root / "pve"),
                apply=True,
            )
        return work, fake, result

    def _historical_create_failure(self, root, *, source=None):
        """Reproduzir o único failure state aceito pelo recovery operacional."""
        work = root / "work"
        iso = root / "official.iso"
        iso.write_bytes(b"official placeholder")
        fake = CloudInitFakeRunner(source=source if source is not None else source_config_with_data())
        fake.omit_cloudinit_size = True
        fake.cloudinit_source = str(root / "cloudinit.raw")
        Path(fake.cloudinit_source).write_bytes(b"raw cloud-init fixture")
        fake.iso = iso
        current_drive_guard = MODULE._validate_cloudinit_drive

        def historical_drive_guard(value, **kwargs):
            canonical = current_drive_guard(value, **kwargs)
            if "size=4M" not in value.split(",")[1:]:
                raise MODULE.StateError(MODULE._RECOVERY_FAILURE_MESSAGE)
            return canonical

        # Este patch representa o host histórico e deliberadamente cobre
        # somente o create. O recovery usa o guard atual, que aceita o
        # read-back sem a opção size quando o PVE a omite.
        with mock.patch.object(MODULE, "_ensure_root"), mock.patch.object(
            MODULE, "_check_dependencies"
        ), mock.patch.object(
            MODULE, "verify_official_iso", return_value=MODULE.EXPECTED_ISO_SHA256
        ), mock.patch.object(
            MODULE, "_validate_cloudinit_drive", side_effect=historical_drive_guard
        ):
            with self.assertRaises(MODULE.StateError):
                MODULE._run_create_cloudinit(
                    source_vmid=9014,
                    vmid=9017,
                    name="ci-9017",
                    bridge="vmbr0",
                    storage="cephfs-lvm",
                    iso_volume="cephfs:iso/TrueNAS-SCALE-25.10.8.iso",
                    tools_storage="cephfs",
                    work_dir=str(work),
                    runner=fake,
                    pve_config_root=str(root / "pve"),
                    apply=True,
                )
        state_path = work / "state.json"
        failed = MODULE.read_state(state_path)
        self.assertEqual(failed["phase"], "failed")
        self.assertEqual(failed["error"]["type"], "StateError")
        self.assertEqual(failed["error"]["message"], MODULE._RECOVERY_FAILURE_MESSAGE)
        self.assertTrue(failed["boot_guard"]["never_started"])
        return work, state_path, fake, failed

    def test_create_cloudinit_dry_run_has_no_runner_calls_and_no_json_input(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = CloudInitFakeRunner()
            result = MODULE._run_create_cloudinit(
                source_vmid=9014,
                vmid=9017,
                name="ci-9017",
                bridge="vmbr0",
                storage="cephfs-lvm",
                iso_volume="cephfs:iso/TrueNAS-SCALE-25.10.8.iso",
                tools_storage="cephfs",
                work_dir=str(Path(directory) / "work"),
                runner=fake,
                apply=False,
            )
            self.assertEqual(result["origin_request"], "cloudinit")
            self.assertEqual(fake.calls, [])

    def test_create_cloudinit_owns_ide0_keeps_ide2_boot_and_rekeys_two_disks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work, fake, result = self._create(root, source=source_config_with_data())
            state = MODULE.read_state(work / "state.json")
            target = fake.configs[9017]
            self.assertEqual(result["phase"], "cloudinit_pending")
            self.assertEqual(state["origin_request"], "cloudinit")
            self.assertEqual(state["cloudinit"]["username"], "truenas_admin")
            self.assertEqual(state["cloudinit"]["volume"], "cephfs-lvm:vm-9017-cloudinit")
            self.assertEqual(
                target["ide0"], "cephfs-lvm:vm-9017-cloudinit,media=cdrom,size=4M"
            )
            self.assertNotIn("ide3", target)
            self.assertEqual(target["boot"], "order=ide2")
            self.assertEqual(MODULE._get_disk_serial(target, "scsi0"), "MANUS-TN-9017")
            self.assertEqual(MODULE._get_disk_serial(target, "scsi1"), "MANUS-TN-DATA-9017")
            self.assertIn("link_down=1", target["net0"])
            self.assertEqual(target["onboot"], "0")
            self.assertFalse(any(call[0] == "run" and call[1][:2] == ["qm", "start"] for call in fake.calls))
            self.assertFalse(any(call[0] == "ide0" for call in fake.calls))
            self.assertNotIn("ide0", fake.configs[9014])

    def test_create_cloudinit_missing_size_is_accepted_end_to_end(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = root / "work"
            iso = root / "official.iso"
            iso.write_bytes(b"official placeholder")
            fake = CloudInitFakeRunner()
            fake.omit_cloudinit_size = True
            fake.cloudinit_source = str(root / "cloudinit.raw")
            Path(fake.cloudinit_source).write_bytes(b"raw cloud-init fixture")
            fake.iso = iso
            patches = [
                mock.patch.object(MODULE, "_ensure_root"),
                mock.patch.object(MODULE, "_check_dependencies"),
                mock.patch.object(MODULE, "verify_official_iso", return_value=MODULE.EXPECTED_ISO_SHA256),
            ]
            with patches[0], patches[1], patches[2]:
                result = MODULE._run_create_cloudinit(
                    source_vmid=9014,
                    vmid=9017,
                    name="ci-9017",
                    bridge="vmbr0",
                    storage="cephfs-lvm",
                    iso_volume="cephfs:iso/TrueNAS-SCALE-25.10.8.iso",
                    tools_storage="cephfs",
                    work_dir=str(work),
                    runner=fake,
                    pve_config_root=str(root / "pve"),
                    apply=True,
                )
            self.assertEqual(result["result"], "cloudinit_created")
            self.assertEqual(fake.configs[9017]["ide0"], "cephfs-lvm:vm-9017-cloudinit,media=cdrom")
            self.assertEqual(fake.configs[9017]["boot"], "order=ide2")

    def test_recover_cloudinit_create_success_is_boot_only_and_audited(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work, state_path, fake, failed = self._historical_create_failure(root)
            failed_bytes = state_path.read_bytes()
            original_error = dict(failed["error"])
            original_failed_utc = failed["failed_utc"]
            target_before = dict(fake.configs[9017])
            source_before = dict(fake.configs[9014])
            fake.calls.clear()

            with mock.patch.object(MODULE, "_ensure_root"), mock.patch.object(
                MODULE, "verify_official_iso", return_value=MODULE.EXPECTED_ISO_SHA256
            ):
                result = MODULE.recover_cloudinit_create(
                    state_path,
                    apply=True,
                    confirm_never_started=True,
                    runner=fake,
                )

            self.assertEqual(result["result"], "cloudinit_create_recovered")
            self.assertEqual(result["phase"], "cloudinit_pending")
            recovered = MODULE.read_state(state_path)
            self.assertEqual(recovered["phase"], "cloudinit_pending")
            self.assertEqual(recovered["error"], original_error)
            self.assertEqual(recovered["failed_utc"], original_failed_utc)
            self.assertTrue(recovered["boot_guard"]["never_started"])
            self.assertEqual(recovered["cloudinit"]["volume"], "cephfs-lvm:vm-9017-cloudinit")
            self.assertEqual(recovered["ci_state"], recovered["cloudinit"])

            backup = work / "recovery-failed-state.json"
            self.assertEqual(backup.read_bytes(), failed_bytes)
            self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
            self.assertEqual(
                recovered["recovery_metadata"]["original_error"], original_error
            )
            self.assertEqual(
                recovered["recovery_metadata"]["original_failed_utc"], original_failed_utc
            )
            self.assertEqual(recovered["recovery_metadata"]["failed_snapshot"], str(backup))

            boot_calls = [
                call
                for call in fake.calls
                if call == ("qm_set", 9017, "--boot", "order=ide2")
            ]
            self.assertEqual(len(boot_calls), 1)
            self.assertEqual(fake.configs[9017]["boot"], "order=ide2")
            self.assertEqual(fake.configs[9017]["scsi0"], target_before["scsi0"])
            self.assertEqual(fake.configs[9017]["scsi1"], target_before["scsi1"])
            self.assertEqual(fake.configs[9017]["efidisk0"], target_before["efidisk0"])
            self.assertEqual(fake.configs[9014], source_before)
            self.assertFalse(
                any(
                    call[0] == "qm_set" and call[2] != "--boot"
                    for call in fake.calls
                )
            )
            self.assertFalse(
                any(
                    call[0] == "run"
                    and (
                        call[1][:2] in (["qm", "clone"], ["qm", "start"])
                        or "export" in call[1]
                        or "convert" in call[1]
                    )
                    for call in fake.calls
                )
            )

            before_rerun = len(fake.calls)
            with self.assertRaises(MODULE.StateError):
                MODULE.recover_cloudinit_create(
                    state_path,
                    apply=True,
                    confirm_never_started=True,
                    runner=fake,
                )
            self.assertEqual(len(fake.calls), before_rerun)

    def test_recover_cloudinit_create_refuses_tampering_progress_and_bad_readback(self):
        mutations = (
            "config_extra",
            "identity_changed",
            "source_changed",
            "state_progress",
            "never_started_false",
            "unexpected_error",
            "backup_exists",
            "no_attestation",
            "media_wrong_size",
            "readback_wrong",
        )
        for mutation in mutations:
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                work, state_path, fake, _ = self._historical_create_failure(root)
                if mutation == "config_extra":
                    fake.configs[9017]["memory"] = "8192"
                elif mutation == "identity_changed":
                    fake.configs[9017]["smbios1"] = "uuid=33333333-4444-5555-6666-777777777777"
                elif mutation == "source_changed":
                    fake.configs[9014]["agent"] = "enabled=1"
                elif mutation == "state_progress":
                    state = MODULE.read_state(state_path)
                    state["cloudinit"]["frozen"] = True
                    state["ci_state"] = dict(state["cloudinit"])
                    MODULE.atomic_write_json(state_path, state)
                elif mutation == "never_started_false":
                    state = MODULE.read_state(state_path)
                    state["boot_guard"] = {"never_started": False, "marker": "started"}
                    MODULE.atomic_write_json(state_path, state)
                elif mutation == "unexpected_error":
                    state = MODULE.read_state(state_path)
                    state["error"] = {"type": "StateError", "message": "erro estranho"}
                    MODULE.atomic_write_json(state_path, state)
                elif mutation == "backup_exists":
                    (work / "recovery-failed-state.json").write_bytes(b"keep this backup")
                elif mutation == "media_wrong_size":
                    fake.qemu_info = {"format": "raw", "virtual-size": 8 * 1024 * 1024}
                elif mutation == "readback_wrong":
                    original_qm_set = fake.qm_set

                    def wrong_readback(vmid, option, value=None):
                        original_qm_set(vmid, option, value)
                        if option == "--boot":
                            fake.configs[vmid]["memory"] = "8192"

                    fake.qm_set = wrong_readback

                before = len(fake.calls)
                with mock.patch.object(MODULE, "_ensure_root"), mock.patch.object(
                    MODULE, "verify_official_iso", return_value=MODULE.EXPECTED_ISO_SHA256
                ):
                    with self.assertRaises(MODULE.ProvisionError):
                        MODULE.recover_cloudinit_create(
                            state_path,
                            apply=True,
                            confirm_never_started=mutation != "no_attestation",
                            runner=fake,
                        )

                boot_calls = [
                    call
                    for call in fake.calls[before:]
                    if call == ("qm_set", 9017, "--boot", "order=ide2")
                ]
                if mutation == "readback_wrong":
                    self.assertEqual(len(boot_calls), 1)
                    self.assertEqual(MODULE.read_state(state_path)["phase"], "failed")
                else:
                    self.assertEqual(boot_calls, [])

    def test_prepare_cloudinit_freezes_payload_without_secret_and_read_is_read_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work, fake, _ = self._create(root)
            fake.configs[9017]["cipassword"] = "$6$SECRET-HASH"
            fake.configs[9017]["ipconfig0"] = "ip=192.0.2.51/24,gw=192.0.2.1"
            request_value = cloudinit_request()
            seed = {
                "request": request_value,
                "username": "truenas_admin",
                "password_kind": "hash",
                "password": "$6$SECRET-HASH",
                "media_sha256": "a" * 64,
            }
            with mock.patch.object(MODULE, "_ensure_root"), mock.patch.object(
                MODULE, "_check_dependencies"
            ), mock.patch.object(
                MODULE, "verify_official_iso", return_value=MODULE.EXPECTED_ISO_SHA256
            ), mock.patch.object(MODULE, "read_seed_iso", return_value=seed), mock.patch.object(
                MODULE.shutil,
                "which",
                side_effect=lambda name: "/usr/bin/xorriso" if name == "xorriso" else None,
            ):
                result = MODULE._run_prepare_cloudinit(
                    str(work / "state.json"),
                    validation_host="192.0.2.53",
                    validation_port=53,
                    apply=True,
                    runner=fake,
                )
            state_path = work / "state.json"
            state = MODULE.read_state(state_path)
            serialized = state_path.read_text(encoding="utf-8")
            self.assertEqual(result["phase"], "tools_attached")
            self.assertTrue(state["cloudinit"]["frozen"])
            self.assertEqual(state["cloudinit"]["password_kind"], "hash")
            self.assertNotIn("SECRET-HASH", serialized)
            self.assertNotIn("password", state["cloudinit"])
            self.assertEqual(fake.configs[9017]["boot"], "order=ide2")
            self.assertIn("ide0", fake.configs[9017])
            self.assertIn("ide3", fake.configs[9017])
            self.assertEqual(
                sum(call[0] == "run" and call[1][:2] == ["qm", "clone"] for call in fake.calls),
                1,
            )

            before = len(fake.calls)
            with mock.patch.object(MODULE, "read_seed_iso", return_value=seed):
                returned = MODULE.read_cloudinit_seed(state_path, runner=fake)
            self.assertEqual(returned["password"], "$6$SECRET-HASH")
            self.assertFalse(
                any(
                    call[0] == "run" and call[1][:3] == ["qm", "cloudinit", "update"]
                    for call in fake.calls[before:]
                )
            )

    def test_unset_reconstructed_media_is_read_only_and_reports_semantic_match(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work, fake, _ = self._create(root)
            request_value = cloudinit_request()
            seed = {
                "request": request_value,
                "username": "truenas_admin",
                "password_kind": "unset",
                "password": None,
                "media_sha256": "a" * 64,
            }
            with mock.patch.object(MODULE, "_ensure_root"), mock.patch.object(
                MODULE, "_check_dependencies"
            ), mock.patch.object(
                MODULE, "verify_official_iso", return_value=MODULE.EXPECTED_ISO_SHA256
            ), mock.patch.object(MODULE, "read_seed_iso", return_value=seed), mock.patch.object(
                MODULE.shutil,
                "which",
                side_effect=lambda name: "/usr/bin/xorriso" if name == "xorriso" else None,
            ):
                MODULE._run_prepare_cloudinit(
                    str(work / "state.json"),
                    apply=True,
                    runner=fake,
                )

            state_path = work / "state.json"
            state_bytes = state_path.read_bytes()
            before = len(fake.calls)
            reconstructed = dict(seed)
            reconstructed["media_sha256"] = "b" * 64
            with mock.patch.object(MODULE, "read_seed_iso", return_value=reconstructed):
                returned = MODULE.read_cloudinit_seed(state_path, runner=fake)

            self.assertEqual(returned["media_validation"], "credential_free_semantic_match")
            self.assertEqual(returned["frozen_media_sha256"], "a" * 64)
            self.assertEqual(returned["password"], None)
            self.assertEqual(state_path.read_bytes(), state_bytes)
            self.assertFalse(
                any(
                    call[0] == "run" and call[1][:3] == ["qm", "cloudinit", "update"]
                    for call in fake.calls[before:]
                )
            )

    def test_prepare_cloudinit_rejects_non_ci_edits_and_arbitrary_ide3_and_failed_state(self):
        for mutation in ("memory", "ide3"):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                work, fake, _ = self._create(root)
                if mutation == "memory":
                    fake.configs[9017]["memory"] = "8192"
                else:
                    fake.configs[9017]["ide3"] = "cephfs:iso/arbitrary.iso,media=cdrom"
                with mock.patch.object(MODULE, "_ensure_root"), mock.patch.object(
                    MODULE, "_check_dependencies"
                ), mock.patch.object(
                    MODULE, "verify_official_iso", return_value=MODULE.EXPECTED_ISO_SHA256
                ):
                    with self.assertRaises(MODULE.StateError if mutation == "memory" else MODULE.RefusalError):
                        MODULE._run_prepare_cloudinit(
                            str(work / "state.json"),
                            apply=True,
                            runner=fake,
                        )
                failed = MODULE.read_state(work / "state.json")
                self.assertEqual(failed["phase"], "failed")
                self.assertFalse(
                    any(call[0] == "run" and call[1][:3] == ["qm", "cloudinit", "update"] for call in fake.calls)
                )
                with mock.patch.object(MODULE, "_ensure_root"), mock.patch.object(
                    MODULE, "_check_dependencies"
                ):
                    with self.assertRaises(MODULE.StateError):
                        MODULE._run_prepare_cloudinit(
                            str(work / "state.json"),
                            apply=True,
                            runner=fake,
                        )

    def test_cloudinit_media_guards_reject_regular_file_and_ci_payload_change_after_freeze(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            regular = root / "regular.img"
            regular.write_bytes(b"not a device")
            self.assertEqual(MODULE._validate_ci_media_source(str(regular)), regular)
            oversized = root / "oversized.img"
            with oversized.open("wb") as stream:
                stream.truncate(MODULE.CI_MAX_MEDIA_BYTES + 1)
            with self.assertRaises(MODULE.RefusalError):
                MODULE._validate_ci_media_source(str(oversized))
            unsafe_link = root / "regular-link"
            unsafe_link.symlink_to(regular)
            with self.assertRaises(MODULE.RefusalError):
                MODULE._validate_ci_media_source(str(unsafe_link))
            with self.assertRaises(MODULE.RefusalError):
                MODULE._validate_ci_media_source("/dev/null")

            work, fake, _ = self._create(root)
            request_value = cloudinit_request()
            seed = {
                "request": request_value,
                "username": "truenas_admin",
                "password_kind": "unset",
                "password": None,
                "media_sha256": "b" * 64,
            }
            with mock.patch.object(MODULE, "_ensure_root"), mock.patch.object(
                MODULE, "_check_dependencies"
            ), mock.patch.object(
                MODULE, "verify_official_iso", return_value=MODULE.EXPECTED_ISO_SHA256
            ), mock.patch.object(MODULE, "read_seed_iso", return_value=seed), mock.patch.object(
                MODULE.shutil,
                "which",
                side_effect=lambda name: "/usr/bin/xorriso" if name == "xorriso" else None,
            ):
                MODULE._run_prepare_cloudinit(str(work / "state.json"), apply=True, runner=fake)
            fake.configs[9017]["ipconfig0"] = "ip=198.51.100.10/24"
            with self.assertRaises(MODULE.StateError):
                MODULE.read_cloudinit_seed(work / "state.json", runner=fake)

    def test_cloudinit_media_source_accepts_owned_rbd_and_rejects_unsafe_backends(self):
        valid = "rbd:pool/vm-9017-cloudinit:id=admin:keyring=/etc/pve/priv/ceph/client.keyring:conf=/etc/pve/ceph.conf"
        self.assertEqual(
            MODULE._validate_ci_media_source(
                valid,
                expected_vmid=9017,
                expected_volume="cephfs-lvm:vm-9017-cloudinit",
            ),
            valid,
        )
        escaped = "rbd:pool/vm-9017-cloudinit:keyring=/etc/pve/priv/ceph/client\\:keyring"
        self.assertEqual(MODULE._validate_ci_media_source(escaped, expected_vmid=9017), escaped)
        for source in (
            "rbd:pool/vm-9018-cloudinit",
            "rbd:pool/vm-9017-cloudinit:keyring=/tmp/keyring",
            "rbd:pool/vm-9017-cloudinit:conf=/etc/passwd",
            "rbd:pool/vm-9017-cloudinit:secret=value",
            "http://pool/vm-9017-cloudinit",
            "file:/tmp/vm-9017-cloudinit",
            "nbd:pool/vm-9017-cloudinit",
        ):
            with self.subTest(source=source), self.assertRaises(MODULE.RefusalError):
                MODULE._validate_ci_media_source(source, expected_vmid=9017)

    def test_qemu_img_info_forces_raw_and_rejects_nonraw_or_backing(self):
        fake = CloudInitFakeRunner()
        valid = "rbd:pool/vm-9017-cloudinit"
        info = MODULE._qemu_img_info(fake, valid)
        self.assertEqual(info["format"], "raw")
        info_call = next(call[1] for call in fake.calls if call[0] == "run")
        self.assertEqual(info_call[:5], ["qemu-img", "info", "--output=json", "-f", "raw"])
        self.assertEqual(info_call[-1], valid)

        fake.qemu_info = {"format": "qcow2", "virtual-size": 4 * 1024 * 1024}
        with self.assertRaises(MODULE.RefusalError):
            MODULE._qemu_img_info(fake, valid)
        fake.qemu_info = {
            "format": "raw",
            "virtual-size": 4 * 1024 * 1024,
            "backing-filename": "base.raw",
        }
        with self.assertRaises(MODULE.RefusalError):
            MODULE._qemu_img_info(fake, valid)


if __name__ == "__main__":
    unittest.main(verbosity=2)
