#!/usr/bin/env python3
"""Testes unitários do bootstrap administrativo; nenhum teste alcança guest real."""

from __future__ import annotations

import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "truenas-bootstrap-admin.py"
SPEC = importlib.util.spec_from_file_location("truenas_bootstrap_admin", SCRIPT)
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

CONTRACT = {
    "user.setup_local_administrator": {
        "accepts": [
            {
                "_name_": "username",
                "title": "username",
                "type": "string",
                "enum": ["root", "truenas_admin"],
            },
            {"_name_": "password", "title": "password", "type": "string"},
            {
                "_name_": "options",
                "title": "options",
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "ec2": {
                        "_name_": "ec2",
                        "title": "ec2",
                        "anyOf": [{"type": "object"}, {"type": "null"}],
                    }
                },
            },
        ],
        "returns": [{"_name_": "result", "title": "result", "type": "null"}],
        "no_auth_required": True,
        "pass_application": True,
        "require_websocket": True,
    }
}


def manifest(**changes):
    value = json.loads(json.dumps(VALID))
    value.update(changes)
    return value


class FakeRuntime:
    def __init__(
        self,
        *,
        existing=False,
        auth_ok=True,
        setup_contract=None,
        network_changes_after_setup=False,
        identity_changes_after_setup=False,
        ssh_changes_after_setup=False,
    ):
        self.actions = []
        self.existing = existing
        self.auth_ok = auth_ok
        self.setup_contract = setup_contract if setup_contract is not None else CONTRACT
        self.setup_calls = 0
        self.passwords = []
        self.ssh = {"service": "ssh", "enable": False, "state": "STOPPED"}
        self.network_changes_after_setup = network_changes_after_setup
        self.identity_changes_after_setup = identity_changes_after_setup
        self.ssh_changes_after_setup = ssh_changes_after_setup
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
        self.root = {
            "id": 1,
            "uid": 0,
            "username": "root",
            "builtin": True,
            "password_disabled": True,
            "locked": False,
            "roles": ["FULL_ADMIN"],
            "ssh_password_enabled": False,
        }
        self.admin = (
            {
                "id": 42,
                "uid": 950,
                "username": MODULE.ADMIN_USERNAME,
                "builtin": False,
                "password_disabled": False,
                "locked": False,
                "roles": ["FULL_ADMIN"],
                "ssh_password_enabled": False,
            }
            if existing
            else None
        )

    def ensure_root(self):
        self.actions.append(("ensure_root",))

    def collect_identity(self, current_manifest):
        self.actions.append(("collect_identity",))
        value = dict(self.identity)
        if self.setup_calls and self.identity_changes_after_setup:
            value["interface"] = "enp9s9"
        return value

    def resolve_interface(self, current_manifest):
        self.actions.append(("resolve_interface",))
        return "enp1s0"

    def read_network_state(self, interface_name):
        self.actions.append(("read_network_state", interface_name))
        state = {"interface": {"name": interface_name}, "global": {}}
        if self.setup_calls and self.network_changes_after_setup:
            state["global"] = {"changed": True}
        return state

    def verify_state(self, current_manifest, interface_name):
        self.actions.append(("verify_state", interface_name))
        value = {
            "interface_config": True,
            "global_config": True,
            "ipv4": True,
            "default_route": True,
            "nameservers": True,
            "tcp": True,
            "ok": True,
        }
        if self.setup_calls and self.network_changes_after_setup:
            value["global_config"] = False
            value["ok"] = False
        return value

    def service_state(self):
        self.actions.append(("service.query", (["service", "=", "ssh"],)))
        value = dict(self.ssh)
        if self.setup_calls and self.ssh_changes_after_setup:
            value.update({"enable": True, "state": "RUNNING"})
        return value

    def _accounts(self):
        return [self.root] + ([self.admin] if self.admin is not None else [])

    def call(self, method, *params):
        self.actions.append((method, params))
        if method == "user.has_local_administrator_set_up":
            return self.admin is not None
        if method == "user.query":
            return [dict(item) for item in self._accounts()]
        if method == "core.get_methods":
            return self.setup_contract
        if method == "user.setup_local_administrator":
            self.setup_calls += 1
            self.passwords.append(params[1])
            self.assert_setup_params(params)
            self.admin = {
                "id": 42,
                "uid": 950,
                "username": MODULE.ADMIN_USERNAME,
                "builtin": False,
                "password_disabled": False,
                "locked": False,
                "roles": ["FULL_ADMIN"],
                "ssh_password_enabled": False,
            }
            return None
        raise AssertionError("unexpected API method: " + method)

    @staticmethod
    def assert_setup_params(params):
        assert params[0] == MODULE.ADMIN_USERNAME
        assert params[2] == {}

    def authenticate(self, password):
        self.actions.append(("authenticate",))
        if not self.auth_ok or password != "correct-secret":
            raise MODULE.VerificationError("autenticação API recusada")
        return {"response_type": "SUCCESS", "pw_name": MODULE.ADMIN_USERNAME, "roles": ["FULL_ADMIN"]}


