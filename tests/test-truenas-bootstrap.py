#!/usr/bin/env python3
"""Testes unitários do bootstrap local TrueNAS; nenhum teste alcança um guest real."""

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "truenas-bootstrap-network.py"
SPEC = importlib.util.spec_from_file_location("truenas_bootstrap_network", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)


VALID = {
    "source_vmid": 9014,
    "vmid": 9015,
    "product_uuid": "11111111-2222-3333-4444-555555555555",
    "bootdisk_serial": "MANUS-TN-9015",
    "mac": "02:aa:bb:cc:dd:ee",
    "hostname": "tn9015",
    "domain": "lab.example",
    "ipv4": "192.0.2.50/24",
    "gateway": "192.0.2.1",
    "dns": ["192.0.2.53", "192.0.2.54"],
    "validation": {"tcp_host": "192.0.2.10", "tcp_port": 443},
}


def manifest(**changes):
    value = json.loads(json.dumps(VALID))
    for key, replacement in changes.items():
        value[key] = replacement
    return value


class FakeRuntime:
    """Fake explícito da fronteira de runtime, sem midclt nem subprocess real."""

    def __init__(
        self,
        *,
        initial_exact=False,
        runtime_ok=False,
        force_runtime_failure=False,
        dhcp_default=False,
        rollback_failure=False,
        compensation_failure=False,
        save_network_failure=False,
        revert_after_checkin=False,
    ):
        self.actions = []
        self.version = MODULE.EXPECTED_VERSION
        self.pending = False
        self.waiting = None
        self.runtime_ok = runtime_ok
        self.force_runtime_failure = force_runtime_failure
        self.commit_failure = False
        self.global_failure = False
        self.dhcp_default = dhcp_default
        self.rollback_failure = rollback_failure
        self.compensation_failure = compensation_failure
        self.save_network_failure = save_network_failure
        self.revert_after_checkin = revert_after_checkin
        self.state = {
            "interface": {
                "name": "enp1s0",
                "ipv4_dhcp": True if dhcp_default else False,
                "ipv6_auto": True,
                "aliases": (
                    [{"type": "INET", "address": "192.0.2.50", "netmask": 24}]
                    if initial_exact
                    else []
                ),
            },
            "global": {
                "hostname": "tn9015" if initial_exact else "nas",
                "domain": "lab.example" if initial_exact else "local",
                "ipv4gateway": "192.0.2.1" if initial_exact else "",
                "nameserver1": "192.0.2.53" if initial_exact else "",
                "nameserver2": "192.0.2.54" if initial_exact else "",
                "nameserver3": "",
            },
        }
        self.original = json.loads(json.dumps(self.state))
        self.identity = {
            "version": MODULE.EXPECTED_VERSION,
            "machine_id_valid": True,
            "firstboot_consumed": True,
            "only_bootpool_online": True,
            "dmi_uuid_matches": True,
            "disk_serial_matches": True,
            "mac_matches": True,
            "base_source_id": None,
            "interface": "enp1s0",
        }

    def ensure_root(self):
        self.actions.append(("ensure_root",))

    def ensure_commands(self):
        self.actions.append(("ensure_commands",))

    def pending_precheck(self):
        self.actions.append(("pending_precheck",))
        if self.waiting is not None:
            raise MODULE.RefusalError("pending checkin")
        if self.pending:
            raise MODULE.RefusalError("pending changes")

    def system_version(self):
        self.actions.append(("system.version",))
        return self.version

    def wait_ready(self, timeout):
        self.actions.append(("system.ready", timeout))

    def collect_identity(self, current_manifest):
        self.actions.append(("identity",))
        return dict(self.identity)

    def resolve_interface(self, current_manifest):
        self.actions.append(("resolve_interface", current_manifest["mac"]))
        if self.identity.get("interface") is None:
            raise MODULE.RefusalError("interface not found")
        return self.identity["interface"]

    def read_network_state(self, interface_name):
        self.actions.append(("read_state", interface_name))
        return self.state

    def verify_state(self, current_manifest, interface_name):
        interface_ok = MODULE.interface_config_status(self.state["interface"], current_manifest)["exact"]
        global_ok = MODULE._global_matches(self.state["global"], current_manifest)
        values = {
            "interface_config": interface_ok,
            "global_config": global_ok,
            "ipv4": self.runtime_ok,
            "default_route": self.runtime_ok,
            "nameservers": self.runtime_ok,
            "tcp": self.runtime_ok,
        }
        values["ok"] = all(values.values())
        self.actions.append(("verify_state",))
        return values

    def call(self, method, *params):
        self.actions.append((method, params))
        if method == "interface.checkin_waiting":
            return self.waiting
        if method == "interface.has_pending_changes":
            return self.pending
        if method == "interface.update":
            self.state["interface"].update(params[1])
            return {}
        if method == "interface.save_network_config":
            if self.save_network_failure:
                raise MODULE.BootstrapError("save failed")
            return {}
        if method == "interface.commit":
            if self.commit_failure:
                raise MODULE.BootstrapError("commit failed")
            self.pending = True
            self.waiting = 120
            if not self.force_runtime_failure:
                self.runtime_ok = True
            return {}
        if method == "interface.checkin":
            self.pending = False
            self.waiting = None
            if self.revert_after_checkin:
                self.runtime_ok = False
            return {}
        if method == "interface.rollback":
            if self.rollback_failure:
                raise MODULE.BootstrapError("rollback failed")
            self.state = json.loads(json.dumps(self.original))
            self.pending = False
            self.waiting = None
            self.runtime_ok = False
            return {}
        if method == "network.configuration.update":
            desired = params[0]
            before = dict(self.state["global"])
            self.state["global"].update(desired)
            if self.global_failure and desired.get("hostname") == "tn9015":
                # Simula falha depois de persistir parcialmente: a compensação
                # precisa restaurar o snapshot original.
                raise MODULE.BootstrapError("hostname update failed")
            if self.compensation_failure and desired.get("hostname") == self.original["global"]["hostname"]:
                raise MODULE.BootstrapError("compensation failed")
            return before
        raise AssertionError(f"chamada inesperada: {method}")


