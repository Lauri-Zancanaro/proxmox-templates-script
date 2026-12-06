#!/usr/bin/env python3
"""Testes locais do provisionador de admin; nenhum teste usa PVE/guest real."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import pty
import re
import select
import signal
import subprocess
import tempfile
import termios
import time
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "truenas-provision-admin.py"
SPEC = importlib.util.spec_from_file_location("truenas_provision_admin", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)


MANIFEST = {
    "source_vmid": 9014,
    "vmid": 9017,
    "product_uuid": "22222222-3333-4444-5555-666666666666",
    "bootdisk_serial": "MANUS-TN-9017",
    "mac": "02:11:22:33:44:55",
    "hostname": "truenas-admin-9017",
    "domain": "lab.example",
    "ipv4": "192.0.2.50/24",
    "gateway": "192.0.2.1",
    "dns": ["192.0.2.53"],
    "validation": {"tcp_host": "192.0.2.53", "tcp_port": 53},
}


def target_config():
    return {
        "name": "truenas-admin-9017",
        "bios": "ovmf",
        "machine": "q35",
        "boot": "order=scsi0",
        "scsi0": "local-lvm:vm-9017-disk-0,discard=on,size=32G,serial=MANUS-TN-9017",
        "efidisk0": "local-lvm:vm-9017-disk-0,efitype=4m,pre-enrolled-keys=0",
        "net0": "virtio=02:11:22:33:44:55,bridge=vmbr0,firewall=1,link_down=0",
        "onboot": "0",
        "agent": "enabled=0",
        "serial0": "socket",
        "smbios1": "uuid=22222222-3333-4444-5555-666666666666",
    }


def make_state():
    config = target_config()
    manifest = MODULE._NETWORK.validate_manifest(MANIFEST)
    return {
        "schema": "truenas-provision-clone/v1",
        "phase": "network_applied",
        "source_vmid": 9014,
        "vmid": 9017,
        "bridge": "vmbr0",
        "manifest": manifest,
        "manifest_sha256": MODULE.manifest_digest(manifest),
        "target": {
            "vmid": 9017,
            "name": config["name"],
            "uuid": "22222222-3333-4444-5555-666666666666",
            "mac": "02:11:22:33:44:55",
            "serial": "MANUS-TN-9017",
            "config": config,
        },
        "output": {"network_report": "network.json"},
    }


class FakeRunner:
    def __init__(self, state):
        self.state = state
        self.calls = []
        self.config = dict(state["target"]["config"])

    def qm_config(self, vmid):
        self.calls.append(("qm_config", vmid))
        return "\n".join(f"{key}: {value}" for key, value in self.config.items())

    def qm_status(self, vmid):
        self.calls.append(("qm_status", vmid))
        return "status: running"

    def run(self, args, **kwargs):
        self.calls.append(("run", list(args)))
        raise AssertionError("admin host não deve executar comando mutante")


class FakeSerial:
    """A deterministic serial fake implementing the OR protocol operation."""

    def __init__(self, *, needs_password=False, timeout_after_guest=False, user_id=1001, rc=0, result_override=None):
        self.needs_password = needs_password
        self.timeout_after_guest = timeout_after_guest
        self.user_id = user_id
        self.rc = rc
        self.result_override = dict(result_override or {})
        self.sent = []
        self.responses = []
        self.nonce = None
        self.chunk_index = 0
        self.guest_command_seen = False
        self.cleanup_nonce = None
        self.cleanup_chunks = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return None

    def send(self, text):
        self.sent.append(text)
        line = text.rstrip("\n")
        if line.startswith("__MANUS_ADMIN_STTY=$(stty -g)"):
            match = re.search(r"READY_([0-9a-f]+)", line)
            assert match is not None
            self.nonce = match.group(1)
            self.responses.append((f"ADMIN_SHELL_READY_{self.nonce}\n", f"ADMIN_SHELL_READY_{self.nonce}"))
        elif line.startswith("if [") and "ADMIN_CLEANUP_" in line:
            # Model a tty echo first, then an ACK split across reads.  The
            # command contains only ACK fragments, never the complete marker.
            match = re.search(r"'ADMIN_CLEANUP_' 'DONE_' '?([0-9a-f]+)'?$", line)
            assert match is not None
            self.cleanup_nonce = match.group(1)
            marker = f"ADMIN_CLEANUP_DONE_{self.cleanup_nonce}"
            split = len(marker) // 2
            self.cleanup_chunks = [line + "\n", marker[:split], marker[split:] + "\n"]
            self.responses.extend(
                [
                    (self.cleanup_chunks[0], None),
                    (self.cleanup_chunks[1], None),
                    (self.cleanup_chunks[2], marker),
                ]
            )
        elif "python3 -c" in line:
            self.responses.append((f"ADMIN_CODE_READY_{self.nonce}\n", f"ADMIN_CODE_READY_{self.nonce}"))
        elif line == "END" + self.nonce:
            self.responses.append((f"ADMIN_CODE_DONE_{self.nonce}\n", f"ADMIN_CODE_DONE_{self.nonce}"))
        elif line.startswith("python3 /run/truenas-admin-"):
            self.guest_command_seen = True
            if self.timeout_after_guest:
                return
            begin = f"ADMIN_RESULT_BEGIN_{self.nonce}"
            end = f"ADMIN_RESULT_END_{self.nonce}"
            rc = f"HOST_GUEST_RC_{self.nonce}={self.rc}"
            is_apply = "--operation apply" in line
            is_noop = is_apply and "--expected-user-id" in line
            result = {
                "status": "ok",
                "result": "no_op" if is_noop else ("admin_created" if is_apply else "verify_ok"),
                "changed": is_apply and not is_noop,
                "admin_changed": is_apply and not is_noop,
                "manifestsha": make_state()["manifest_sha256"],
                "username": "truenas_admin",
                "user_id": self.user_id,
                "product_uuid": MANIFEST["product_uuid"],
                "checks": {"account_verified": True, "full_admin": True, "authenticated": not is_noop,
                           "root_disabled": True, "ssh_disabled": True, "network_unchanged": True,
                           "identity_verified": True},
            }
            result.update(self.result_override)
            framed = begin + "\n" + json.dumps(result) + "\n" + end + "\n" + rc + "\n"
            if self.needs_password:
                self.responses.append((f"ADMIN_PASSWORD_READY_{self.nonce}\n", f"ADMIN_PASSWORD_READY_{self.nonce}"))
                self.result_after_secret = framed
            else:
                self.responses.append((framed, end))
        elif line.startswith("{"):
            # This line is the only secret-bearing message allowed by the host.
            self.responses.append((self.result_after_secret, f"ADMIN_RESULT_END_{self.nonce}"))
        else:
            self.responses.append(
                (
                    f"ADMIN_CODE_ACK_{self.nonce}_{self.chunk_index}\n",
                    f"ADMIN_CODE_ACK_{self.nonce}_{self.chunk_index}",
                )
            )
            self.chunk_index += 1

    def collect_until_any(self, markers, timeout, limit):
        if not self.responses:
            raise TimeoutError("fake serial timeout")
        return self.responses.pop(0)


class AdminProvisionTests(unittest.TestCase):
    def write_state(self, root):
        state_path = root / "state.json"
        MODULE._CLONE.atomic_write_json(state_path, make_state())
        return state_path

    def patch_sources(self, root):
        guest = root / "truenas-bootstrap-admin.py"
        guest.write_text("# fixed guest admin code\n", encoding="utf-8")
        return mock.patch.object(MODULE, "GUEST_ADMIN_SOURCE", guest)

    def test_strict_preflight_requires_network_applied_and_does_not_set_qm(self):
        state = make_state()
        runner = FakeRunner(state)
        state["phase"] = "identity_prepared"
        with self.assertRaises(MODULE.StateError):
            MODULE.validate_admin_preflight(state, runner.config, runner)
        self.assertEqual([call[0] for call in runner.calls], [])

        state = make_state()
        runner = FakeRunner(state)
        state["target"]["config"]["boot"] = "order=scsi0;ide2"
        with self.assertRaises(MODULE.StateError):
            MODULE.validate_admin_preflight(state, runner.config, runner)
        self.assertFalse(any(call[0] == "run" for call in runner.calls))

    def test_dry_run_reads_state_only_and_never_reads_password_or_serial(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = self.write_state(root)
            stdin = mock.Mock()
            with mock.patch.object(MODULE.sys, "stdin", stdin), mock.patch.object(
                MODULE, "CommandRunner", side_effect=AssertionError("external command")
            ), mock.patch.object(MODULE, "SerialConsole", side_effect=AssertionError("serial")):
                rc = MODULE.main(["--state", str(state_path), "--operation", "apply"])
            self.assertEqual(rc, 0)
            stdin.read.assert_not_called()

    def test_shell_ready_cannot_match_the_echoed_command(self):
        nonce = "1234567890abcdef"
        command = MODULE._shell_ready_command(nonce)
        self.assertNotIn("ADMIN_SHELL_READY_" + nonce, command)
        self.assertIn("stty -g", command)
        self.assertIn("termios", command)
        self.assertIn("stty -echo", command)
        self.assertIn("set +o history", command)
        self.assertIn("unset HISTFILE", command)

    @staticmethod
    def _read_pty_until(fd, marker, timeout=5):
        data = b""
        deadline = time.monotonic() + timeout
        encoded_marker = marker.encode("ascii")
        while encoded_marker not in data:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(f"PTY não recebeu marcador {marker!r}: {data!r}")
            readable, _, _ = select.select([fd], [], [], remaining)
            if not readable:
                raise AssertionError(f"PTY não recebeu marcador {marker!r}: {data!r}")
            data += os.read(fd, 4096)
        return data

    def test_pty_cleanup_restores_only_captured_echo_and_preserves_other_attrs(self):
        ready_nonce = "1234567890abcdef"
        cleanup_nonce = "abcdef1234567890"
        for initial_echo in (True, False):
            with self.subTest(initial_echo=initial_echo):
                master, slave = pty.openpty()
                slave_path = os.ttyname(slave)
                process = None
                inspect_fd = None
                try:
                    attrs = termios.tcgetattr(slave)
                    if initial_echo:
                        attrs[3] |= termios.ECHO
                    else:
                        attrs[3] &= ~termios.ECHO
                    termios.tcsetattr(slave, termios.TCSANOW, attrs)
                    # bash -s on a tty can start readline, which restores its
                    # own ECHO/IXON at the next prompt and races inspection.
                    # bash -c is noninteractive; read (without -e/-s/-n) gives
                    # explicit gates while the actual helper commands run.
                    script = (
                        MODULE._shell_ready_command(ready_nonce)
                        + " && IFS= read -r __test_gate && "
                        + MODULE._shell_cleanup_command()
                        + "; printf '%s%s%s\\n' 'ADMIN_CLEANUP_' 'DONE_' '"
                        + cleanup_nonce
                        + "'; IFS= read -r __test_hold"
                    )
                    process = subprocess.Popen(
                        ["/bin/bash", "--noprofile", "--norc", "-c", script],
                        stdin=slave,
                        stdout=slave,
                        stderr=slave,
                        close_fds=True,
                        start_new_session=True,
                    )
                    inspect_fd = os.open(slave_path, os.O_RDWR | os.O_NOCTTY)
                    os.close(slave)
                    slave = -1

                    self._read_pty_until(master, "ADMIN_SHELL_READY_" + ready_nonce)

                    mutated = termios.tcgetattr(inspect_fd)
                    mutated[0] ^= termios.IXON
                    mutated[4] = termios.B9600
                    mutated[5] = termios.B9600
                    termios.tcsetattr(inspect_fd, termios.TCSANOW, mutated)
                    mutated = termios.tcgetattr(inspect_fd)

                    os.write(master, b"continue\n")
                    self._read_pty_until(master, "ADMIN_CLEANUP_DONE_" + cleanup_nonce)
                    restored = termios.tcgetattr(inspect_fd)

                    self.assertEqual(bool(restored[3] & termios.ECHO), initial_echo)
                    self.assertEqual(restored[0], mutated[0])
                    self.assertEqual(restored[1], mutated[1])
                    self.assertEqual(restored[2], mutated[2])
                    self.assertEqual(
                        restored[3] & ~termios.ECHO,
                        mutated[3] & ~termios.ECHO,
                    )
                    self.assertEqual(restored[4:6], mutated[4:6])
                    self.assertEqual(restored[6], mutated[6])
                finally:
                    if inspect_fd is not None:
                        os.close(inspect_fd)
                    if slave != -1:
                        os.close(slave)
                    if process is not None and process.poll() is None:
                        os.killpg(process.pid, signal.SIGTERM)
                        try:
                            process.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            os.killpg(process.pid, signal.SIGKILL)
                            process.wait(timeout=2)
                    os.close(master)

    def test_cleanup_ack_is_fragmented_and_echo_cannot_satisfy_it(self):
        nonce = "1234567890abcdef"
        marker = "ADMIN_CLEANUP_DONE_" + nonce
        serial = FakeSerial()
        with mock.patch.object(MODULE, "_new_nonce", return_value=nonce):
            MODULE._restore_shell(serial)
        cleanup_line = serial.sent[0]
        self.assertNotIn(marker, cleanup_line)
        self.assertEqual(serial.cleanup_chunks[0], cleanup_line)
        self.assertEqual("".join(serial.cleanup_chunks[1:]), marker + "\n")
        self.assertEqual(serial.responses, [])

        class EchoOnlyHint:
            def collect_until_any(self, markers, timeout, limit):
                echo = "printf '%s%s%s\\n' 'ADMIN_CLEANUP_' 'DONE_' '" + nonce + "'\n"
                return echo, markers[0]

        with self.assertRaises(MODULE.ProvisionError):
            MODULE._ProtocolReader(EchoOnlyHint()).wait_any([marker], time.monotonic() + 0.02)

    def test_bundle_has_exact_keys_chunks_and_no_password(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.patch_sources(root):
                encoded, digest, bundle = MODULE.build_code_bundle(make_state()["manifest"])
            self.assertEqual(set(bundle), {"guestadmin", "bootstrapnetwork", "manifest.json"})
            self.assertNotIn("super-secret", encoded)
            self.assertNotIn("password", encoded.lower())
            self.assertEqual(len(digest), 64)
            self.assertTrue(all(len(part) <= 1800 for part in MODULE._chunked(encoded)))

    def test_password_stdin_is_one_bounded_json_line(self):
        self.assertEqual(MODULE.read_password_stdin(io.StringIO('{"password":"super-secret"}\n')), "super-secret")
        for raw in (
            '{"password":"x"}',
            '{"password":"x"}\nextra\n',
            '{"password":"x\\n"}\n',
            '{"password":"' + "x" * 4090 + '"}\n',
            '{"password":"a\\u200b"}\n',
        ):
            with self.subTest(raw=raw[:30]), self.assertRaises(MODULE.RefusalError):
                MODULE.read_password_stdin(io.StringIO(raw))

    def test_guest_flags_are_real_and_coherent_and_controls_are_rejected(self):
        checks = {
            "account_verified": True,
            "full_admin": True,
            "authenticated": True,
            "root_disabled": True,
            "ssh_disabled": True,
            "network_unchanged": True,
            "identity_verified": True,
        }
        cases = (
            ("integer flag", "apply", "success_apply", 1, True, 1001),
            ("no-op changed", "apply", "no_op", True, False, 1001),
            ("verify changed", "verify", "verify_ok", True, False, 1001),
            ("creation unchanged", "apply", "admin_created", False, False, 1001),
        )
        for label, operation, result_name, changed, admin_changed, user_id in cases:
            with self.subTest(label=label):
                result = {
                    "status": "ok",
                    "result": result_name,
                    "changed": changed,
                    "admin_changed": admin_changed,
                    "manifestsha": make_state()["manifest_sha256"],
                    "username": "truenas_admin",
                    "user_id": user_id,
                    "product_uuid": MANIFEST["product_uuid"],
                    "checks": checks,
                }
                with self.assertRaises(MODULE.GuestOutputError):
                    MODULE.validate_guest_result(
                        result,
                        operation=operation,
                        manifestsha=make_state()["manifest_sha256"],
                        product_uuid=MANIFEST["product_uuid"],
                        expected_user_id=user_id,
                    )
        with self.assertRaises(MODULE.ProvisionError):
            MODULE._canonical_json({"value": "a\u200b"})
        with self.assertRaises(MODULE.GuestOutputError):
            MODULE._safe_report({"status": "postfailure", "result": "postfailure", "checks": {"x": "\x1b"}})

    def test_initial_postfailure_captures_proven_id_and_verify_preserves_expected_id(self):
        postfailure = {
            "status": "postfailure",
            "result": "postfailure",
            "changed": True,
            "admin_changed": True,
            "user_id": 70,
            "checks": {
                "account_verified": True,
                "full_admin": True,
                "authenticated": False,
                "root_disabled": True,
                "ssh_disabled": True,
                "network_unchanged": True,
                "identity_verified": True,
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = self.write_state(root)
            failed_serial = FakeSerial(user_id=70, rc=41, result_override=postfailure)
            with self.patch_sources(root), mock.patch.object(MODULE.secrets, "token_hex", return_value="1234567890abcdef"), mock.patch.object(MODULE, "_ensure_root"):
                with self.assertRaises(MODULE.GuestOutputError):
                    MODULE.run_admin(
                        state_path,
                        operation="apply",
                        apply=True,
                        console_ready=True,
                        serial_shell=True,
                        runner=FakeRunner(make_state()),
                        serial_factory=lambda vmid: failed_serial,
                    )
            receipt = json.loads((root / "admin-state.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["status"], "attempted")
            self.assertEqual(receipt["user_id"], 70)
            cleanup_line = next(line for line in failed_serial.sent if "ADMIN_CLEANUP_" in line)
            self.assertIn("stty echo", cleanup_line)
            self.assertIn("stty -echo", cleanup_line)
            self.assertNotIn('stty "$__MANUS_ADMIN_STTY"', cleanup_line)

            mismatch_serial = FakeSerial(needs_password=True, user_id=71)
            with self.patch_sources(root), mock.patch.object(MODULE.secrets, "token_hex", return_value="1234567890abcdef"), mock.patch.object(MODULE, "_ensure_root"):
                with self.assertRaises(MODULE.GuestOutputError):
                    MODULE.run_admin(
                        state_path,
                        operation="verify",
                        console_ready=True,
                        serial_shell=True,
                        password_stdin=True,
                        password_stream=io.StringIO('{"password":"recovery-secret"}\n'),
                        runner=FakeRunner(make_state()),
                        serial_factory=lambda vmid: mismatch_serial,
                    )
            receipt = json.loads((root / "admin-state.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["user_id"], 70)

            recovered_serial = FakeSerial(needs_password=True, user_id=70)
            with self.patch_sources(root), mock.patch.object(MODULE.secrets, "token_hex", return_value="1234567890abcdef"), mock.patch.object(MODULE, "_ensure_root"):
                result = MODULE.run_admin(
                    state_path,
                    operation="verify",
                    console_ready=True,
                    serial_shell=True,
                    password_stdin=True,
                    password_stream=io.StringIO('{"password":"recovery-secret"}\n'),
                    runner=FakeRunner(make_state()),
                    serial_factory=lambda vmid: recovered_serial,
                )
            self.assertEqual(result["result"], "admin_verified")

    def test_apply_serial_handshake_secret_after_ready_and_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = self.write_state(root)
            runner = FakeRunner(make_state())
            serial = FakeSerial(needs_password=True)
            with self.patch_sources(root), mock.patch.object(MODULE.secrets, "token_hex", return_value="1234567890abcdef"), mock.patch.object(MODULE, "_ensure_root"):
                result = MODULE.run_admin(
                    state_path,
                    operation="apply",
                    apply=True,
                    console_ready=True,
                    serial_shell=True,
                    password_stdin=True,
                    password_stream=io.StringIO('{"password":"super-secret"}\n'),
                    report_path=root / "report.json",
                    runner=runner,
                    serial_factory=lambda vmid: serial,
                    timeout=30,
                )
            self.assertEqual(result["status"], "ok")
            sent = "".join(serial.sent)
            self.assertNotIn("super-secret", sent.split('{"password":"')[0])
            self.assertIn('{"password":"super-secret"}\n', serial.sent)
            self.assertLess(serial.sent.index('{"password":"super-secret"}\n'), len(serial.sent))
            self.assertIn("stty -g", serial.sent[0])
            self.assertIn("stty -echo", serial.sent[0])
            cleanup_line = next(line for line in serial.sent if "ADMIN_CLEANUP_" in line)
            self.assertIn("stty echo", cleanup_line)
            self.assertIn("stty -echo", cleanup_line)
            self.assertNotIn('stty "$__MANUS_ADMIN_STTY"', cleanup_line)
            self.assertTrue(any("python3 -c" in line for line in serial.sent))
            self.assertTrue(any("--password-stdin" in line for line in serial.sent if line.startswith("python3 /run/")))
            self.assertNotIn("super-secret", serial.sent[0])
            receipt = json.loads((root / "admin-state.json").read_text(encoding="utf-8"))
            self.assertEqual(set(receipt), MODULE.RECEIPT_KEYS)
            self.assertEqual(receipt["status"], "configured")
            self.assertEqual(receipt["username"], "truenas_admin")
            self.assertEqual((root / "admin-state.json").stat().st_mode & 0o777, 0o600)
            self.assertFalse((root / "admin-state.json").is_symlink())
            self.assertNotIn("super-secret", (root / "report.json").read_text(encoding="utf-8"))

    def test_verify_is_read_only_and_noop_rechecks_guest_when_configured(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = self.write_state(root)
            runner = FakeRunner(make_state())
            serial = FakeSerial()
            with self.patch_sources(root), mock.patch.object(MODULE.secrets, "token_hex", return_value="1234567890abcdef"), mock.patch.object(MODULE, "_ensure_root"):
                result = MODULE.run_admin(
                    state_path,
                    operation="verify",
                    console_ready=True,
                    serial_shell=True,
                    runner=runner,
                    serial_factory=lambda vmid: serial,
                )
            self.assertEqual(result["result"], "admin_verified")
            before = dict(runner.config)
            serial.sent.clear()
            serial_again = FakeSerial()
            with self.patch_sources(root), mock.patch.object(MODULE.secrets, "token_hex", return_value="1234567890abcdef"), mock.patch.object(MODULE, "_ensure_root"):
                again = MODULE.run_admin(
                    state_path,
                    operation="apply",
                    apply=True,
                    console_ready=True,
                    serial_shell=True,
                    runner=runner,
                    serial_factory=lambda vmid: serial_again,
                )
            self.assertEqual(again["guest_result"], "no_op")
            self.assertFalse(again["changed"])
            self.assertTrue(serial_again.guest_command_seen)
            self.assertFalse(any(line.startswith('{"password"') for line in serial_again.sent))
            self.assertEqual(runner.config, before)

    def test_timeout_after_guest_command_writes_ambiguous_and_blocks_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = self.write_state(root)
            runner = FakeRunner(make_state())
            serial = FakeSerial(timeout_after_guest=True)
            with self.patch_sources(root), mock.patch.object(MODULE.secrets, "token_hex", return_value="1234567890abcdef"), mock.patch.object(MODULE, "_ensure_root"):
                with self.assertRaises(TimeoutError):
                    MODULE.run_admin(
                        state_path,
                        operation="apply",
                        apply=True,
                        console_ready=True,
                        serial_shell=True,
                        runner=runner,
                        serial_factory=lambda vmid: serial,
                        timeout=1,
                    )
            receipt = json.loads((root / "admin-state.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["status"], "ambiguous")
            self.assertIsNone(receipt["user_id"])
            cleanup_line = next(line for line in serial.sent if "ADMIN_CLEANUP_" in line)
            self.assertIn("stty echo", cleanup_line)
            self.assertIn("stty -echo", cleanup_line)
            self.assertNotIn('stty "$__MANUS_ADMIN_STTY"', cleanup_line)
            self.assertFalse(any(call[0] == "run" for call in runner.calls))
            with mock.patch.object(MODULE.os, "geteuid", return_value=0), self.assertRaises(MODULE.RefusalError):
                MODULE.run_admin(
                    state_path,
                    operation="apply",
                    apply=True,
                    console_ready=True,
                    serial_shell=True,
                    runner=runner,
                    serial_factory=lambda vmid: (_ for _ in ()).throw(AssertionError("retry")),
                )

    def test_symlink_receipt_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = self.write_state(root)
            target = root / "real.json"
            target.write_text("{}", encoding="utf-8")
            (root / "admin-state.json").symlink_to(target)
            with self.assertRaises(MODULE.RefusalError):
                MODULE.read_receipt(root / "admin-state.json")

    def test_report_cannot_overwrite_original_state_before_serial(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = self.write_state(root)
            before = state_path.read_bytes()
            with mock.patch.object(MODULE, "_ensure_root"), self.assertRaises(MODULE.RefusalError):
                MODULE.run_admin(state_path, operation="apply", apply=True,
                                 console_ready=True, serial_shell=True, report_path=state_path,
                                 serial_factory=lambda vmid: self.fail("serial should not open"))
            self.assertEqual(state_path.read_bytes(), before)

    def test_fragmented_rc_waits_for_complete_line(self):
        class FragmentSerial(FakeSerial):
            def collect_until_any(self, markers, timeout, limit):
                value, marker = super().collect_until_any(markers, timeout, limit)
                if "HOST_GUEST_RC_" in value and value.endswith("=0\n"):
                    value = value[:-2]
                    self.responses.insert(0, ("0\n", "\n"))
                return value, marker
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = self.write_state(root)
            serial = FragmentSerial(needs_password=True)
            with self.patch_sources(root), mock.patch.object(MODULE.secrets, "token_hex", return_value="1234567890abcdef"), mock.patch.object(MODULE, "_ensure_root"):
                result = MODULE.run_admin(state_path, operation="apply", apply=True,
                    console_ready=True, serial_shell=True, password_stdin=True,
                    password_stream=io.StringIO('{"password":"super-secret"}\n'),
                    runner=FakeRunner(make_state()), serial_factory=lambda vmid: serial)
            self.assertEqual(result["status"], "ok")


if __name__ == "__main__":
    unittest.main()