class AdminFlowTests(unittest.TestCase):
    def make_admin(self, runtime, expected=None):
        return MODULE.BootstrapAdmin(
            MODULE.validate_manifest(VALID),
            runtime,
            expected_user_id=expected,
            enforce_root=False,
        )

    def password_input(self, password="correct-secret"):
        return io.StringIO(json.dumps({"password": password}) + "\n")

    def test_manifest_reuses_exact_network_validator(self):
        normalized = MODULE.validate_manifest(manifest(mac="02-AA-BB-CC-DD-EE"))
        self.assertEqual(normalized["mac"], "02:aa:bb:cc:dd:ee")
        with self.assertRaises(MODULE.ManifestError):
            MODULE.validate_manifest(manifest(vmid=True))

    def test_apply_absent_setup_once_with_exact_options_and_auth(self):
        runtime = FakeRuntime()
        output = io.StringIO()
        outcome = self.make_admin(runtime).apply(
            input_stream=self.password_input(),
            output_stream=output,
            password_stdin=True,
            nonce="abc123",
        )
        self.assertEqual(outcome["result"], "success_apply")
        self.assertTrue(outcome["changed"])
        self.assertTrue(outcome["admin_changed"])
        self.assertEqual(runtime.setup_calls, 1)
        self.assertEqual(runtime.passwords, ["correct-secret"])
        self.assertIn("ADMIN_PASSWORD_READY_abc123\n", output.getvalue())
        self.assertNotIn("correct-secret", output.getvalue())

    def test_existing_matching_admin_is_noop_without_password_or_setup(self):
        runtime = FakeRuntime(existing=True)
        output = io.StringIO()
        outcome = self.make_admin(runtime, expected=42).apply(
            input_stream=io.StringIO('{"password":"must-not-read"}\n'),
            output_stream=output,
            password_stdin=True,
            nonce="abc123",
        )
        self.assertEqual(outcome["result"], "no_op")
        self.assertFalse(outcome["changed"])
        self.assertEqual(runtime.setup_calls, 0)
        self.assertNotIn("ADMIN_PASSWORD_READY", output.getvalue())
        self.assertNotIn("authenticate", [item[0] for item in runtime.actions])

    def test_existing_admin_without_expected_id_refuses_before_ready(self):
        runtime = FakeRuntime(existing=True)
        output = io.StringIO()
        with self.assertRaises(MODULE.RefusalError):
            self.make_admin(runtime).apply(
                input_stream=self.password_input(),
                output_stream=output,
                password_stdin=True,
                nonce="abc123",
            )
        self.assertEqual(runtime.setup_calls, 0)
        self.assertNotIn("ADMIN_PASSWORD_READY", output.getvalue())

    def test_verify_requires_secret_and_does_not_mutate(self):
        runtime = FakeRuntime(existing=True)
        outcome = self.make_admin(runtime, expected=42).verify(
            input_stream=self.password_input(),
            output_stream=io.StringIO(),
            password_stdin=True,
            nonce="abc123",
        )
        self.assertEqual(outcome["result"], "verify_ok")
        self.assertFalse(outcome["changed"])
        names = [item[0] for item in runtime.actions]
        self.assertIn("authenticate", names)
        self.assertNotIn("user.setup_local_administrator", names)
        self.assertNotIn("user.update", names)
        self.assertNotIn("user.reset_password", names)

    def test_verify_missing_password_flag_refuses_without_ready(self):
        runtime = FakeRuntime(existing=True)
        output = io.StringIO()
        with self.assertRaises(MODULE.RefusalError):
            self.make_admin(runtime, expected=42).verify(
                input_stream=self.password_input(),
                output_stream=output,
                password_stdin=False,
                nonce="abc123",
            )
        self.assertNotIn("ADMIN_PASSWORD_READY", output.getvalue())
        self.assertNotIn("authenticate", [item[0] for item in runtime.actions])

    def test_apply_missing_password_flag_never_calls_setup(self):
        runtime = FakeRuntime()
        with self.assertRaises(MODULE.RefusalError):
            self.make_admin(runtime).apply(
                input_stream=self.password_input(),
                output_stream=io.StringIO(),
                password_stdin=False,
                nonce="abc123",
            )
        self.assertEqual(runtime.setup_calls, 0)

    def test_secret_line_is_strict_and_bounded(self):
        runtime = FakeRuntime()
        output = io.StringIO()
        with self.assertRaises(MODULE.RefusalError):
            self.make_admin(runtime).apply(
                input_stream=io.StringIO('{"password":"x","extra":1}\n'),
                output_stream=output,
                password_stdin=True,
                nonce="abc123",
            )
        self.assertEqual(runtime.setup_calls, 0)
        runtime = FakeRuntime()
        too_long = json.dumps({"password": "x" * 4090}) + "\n"
        with self.assertRaises(MODULE.RefusalError):
            self.make_admin(runtime).apply(
                input_stream=io.StringIO(too_long),
                output_stream=io.StringIO(),
                password_stdin=True,
                nonce="abc123",
            )
        self.assertEqual(runtime.setup_calls, 0)

    def test_bad_secret_is_postfailure_with_safe_receipt(self):
        runtime = FakeRuntime(auth_ok=False)
        secret = "not-the-secret"
        error_output = io.StringIO()
        with self.assertRaises(MODULE.VerificationError) as raised:
            self.make_admin(runtime).apply(
                input_stream=self.password_input(secret),
                output_stream=error_output,
                password_stdin=True,
                nonce="abc123",
            )
        self.assertTrue(raised.exception.outcome["admin_changed"])
        self.assertTrue(raised.exception.outcome["changed"])
        self.assertNotIn(secret, json.dumps(raised.exception.outcome))
        self.assertNotIn(secret, error_output.getvalue())
        self.assertEqual(runtime.setup_calls, 1)

    def test_post_setup_failure_is_changed_and_has_no_rollback(self):
        runtime = FakeRuntime()
        original_call = runtime.call

        def setup_without_account(method, *params):
            if method == "user.setup_local_administrator":
                runtime.setup_calls += 1
                runtime.passwords.append(params[1])
                return None
            return original_call(method, *params)

        runtime.call = setup_without_account
        with self.assertRaises(MODULE.PostFailureError) as raised:
            self.make_admin(runtime).apply(
                input_stream=self.password_input(),
                output_stream=io.StringIO(),
                password_stdin=True,
                nonce="abc123",
            )
        self.assertTrue(raised.exception.outcome["admin_changed"])
        self.assertFalse(any(item[0] in {"user.reset", "user.update"} for item in runtime.actions))

    def test_contract_drift_refuses_before_ready_and_setup(self):
        bad_contract = json.loads(json.dumps(CONTRACT))
        bad_contract["user.setup_local_administrator"]["returns"] = "object"
        runtime = FakeRuntime(setup_contract=bad_contract)
        output = io.StringIO()
        with self.assertRaises(MODULE.RefusalError):
            self.make_admin(runtime).apply(
                input_stream=self.password_input(),
                output_stream=output,
                password_stdin=True,
                nonce="abc123",
            )
        self.assertEqual(runtime.setup_calls, 0)
        self.assertNotIn("ADMIN_PASSWORD_READY", output.getvalue())

    def test_root_enabled_refuses_before_setup(self):
        runtime = FakeRuntime()
        runtime.root["password_disabled"] = False
        with self.assertRaises(MODULE.RefusalError):
            self.make_admin(runtime).apply(
                input_stream=self.password_input(),
                output_stream=io.StringIO(),
                password_stdin=True,
                nonce="abc123",
            )
        self.assertEqual(runtime.setup_calls, 0)

    def test_unexpected_full_admin_refuses(self):
        runtime = FakeRuntime()
        runtime.admin = {
            "id": 77,
            "uid": 951,
            "username": "operator",
            "builtin": False,
            "password_disabled": False,
            "locked": False,
            "roles": ["FULL_ADMIN"],
            "ssh_password_enabled": False,
        }
        with self.assertRaises(MODULE.RefusalError):
            self.make_admin(runtime).apply(
                input_stream=self.password_input(),
                output_stream=io.StringIO(),
                password_stdin=True,
                nonce="abc123",
            )
        self.assertEqual(runtime.setup_calls, 0)

    def test_wrong_identity_version_refuses_before_account_query(self):
        runtime = FakeRuntime()
        runtime.identity["version"] = "25.10.7"
        with self.assertRaises(MODULE.RefusalError):
            self.make_admin(runtime).apply(
                input_stream=self.password_input(),
                output_stream=io.StringIO(),
                password_stdin=True,
                nonce="abc123",
            )
        self.assertFalse(any(item[0] == "user.query" for item in runtime.actions))
        self.assertEqual(runtime.setup_calls, 0)

    def test_network_verification_is_before_account_calls(self):
        runtime = FakeRuntime()
        self.make_admin(runtime).apply(
            input_stream=self.password_input(),
            output_stream=io.StringIO(),
            password_stdin=True,
            nonce="abc123",
        )
        names = [item[0] for item in runtime.actions]
        self.assertLess(names.index("verify_state"), names.index("user.has_local_administrator_set_up"))
        self.assertLess(names.index("user.has_local_administrator_set_up"), names.index("core.get_methods"))

    def test_tty_echo_is_disabled_and_restored(self):
        class FakeTTY(io.StringIO):
            def isatty(self):
                return True

            def fileno(self):
                return 99

        stream = FakeTTY('{"password":"correct-secret"}\n')
        attrs = [0, 0, 0, 0x00000008, 0, 0, 0]
        seen = []
        order = []
        with mock.patch.object(MODULE.termios, "tcgetattr", return_value=list(attrs)) as get_attr, mock.patch.object(
            MODULE.termios,
            "tcsetattr",
            side_effect=lambda fd, when, value: (seen.append((fd, when, value)), order.append("tcsetattr")),
        ):
            class RecordingOutput(io.StringIO):
                def write(self, value):
                    order.append("ready")
                    return super().write(value)

            output = RecordingOutput()
            password = self.make_admin(FakeRuntime())._read_password(stream, output, "abc123")
        self.assertEqual(password, "correct-secret")
        get_attr.assert_called_once_with(99)
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0][2][3] & 0x00000008, 0)
        self.assertEqual(seen[1][2], attrs)
        self.assertEqual(order[:2], ["tcsetattr", "ready"])

    def test_safe_outcome_contains_digest_username_and_reliable_checks(self):
        runtime = FakeRuntime()
        outcome = self.make_admin(runtime).apply(
            input_stream=self.password_input(),
            output_stream=io.StringIO(),
            password_stdin=True,
            nonce="abc123",
        )
        self.assertEqual(outcome["username"], MODULE.ADMIN_USERNAME)
        self.assertEqual(outcome["manifestsha"], MODULE._network().manifest_digest(MODULE.validate_manifest(VALID)))
        self.assertEqual(set(outcome["checks"]), set(MODULE.CHECK_NAMES))
        self.assertTrue(all(outcome["checks"].values()))

        runtime = FakeRuntime(existing=True)
        noop = self.make_admin(runtime, expected=42).apply(
            input_stream=io.StringIO(),
            output_stream=io.StringIO(),
            password_stdin=True,
            nonce="abc123",
        )
        self.assertFalse(noop["checks"]["authenticated"])
        self.assertTrue(noop["checks"]["account_verified"])

    def test_contract_uses_real_schema_aliases_and_strict_metadata(self):
        title_only = json.loads(json.dumps(CONTRACT))
        for argument in title_only["user.setup_local_administrator"]["accepts"]:
            argument.pop("_name_", None)
        MODULE.BootstrapAdmin._validate_setup_contract(title_only)

        name_only = json.loads(json.dumps(CONTRACT))
        for argument in name_only["user.setup_local_administrator"]["accepts"]:
            argument.pop("_name_", None)
            argument.pop("title", None)
            argument["name"] = "username"
        with self.assertRaises(MODULE.RefusalError):
            MODULE.BootstrapAdmin._validate_setup_contract(name_only)

        for field in ("no_auth_required", "pass_application", "require_websocket"):
            bad = json.loads(json.dumps(CONTRACT))
            bad["user.setup_local_administrator"][field] = False
            with self.assertRaises(MODULE.RefusalError):
                MODULE.BootstrapAdmin._validate_setup_contract(bad)

        bad_options = json.loads(json.dumps(CONTRACT))
        bad_options["user.setup_local_administrator"]["accepts"][2]["properties"]["password_options"] = {
            "type": "object"
        }
        with self.assertRaises(MODULE.RefusalError):
            MODULE.BootstrapAdmin._validate_setup_contract(bad_options)

        bad_return = json.loads(json.dumps(CONTRACT))
        bad_return["user.setup_local_administrator"]["returns"] = "null"
        with self.assertRaises(MODULE.RefusalError):
            MODULE.BootstrapAdmin._validate_setup_contract(bad_return)

        bad_username = json.loads(json.dumps(CONTRACT))
        bad_username["user.setup_local_administrator"]["accepts"][0]["type"] = "enum"
        with self.assertRaises(MODULE.RefusalError):
            MODULE.BootstrapAdmin._validate_setup_contract(bad_username)

    def test_global_ssh_is_checked_before_setup(self):
        runtime = FakeRuntime()
        runtime.ssh["enable"] = True
        with self.assertRaises(MODULE.RefusalError):
            self.make_admin(runtime).apply(
                input_stream=self.password_input(),
                output_stream=io.StringIO(),
                password_stdin=True,
                nonce="abc123",
            )
        self.assertEqual(runtime.setup_calls, 0)

    def test_post_setup_revalidates_network_and_ssh_without_mutating_them(self):
        for kwargs, expected_check in (
            ({"network_changes_after_setup": True}, "network_unchanged"),
            ({"ssh_changes_after_setup": True}, "ssh_disabled"),
            ({"identity_changes_after_setup": True}, "identity_verified"),
        ):
            runtime = FakeRuntime(**kwargs)
            with self.assertRaises(MODULE.PostFailureError) as raised:
                self.make_admin(runtime).apply(
                    input_stream=self.password_input(),
                    output_stream=io.StringIO(),
                    password_stdin=True,
                    nonce="abc123",
                )
            self.assertTrue(raised.exception.outcome["admin_changed"])
            self.assertFalse(raised.exception.outcome["checks"][expected_check])
            self.assertEqual(runtime.setup_calls, 1)

    def test_password_rejects_controls_and_missing_newline(self):
        for bad_password in ("has\rreturn", "has\nline", "has\x00nul", "has\ttab", "has\x7fdel"):
            runtime = FakeRuntime()
            with self.assertRaises(MODULE.RefusalError):
                self.make_admin(runtime).apply(
                    input_stream=self.password_input(bad_password),
                    output_stream=io.StringIO(),
                    password_stdin=True,
                    nonce="abc123",
                )
            self.assertEqual(runtime.setup_calls, 0)

        runtime = FakeRuntime()
        with self.assertRaises(MODULE.RefusalError):
            self.make_admin(runtime).apply(
                input_stream=io.StringIO(json.dumps({"password": "correct-secret"})),
                output_stream=io.StringIO(),
                password_stdin=True,
                nonce="abc123",
            )
        self.assertEqual(runtime.setup_calls, 0)