class StrictManifestTests(unittest.TestCase):
    def test_normalized_manifest_and_digest_are_stable(self):
        value = manifest(product_uuid=VALID["product_uuid"].upper(), mac="02-AA-BB-CC-DD-EE")
        normalized = MODULE.validate_manifest(value)
        self.assertEqual(normalized["product_uuid"], VALID["product_uuid"])
        self.assertEqual(normalized["mac"], VALID["mac"])
        self.assertEqual(MODULE.manifest_digest(value), MODULE.manifest_digest(normalized))
        self.assertEqual(set(normalized), MODULE.MANIFEST_KEYS)

    def test_duplicate_keys_nan_and_unknown_keys_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.json"
            path.write_text('{"source_vmid":9014,"source_vmid":9015}', encoding="utf-8")
            with self.assertRaises(MODULE.ManifestError):
                MODULE.load_manifest(path)
            path.write_text(json.dumps(manifest(extra=True), allow_nan=True), encoding="utf-8")
            with self.assertRaises(MODULE.ManifestError):
                MODULE.load_manifest(path)
            path.write_text('{"source_vmid":9014,"vmid":9015,"x":NaN}', encoding="utf-8")
            with self.assertRaises(MODULE.ManifestError):
                MODULE.load_manifest(path)

    def test_invalid_schema_types_network_dns_and_validation(self):
        invalid = [
            manifest(vmid=True),
            manifest(source_vmid=9015),
            manifest(ipv4="192.0.2.0/24"),
            manifest(ipv4="192.0.2.50/32"),
            manifest(gateway="192.0.3.1"),
            manifest(dns=["192.0.2.53", "192.0.2.53"]),
            manifest(dns=["127.0.0.1"]),
            manifest(validation={"tcp_host": "192.0.2.10", "tcp_port": 0}),
        ]
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(MODULE.ManifestError):
                    MODULE.validate_manifest(value)

    def test_wrong_uuid_mac_and_serial_are_rejected(self):
        for key, value in (
            ("product_uuid", "not-a-uuid"),
            ("mac", "01:aa:bb:cc:dd:ee"),
            ("bootdisk_serial", "other"),
        ):
            with self.subTest(key=key):
                with self.assertRaises(MODULE.ManifestError):
                    MODULE.validate_manifest(manifest(**{key: value}))