class RuntimeApiTests(unittest.TestCase):
    def test_sensitive_call_uses_client_call_and_timeout_without_subprocess(self):
        calls = []

        class Client:
            def call(self, method, *params):
                calls.append(("call", method, params))
                return ["root"]

            def close(self):
                calls.append(("close",))

        runtime = MODULE.Runtime(
            network_runtime=object(),
            client_factory=lambda **kwargs: (calls.append(("open", kwargs)) or Client()),
            api_timeout=17,
        )
        self.assertEqual(runtime.call("user.query"), ["root"])
        self.assertEqual(calls[0], ("open", {"uri": None, "call_timeout": 17, "verify_ssl": True}))
        self.assertEqual(calls[1][0:2], ("call", "user.query"))
        self.assertEqual(calls[-1], ("close",))

    def test_client_exception_is_generic_and_not_retried(self):
        count = []

        class Client:
            def call(self, method, *params):
                count.append(method)
                raise RuntimeError("raw secret must not escape")

        runtime = MODULE.Runtime(network_runtime=object(), client_factory=lambda **kwargs: Client())
        with self.assertRaises(MODULE.BootstrapError) as raised:
            runtime.call("user.query")
        self.assertEqual(count, ["user.query"])
        self.assertNotIn("raw secret", str(raised.exception))

    def test_service_state_reads_only_global_ssh_record(self):
        calls = []

        class Client:
            def call(self, method, *params):
                calls.append((method, params))
                return [{"service": "ssh", "enable": False, "state": "STOPPED"}]

            def close(self):
                calls.append(("close", ()))

        runtime = MODULE.Runtime(
            network_runtime=object(),
            client_factory=lambda **kwargs: Client(),
            api_timeout=12,
        )
        self.assertEqual(runtime.service_state(), {"service": "ssh", "enable": False, "state": "STOPPED"})
        self.assertEqual(calls[0], ("service.query", ([["service", "=", "ssh"]],)))
        self.assertEqual(calls[-1][0], "close")

    def test_loopback_auth_uses_new_client_logout_and_validates_me(self):
        clients = []

        class Client:
            def __init__(self):
                self.methods = []

            def call(self, method, *params):
                self.methods.append((method, params))
                if method == "auth.login_ex":
                    self.login_payload = params[0]
                    return {"response_type": "SUCCESS"}
                if method == "auth.me":
                    return {"pw_name": "truenas_admin", "privilege": {"roles": ["FULL_ADMIN"]}}
                if method == "auth.logout":
                    return None
                raise AssertionError(method)

            def close(self):
                pass

        def factory(**kwargs):
            clients.append((kwargs, Client()))
            return clients[-1][1]

        runtime = MODULE.Runtime(network_runtime=object(), client_factory=factory, loopback_client_factory=factory, api_timeout=9)
        result = runtime.authenticate("correct-secret")
        self.assertEqual(result["pw_name"], "truenas_admin")
        self.assertEqual(len(clients), 1)
        kwargs, client = clients[0]
        self.assertEqual(kwargs, {"uri": MODULE.LOOPBACK_URI, "call_timeout": 9, "verify_ssl": False})
        self.assertEqual([item[0] for item in client.methods], ["auth.login_ex", "auth.me", "auth.logout"])
        self.assertEqual(client.methods[0][1][0]["mechanism"], "PASSWORD_PLAIN")
        self.assertEqual(client.methods[0][1][0]["username"], "truenas_admin")

    def test_loopback_auth_closes_client_when_logout_fails(self):
        events = []

        class Client:
            def call(self, method, *params):
                events.append(method)
                if method == "auth.login_ex":
                    return {"response_type": "SUCCESS"}
                if method == "auth.me":
                    return {"pw_name": "truenas_admin", "privilege": {"roles": ["FULL_ADMIN"]}}
                if method == "auth.logout":
                    raise RuntimeError("logout failed")
                raise AssertionError(method)

            def close(self):
                events.append("close")

        runtime = MODULE.Runtime(
            network_runtime=object(),
            client_factory=lambda **kwargs: Client(),
            loopback_client_factory=lambda **kwargs: Client(),
        )
        with self.assertRaises(MODULE.VerificationError):
            runtime.authenticate("correct-secret")
        self.assertEqual(events[-1], "close")

    def test_native_jsonrpc_set_roles_are_decoded_strictly(self):
        self.assertEqual(MODULE._authenticated_roles({"$set": ["FULL_ADMIN"]}), ["FULL_ADMIN"])
        self.assertEqual(MODULE._authenticated_roles(["FULL_ADMIN"]), ["FULL_ADMIN"])
        self.assertEqual(MODULE._authenticated_roles({"FULL_ADMIN"}), ["FULL_ADMIN"])
        self.assertEqual(MODULE._authenticated_roles(frozenset({"FULL_ADMIN"})), ["FULL_ADMIN"])
        self.assertIsNone(MODULE._authenticated_roles({1, "FULL_ADMIN"}))
        for value in ({"$set": ["FULL_ADMIN"], "extra": True}, {"set": ["FULL_ADMIN"]}, {"$set": "FULL_ADMIN"}, {"$set": [1]}):
            self.assertIsNone(MODULE._authenticated_roles(value))

    def test_native_auth_me_set_marker_is_full_admin_but_webui_alone_is_not(self):
        for roles, accepted in (({"FULL_ADMIN", "ACCOUNT_READ"}, True), ({"$set": ["FULL_ADMIN", "ACCOUNT_READ"]}, True), ({"$set": ["ACCOUNT_READ"]}, False), (None, False)):
            events = []
            class Client:
                def call(self, method, *params):
                    events.append(method)
                    if method == "auth.login_ex":
                        return {"response_type": "SUCCESS"}
                    if method == "auth.me":
                        return {"pw_name": "truenas_admin", "privilege": {"roles": roles, "webui_access": True}}
                    if method == "auth.logout":
                        return None
                    raise AssertionError(method)
                def close(self):
                    events.append("close")
            runtime = MODULE.Runtime(network_runtime=object(), loopback_client_factory=lambda **kwargs: Client())
            if accepted:
                self.assertEqual(runtime.authenticate("correct-secret")["roles"], ["FULL_ADMIN"])
            else:
                with self.assertRaises(MODULE.VerificationError):
                    runtime.authenticate("correct-secret")
                self.assertEqual(runtime.auth_stage, "auth_me_privilege")
            self.assertEqual(events[-2:], ["auth.logout", "close"])

    def test_authentication_failure_stages_are_static_and_redacted(self):
        cases = (("login_call", None), ("login_response", None), ("auth_me_call", None), ("auth_me_identity", None), ("auth_me_privilege", None), ("logout_call", None))
        for stage, _ in cases:
            class Client:
                def call(self, method, *params):
                    if method == "auth.login_ex":
                        if stage == "login_call":
                            raise RuntimeError("correct-secret raw error")
                        return {"response_type": "AUTH_ERR" if stage == "login_response" else "SUCCESS"}
                    if method == "auth.me":
                        if stage == "auth_me_call":
                            raise RuntimeError("correct-secret raw error")
                        return {"pw_name": "other" if stage == "auth_me_identity" else "truenas_admin", "privilege": {"roles": [] if stage == "auth_me_privilege" else ["FULL_ADMIN"]}}
                    if method == "auth.logout":
                        if stage == "logout_call":
                            raise RuntimeError("correct-secret raw error")
                        return None
                def close(self):
                    pass
            runtime = MODULE.Runtime(network_runtime=object(), loopback_client_factory=lambda **kwargs: Client())
            with self.assertRaises(MODULE.VerificationError) as raised:
                runtime.authenticate("correct-secret")
            self.assertEqual(runtime.auth_stage, stage)
            self.assertNotIn("correct-secret", str(raised.exception))

    def test_safe_outcome_only_accepts_allowlisted_auth_stage(self):
        runtime = FakeRuntime(existing=True, auth_ok=False)
        runtime.auth_stage = "correct-secret untrusted stage"
        flow = MODULE.BootstrapAdmin(VALID, runtime, expected_user_id=42, enforce_root=False)
        with self.assertRaises(MODULE.VerificationError) as raised:
            flow.verify(input_stream=io.StringIO('{"password":"correct-secret"}\n'), output_stream=io.StringIO(), password_stdin=True, nonce="abc123")
        self.assertIsNone(raised.exception.outcome["error"])
        self.assertNotIn("correct-secret", json.dumps(raised.exception.outcome))

    def test_cli_emits_safe_markers_and_exit_zero(self):
        runtime = FakeRuntime()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.json"
            path.write_text(json.dumps(VALID), encoding="utf-8")
            output = io.StringIO()
            code = MODULE.main(
                [
                    "--manifest",
                    str(path),
                    "--operation",
                    "apply",
                    "--nonce",
                    "abc123",
                    "--password-stdin",
                ],
                runtime=runtime,
                input_stream=io.StringIO(json.dumps({"password": "correct-secret"}) + "\n"),
                output_stream=output,
            )
        self.assertEqual(code, 0)
        self.assertIn("ADMIN_PASSWORD_READY_abc123", output.getvalue())
        self.assertIn("ADMIN_RESULT_BEGIN_abc123", output.getvalue())
        self.assertIn("ADMIN_RESULT_END_abc123", output.getvalue())
        self.assertNotIn("correct-secret", output.getvalue())

    def test_cli_preserves_refusal_and_postfailure_exit_codes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.json"
            path.write_text(json.dumps(VALID), encoding="utf-8")

            refusal_output = io.StringIO()
            refusal_code = MODULE.main(
                [
                    "--manifest",
                    str(path),
                    "--operation",
                    "apply",
                    "--nonce",
                    "abc123",
                ],
                runtime=FakeRuntime(),
                input_stream=io.StringIO(),
                output_stream=refusal_output,
            )
            self.assertEqual(refusal_code, 40)
            self.assertIn("ADMIN_RESULT_BEGIN_abc123", refusal_output.getvalue())
            self.assertIn("ADMIN_RESULT_END_abc123", refusal_output.getvalue())

            postfailure_output = io.StringIO()
            postfailure_code = MODULE.main(
                [
                    "--manifest",
                    str(path),
                    "--operation",
                    "apply",
                    "--nonce",
                    "abc123",
                    "--password-stdin",
                ],
                runtime=FakeRuntime(auth_ok=False),
                input_stream=io.StringIO(json.dumps({"password": "wrong-secret"}) + "\n"),
                output_stream=postfailure_output,
            )
            self.assertEqual(postfailure_code, 41)
            self.assertIn("ADMIN_RESULT_BEGIN_abc123", postfailure_output.getvalue())
            self.assertIn("ADMIN_RESULT_END_abc123", postfailure_output.getvalue())
            self.assertNotIn("wrong-secret", postfailure_output.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