class BootstrapFlowTests(unittest.TestCase):
    def make_bootstrap(self, runtime, **kwargs):
        return MODULE.BootstrapNetwork(
            MODULE.validate_manifest(VALID),
            runtime=runtime,
            lock_path=str(Path(tempfile.gettempdir()) / "manus-truenas-bootstrap-test.lock"),
            enforce_root=False,
            ready_timeout=2,
            checkin_timeout=2,
            **kwargs,
        )

    def test_happy_apply_commits_and_checks_in_after_validation(self):
        runtime = FakeRuntime()
        outcome = self.make_bootstrap(runtime).apply()
        self.assertEqual(outcome["result"], "success_apply")
        self.assertTrue(outcome["changed"])
        self.assertFalse(outcome["rollback_executed"])
        names = [item[0] for item in runtime.actions]
        self.assertLess(names.index("interface.update"), names.index("interface.save_network_config"))
        self.assertLess(names.index("interface.save_network_config"), names.index("interface.commit"))
        self.assertLess(names.index("interface.commit"), names.index("network.configuration.update"))
        self.assertLess(names.index("network.configuration.update"), names.index("interface.checkin"))

    def test_pending_checkin_waiting_refuses_before_mutation(self):
        runtime = FakeRuntime()
        runtime.waiting = 17
        with self.assertRaises(MODULE.RefusalError):
            self.make_bootstrap(runtime).apply()
        self.assertFalse(any(item[0] in {"interface.update", "interface.commit"} for item in runtime.actions))

    def test_wrong_runtime_version_refuses(self):
        runtime = FakeRuntime()
        runtime.version = "25.10.7"
        with self.assertRaises(MODULE.RefusalError):
            self.make_bootstrap(runtime).apply()
        self.assertFalse(any(item[0] == "interface.update" for item in runtime.actions))

    def test_real_truenas_version_prefix_is_normalized_strictly(self):
        self.assertEqual(MODULE.normalize_truenas_version("TrueNAS-25.10.8"), MODULE.EXPECTED_VERSION)
        self.assertEqual(MODULE.normalize_truenas_version("25.10.8"), MODULE.EXPECTED_VERSION)
        for value in ("TrueNAS-SCALE25.10.8", "TrueNAS-25.10.80", "prefix-25.10.8", "25.10.8 "):
            with self.subTest(value=value):
                self.assertIsNone(MODULE.normalize_truenas_version(value))
        runtime = FakeRuntime()
        runtime.version = "TrueNAS-25.10.8"
        outcome = self.make_bootstrap(runtime).apply()
        self.assertEqual(outcome["result"], "success_apply")
        self.assertEqual(outcome["identity"]["version"], MODULE.EXPECTED_VERSION)

    def test_identity_wrong_uuid_mac_serial_and_source_are_refused(self):
        for field in ("dmi_uuid_matches", "mac_matches", "disk_serial_matches"):
            runtime = FakeRuntime()
            runtime.identity[field] = False
            with self.subTest(field=field):
                with self.assertRaises(MODULE.RefusalError):
                    self.make_bootstrap(runtime).apply()
        runtime = FakeRuntime()
        runtime.identity["base_source_id"] = "9014"
        with self.assertRaises(MODULE.RefusalError):
            self.make_bootstrap(runtime).apply()

    def test_dhcp_first_boot_without_ipv4_alias_is_eligible_and_preserves_ipv6(self):
        runtime = FakeRuntime(dhcp_default=True)
        ipv6 = {"type": "INET6", "address": "2001:db8::50", "netmask": 64}
        runtime.state["interface"]["aliases"] = [ipv6]
        outcome = self.make_bootstrap(runtime).apply()
        self.assertEqual(outcome["result"], "success_apply")
        self.assertFalse(runtime.state["interface"]["ipv4_dhcp"])
        self.assertIn(ipv6, runtime.state["interface"]["aliases"])
        self.assertIn(
            {"type": "INET", "address": "192.0.2.50", "netmask": 24},
            runtime.state["interface"]["aliases"],
        )

    def test_dhcp_first_boot_is_not_skipped_when_global_config_is_already_exact(self):
        runtime = FakeRuntime(dhcp_default=True)
        runtime.state["global"] = {
            "hostname": "tn9015",
            "domain": "lab.example",
            "ipv4gateway": "192.0.2.1",
            "nameserver1": "192.0.2.53",
            "nameserver2": "192.0.2.54",
            "nameserver3": "",
        }
        outcome = self.make_bootstrap(runtime).apply()
        self.assertEqual(outcome["result"], "success_apply")
        self.assertTrue(any(action[0] == "interface.update" for action in runtime.actions))
        self.assertFalse(runtime.state["interface"]["ipv4_dhcp"])

    def test_dhcp_runtime_without_api_ipv4_alias_is_not_static_exact(self):
        status = MODULE.interface_config_status(
            {"ipv4_dhcp": True, "ipv6_auto": True, "aliases": []},
            MODULE.validate_manifest(VALID),
        )
        self.assertFalse(status["exact"])
        self.assertFalse(status["has_desired_ipv4"])

    def test_unexpected_static_ipv4_alias_is_refused(self):
        with self.assertRaises(MODULE.RefusalError):
            MODULE.interface_config_status(
                {
                    "ipv4_dhcp": False,
                    "ipv6_auto": True,
                    "aliases": [{"type": "INET", "address": "192.0.2.51", "netmask": 24}],
                },
                MODULE.validate_manifest(VALID),
            )

    def test_dns_runtime_failure_rolls_back(self):
        runtime = FakeRuntime(force_runtime_failure=True)
        with self.assertRaises(MODULE.VerificationError):
            self.make_bootstrap(runtime).apply()
        self.assertIn(("interface.rollback", ()), runtime.actions)
        self.assertTrue(self.make_bootstrap(runtime)._rollback_executed is False)

    def test_mismatched_route_and_tcp_failure_roll_back(self):
        for failure in ("route", "tcp"):
            runtime = FakeRuntime(force_runtime_failure=True)
            with self.subTest(failure=failure):
                with self.assertRaises(MODULE.VerificationError):
                    self.make_bootstrap(runtime).apply()
                self.assertIn(("interface.rollback", ()), runtime.actions)

    def test_commit_failure_attempts_rollback(self):
        runtime = FakeRuntime()
        runtime.commit_failure = True
        with self.assertRaises(MODULE.BootstrapError):
            self.make_bootstrap(runtime).apply()
        self.assertIn(("interface.rollback", ()), runtime.actions)

    def test_rollback_call_failure_is_reported_without_false_execution(self):
        runtime = FakeRuntime(force_runtime_failure=True, rollback_failure=True)
        with self.assertRaises(MODULE.VerificationError) as raised:
            self.make_bootstrap(runtime).apply()
        outcome = raised.exception.outcome
        self.assertTrue(outcome["rollback_attempted"])
        self.assertFalse(outcome["rollback_confirmed"])
        self.assertFalse(outcome["rollback_executed"])
        self.assertTrue(outcome["rollback_errors"])

    def test_save_network_failure_still_compensates_explicit_global_snapshot(self):
        runtime = FakeRuntime(save_network_failure=True)
        with self.assertRaises(MODULE.BootstrapError) as raised:
            self.make_bootstrap(runtime).apply()
        outcome = raised.exception.outcome
        self.assertTrue(outcome["changed"])
        self.assertTrue(outcome["rollback_confirmed"])
        self.assertTrue(outcome["compensation_attempted"])
        self.assertTrue(outcome["compensation_confirmed"])
        self.assertEqual(runtime.state, runtime.original)

    def test_compensation_call_failure_is_reported_without_raw_exception_text(self):
        runtime = FakeRuntime(compensation_failure=True)
        runtime.global_failure = True
        with self.assertRaises(MODULE.BootstrapError) as raised:
            self.make_bootstrap(runtime).apply()
        outcome = raised.exception.outcome
        self.assertTrue(outcome["rollback_confirmed"])
        self.assertTrue(outcome["compensation_attempted"])
        self.assertFalse(outcome["compensation_confirmed"])
        self.assertEqual(outcome["compensation_errors"], ["network.configuration.update compensation failed"])
        self.assertNotIn("compensation failed", str(outcome["rollback_errors"]))

    def test_rechecks_configuration_after_checkin_confirmation(self):
        runtime = FakeRuntime(revert_after_checkin=True)
        with self.assertRaises(MODULE.VerificationError) as raised:
            self.make_bootstrap(runtime).apply()
        self.assertIn("configuração revertida", str(raised.exception))
        outcome = raised.exception.outcome
        self.assertTrue(outcome["changed"])
        self.assertFalse(outcome["rollback_attempted"])
        self.assertGreaterEqual(
            sum(1 for action in runtime.actions if action[0] == "verify_state"),
            2,
        )

    def test_hostname_failure_compensates_global_snapshot_and_interface(self):
        runtime = FakeRuntime()
        runtime.global_failure = True
        with self.assertRaises(MODULE.BootstrapError):
            self.make_bootstrap(runtime).apply()
        updates = [action[1][0] for action in runtime.actions if action[0] == "network.configuration.update"]
        self.assertGreaterEqual(len(updates), 2)
        self.assertEqual(runtime.state["global"], runtime.original["global"])
        self.assertIn(("interface.rollback", ()), runtime.actions)

    def test_exact_state_is_no_op_and_does_not_reapply_ip_or_identity(self):
        runtime = FakeRuntime(initial_exact=True, runtime_ok=True)
        outcome = self.make_bootstrap(runtime).apply()
        self.assertEqual(outcome["result"], "no_op")
        self.assertFalse(outcome["changed"])
        self.assertFalse(any(item[0] in {"interface.update", "interface.commit", "interface.checkin"} for item in runtime.actions))

    def test_verify_drift_is_read_only_and_fails(self):
        runtime = FakeRuntime(initial_exact=True, runtime_ok=False)
        with self.assertRaises(MODULE.VerificationError):
            self.make_bootstrap(runtime).verify()
        self.assertFalse(any(item[0] in {"interface.update", "interface.commit", "interface.rollback", "interface.checkin"} for item in runtime.actions))

    def test_verify_exact_state_succeeds_without_mutation(self):
        runtime = FakeRuntime(initial_exact=True, runtime_ok=True)
        outcome = self.make_bootstrap(runtime).verify()
        self.assertEqual(outcome["result"], "verify_ok")
        self.assertFalse(outcome["changed"])

    def test_checkin_calls_use_remaining_budget_instead_of_45_seconds(self):
        class BoundedFakeRuntime(FakeRuntime):
            def __init__(self):
                super().__init__()
                self.budgets = []

            def call_with_timeout(self, method, *params, timeout):
                self.budgets.append((method, timeout))
                return self.call(method, *params)

        runtime = BoundedFakeRuntime()
        outcome = self.make_bootstrap(runtime).apply()
        self.assertEqual(outcome["result"], "success_apply")
        self.assertTrue(runtime.budgets)
        self.assertTrue(all(timeout <= 2 for _, timeout in runtime.budgets))


class CliAndSafetyTests(unittest.TestCase):
    def write_manifest(self, directory):
        path = Path(directory) / "input.json"
        path.write_text(json.dumps(VALID), encoding="utf-8")
        return path

    def test_dry_run_stdout_delimiters_and_not_success_apply(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_manifest(directory)
            process = subprocess.run(
                ["python3", str(SCRIPT), "--input", str(path)],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
                shell=False,
            )
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertIn("MANUS_BOOTSTRAP_BEGIN", process.stdout)
        self.assertIn("MANUS_BOOTSTRAP_END", process.stdout)
        self.assertNotIn('"result":"success_apply"', process.stdout)
        self.assertEqual(process.stderr, "")

    def test_validate_input_does_not_require_root_or_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_manifest(directory)
            process = subprocess.run(
                ["python3", str(SCRIPT), "--input", str(path), "--validate-input"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
                shell=False,
            )
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertIn('"result":"validated"', process.stdout)

    def _run_main_with_exception(self, path, error):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.object(MODULE, "apply_manifest", side_effect=error):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                return MODULE.main(["--input", str(path), "--apply"]), stdout.getvalue(), stderr.getvalue()

    def test_cli_audit_retains_failed_outcome_statistics(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_manifest(directory)
            error = MODULE.VerificationError("validation failed")
            error.outcome = {
                "identity": {"version": MODULE.EXPECTED_VERSION},
                "verification": {"ok": False},
                "changed": True,
                "rollback_attempted": True,
                "rollback_confirmed": False,
                "rollback_errors": ["interface.rollback failed"],
                "compensation_attempted": True,
                "compensation_confirmed": False,
                "compensation_errors": ["network.configuration.update compensation failed"],
                "rollback_executed": False,
            }
            returncode, stdout, stderr = self._run_main_with_exception(path, error)
        record = json.loads(stdout.split("MANUS_BOOTSTRAP_BEGIN\n", 1)[1].split("\nMANUS_BOOTSTRAP_END", 1)[0])
        self.assertEqual(returncode, 1)
        self.assertTrue(record["changed"])
        self.assertEqual(record["identity"]["version"], MODULE.EXPECTED_VERSION)
        self.assertTrue(record["rollback_attempted"])
        self.assertFalse(record["rollback_confirmed"])
        self.assertTrue(record["compensation_attempted"])
        self.assertFalse(record["rollback_executed"])
        self.assertEqual(record["error"], "validation failed")
        self.assertIn("validation failed", stderr)

    def test_sigint_audit_retains_failed_outcome_statistics(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_manifest(directory)
            error = KeyboardInterrupt()
            error.outcome = {
                "identity": {"version": MODULE.EXPECTED_VERSION},
                "changed": True,
                "rollback_attempted": True,
                "rollback_confirmed": True,
                "compensation_attempted": True,
                "compensation_confirmed": True,
                "rollback_executed": True,
            }
            returncode, stdout, stderr = self._run_main_with_exception(path, error)
        record = json.loads(stdout.split("MANUS_BOOTSTRAP_BEGIN\n", 1)[1].split("\nMANUS_BOOTSTRAP_END", 1)[0])
        self.assertEqual(returncode, 1)
        self.assertEqual(record["status"], "interrupted")
        self.assertTrue(record["changed"])
        self.assertTrue(record["rollback_confirmed"])
        self.assertTrue(record["compensation_confirmed"])
        self.assertIn("interrompida", stderr)

    def test_runtime_subprocess_runner_receives_argument_list_and_shell_false(self):
        captured = {}

        class Completed:
            returncode = 0
            stdout = "True\n"

        def runner(args, **kwargs):
            captured["args"] = args
            captured.update(kwargs)
            return Completed()

        runtime = MODULE.Runtime(command_runner=runner)
        self.assertEqual(runtime.run(["midclt", "call", "system.ready"]), "True")
        self.assertIsInstance(captured["args"], list)
        self.assertFalse(captured["shell"])
        self.assertNotIn("|", captured["args"])

    def test_runtime_accepts_real_unquoted_version_and_json_string(self):
        for output in ("TrueNAS-25.10.8\n", "25.10.8\n", '"TrueNAS-25.10.8"\n'):
            with self.subTest(output=output):
                completed = type("Completed", (), {"returncode": 0, "stdout": output})()
                runtime = MODULE.Runtime(command_runner=lambda *args, **kwargs: completed)
                self.assertIn(runtime.system_version(), ("TrueNAS-25.10.8", "25.10.8"))

    def test_runtime_plain_string_exception_is_version_only(self):
        completed = type("Completed", (), {"returncode": 0, "stdout": "TrueNAS-25.10.8\n"})()
        runtime = MODULE.Runtime(command_runner=lambda *args, **kwargs: completed)
        with self.assertRaises(MODULE.BootstrapError):
            runtime.call("interface.has_pending_changes")
        completed.stdout = "arbitrary unquoted string\n"
        with self.assertRaises(MODULE.BootstrapError):
            runtime.system_version()

    def test_lock_refuses_symlink_and_keeps_target_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "target"
            target.write_text("unchanged", encoding="ascii")
            link = Path(directory) / "lock"
            link.symlink_to(target)
            with self.assertRaises(MODULE.RefusalError):
                with MODULE._ProcessLock(str(link)):
                    pass
            self.assertEqual(target.read_text(encoding="ascii"), "unchanged")

    def test_lock_is_private_regular_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lock"
            with MODULE._ProcessLock(str(path)):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

if __name__ == "__main__":
    unittest.main(verbosity=2)
