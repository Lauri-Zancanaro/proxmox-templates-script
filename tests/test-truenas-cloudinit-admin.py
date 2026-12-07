#!/usr/bin/env python3
"""Testes sem PVE, sem credenciais reais e sem chamadas de rede."""
from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("test_cloudinit_admin_module", ROOT / "scripts/truenas-provision-cloudinit-admin.py")
M = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(M)
FIXTURE = "Fixture-Only-123!"


def seed(kind="hash"):
    return {"username": "truenas_admin", "password_kind": kind,
            "password": "fixture-hash" if kind == "hash" else FIXTURE if kind == "plaintext" else None,
            "request": {"vmid": 9020}}


def native_stub():
    def read(stream):
        return json.loads(stream.read(4097))["password"]
    return SimpleNamespace(read_password_stdin=read)


class FileTests(unittest.TestCase):
    def test_private_file_roundtrip(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "private" / "initial"
            result = M.save_initial_password(path, prompt=mock.Mock(side_effect=[FIXTURE, FIXTURE]))
            self.assertEqual(result["result"], "initial_password_file_created")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(M.read_private_password(path), FIXTURE)
            self.assertNotIn(FIXTURE, json.dumps(result))

    def test_existing_file_never_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "initial"
            path.write_text("original\n"); path.chmod(0o600)
            with self.assertRaises(M.CredentialError):
                M.save_initial_password(path, prompt=mock.Mock(side_effect=[FIXTURE, FIXTURE]))
            self.assertEqual(path.read_text(), "original\n")

    def test_mismatch_creates_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "initial"
            with self.assertRaises(M.CredentialError):
                M.save_initial_password(path, prompt=mock.Mock(side_effect=[FIXTURE, "not-the-same"]))
            self.assertFalse(path.exists())

    def test_file_mode_and_symlink_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "initial"
            path.write_text(FIXTURE); path.chmod(0o644)
            with self.assertRaises(M.CredentialError): M.read_private_password(path)
            path.chmod(0o600)
            link = Path(directory) / "link"; link.symlink_to(path)
            with self.assertRaises(M.CredentialError): M.read_private_password(link)

    def test_relative_path_refused(self):
        with self.assertRaises(M.CredentialError): M.read_private_password("relative")

    def test_control_and_oversized_file_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "initial"; path.chmod(0o600) if path.exists() else None
            for text in ("line1\nline2", "x" * 4096, "x\x00y"):
                path.write_text(text); path.chmod(0o600)
                with self.assertRaises(M.CredentialError): M.read_private_password(path)

    def test_fifo_refused_without_blocking(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fifo"; os.mkfifo(path, 0o600)
            with self.assertRaises(M.CredentialError): M.read_private_password(path)

    def test_insecure_parent_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory).chmod(0o755)
            with self.assertRaises(M.CredentialError):
                M.save_initial_password(Path(directory) / "initial", prompt=mock.Mock(side_effect=[FIXTURE, FIXTURE]))


class StreamTests(unittest.TestCase):
    def source(self, value=None, **kwargs):
        self.verify = mock.Mock(return_value=True)
        return M.PasswordSource(seed() if value is None else value,
                                cloud=SimpleNamespace(verify_password=self.verify),
                                native=native_stub(), **kwargs)

    def test_lazy_no_prompt_until_read(self):
        prompt = mock.Mock(return_value=FIXTURE)
        stream = self.source(prompt=prompt)
        prompt.assert_not_called(); self.verify.assert_not_called()
        self.assertNotIn("fixture-hash", repr(stream))
        self.assertEqual(json.loads(stream.read(4097))["password"], FIXTURE)
        prompt.assert_called_once(); self.verify.assert_called_once_with(FIXTURE, "fixture-hash")
        with self.assertRaises(M.CredentialError): stream.read(4097)

    def test_hash_is_not_sent_as_password(self):
        stream = self.source(prompt=lambda _: FIXTURE)
        wire = stream.read(4097)
        self.assertIn(FIXTURE, wire)
        self.assertNotIn("fixture-hash", wire)

    def test_mismatch_is_refused(self):
        stream = self.source(prompt=lambda _: FIXTURE)
        self.verify.return_value = False
        with self.assertRaises(M.CredentialError) as raised: stream.read(4097)
        self.assertNotIn(FIXTURE, str(raised.exception))
        self.assertNotIn("fixture-hash", str(raised.exception))

    def test_shared_private_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "initial"
            path.write_text(FIXTURE + "\n"); path.chmod(0o600)
            prompt = mock.Mock(side_effect=AssertionError("no prompt"))
            stream = self.source(initial_password_file=str(path), prompt=prompt)
            self.assertEqual(json.loads(stream.read(4097))["password"], FIXTURE)
            prompt.assert_not_called()

    def test_plaintext_requires_matching_original(self):
        stream = self.source(seed("plaintext"), prompt=lambda _: "wrong")
        with self.assertRaises(M.CredentialError): stream.read(4097)

    def test_unset_prompt_requires_confirmation(self):
        prompt = mock.Mock(side_effect=[FIXTURE, FIXTURE])
        stream = self.source(seed("unset"), prompt=prompt)
        self.assertEqual(json.loads(stream.read(4097))["password"], FIXTURE)
        self.assertEqual(prompt.call_count, 2)

    def test_stdin_is_json_and_checked(self):
        stream = self.source(password_stdin=True, stdin=io.StringIO(json.dumps({"password": FIXTURE}) + "\n"))
        self.assertEqual(json.loads(stream.read(4097))["password"], FIXTURE)
        self.verify.assert_called_once()

    def test_unsupported_kind_is_refused(self):
        stream = self.source(seed("unsupported"), prompt=lambda _: FIXTURE)
        with self.assertRaises(M.CredentialError): stream.read(4097)

    def test_protocol_limit_is_refused(self):
        stream = self.source(prompt=lambda _: FIXTURE)
        with self.assertRaises(M.CredentialError): stream.read(1)

    def test_getpass_fallback_will_not_echo(self):
        def fallback(*args, **kwargs):
            import warnings
            warnings.warn("cannot hide input", M.getpass.GetPassWarning)
        with mock.patch.object(M.getpass, "getpass", side_effect=fallback):
            with self.assertRaises(M.CredentialError): M.hidden_prompt("Test: ")


class WorkflowTests(unittest.TestCase):
    def environment(self, *, source=True, read_password=False):
        self.host = SimpleNamespace(read_state=mock.Mock(return_value={"cloudinit": {}} if source else {}),
                                    read_cloudinit_seed=mock.Mock(side_effect=lambda *a, **k: copy.deepcopy(seed())))
        self.native = native_stub()
        self.native.build_plan = mock.Mock(return_value={"result": "plan"})
        def admin(*args, **kwargs):
            if read_password:
                self.assertEqual(self.native.read_password_stdin(kwargs["password_stream"]), FIXTURE)
            return {"result": "admin_configured", "changed": read_password}
        self.native.run_admin = mock.Mock(side_effect=admin)
        self.cloud = SimpleNamespace(verify_password=mock.Mock(return_value=True))
        return mock.patch.object(M, "modules", return_value=(self.host, self.native, self.cloud))

    def test_dry_run_does_not_read_media_or_secret(self):
        with self.environment():
            prompt = mock.Mock(side_effect=AssertionError("not read"))
            result = M.run_cloudinit_admin("state", operation="apply", prompt=prompt,
                                          initial_password_file="/nonexistent/private")
            self.assertEqual(result["result"], "plan")
            self.host.read_cloudinit_seed.assert_not_called()
            self.native.run_admin.assert_not_called(); prompt.assert_not_called()

    def test_no_op_does_not_read_file_or_prompt(self):
        with self.environment():
            prompt = mock.Mock(side_effect=AssertionError("no prompt"))
            result = M.run_cloudinit_admin("state", operation="apply", apply=True,
                                          console_ready=True, serial_shell=True,
                                          initial_password_file="/nonexistent/private", prompt=prompt)
            self.assertFalse(result["changed"]); prompt.assert_not_called()

    def test_apply_requests_password_only_inside_native_protocol(self):
        with self.environment(read_password=True):
            prompt = mock.Mock(return_value=FIXTURE)
            result = M.run_cloudinit_admin("state", operation="apply", apply=True,
                                          console_ready=True, serial_shell=True, prompt=prompt)
            self.assertTrue(result["changed"])
            prompt.assert_called_once(); self.cloud.verify_password.assert_called_once()
            self.assertNotIn(FIXTURE, json.dumps(result))

    def test_verify_without_challenge_does_not_prompt(self):
        with self.environment():
            prompt = mock.Mock(side_effect=AssertionError("no prompt"))
            M.run_cloudinit_admin("state", operation="verify", console_ready=True, serial_shell=True, prompt=prompt)
            self.assertTrue(self.native.run_admin.call_args.kwargs["password_stdin"])
            prompt.assert_not_called()

    def test_verify_authentication_can_request_original_password(self):
        with self.environment(read_password=True):
            prompt = mock.Mock(return_value=FIXTURE)
            M.run_cloudinit_admin("state", operation="verify", console_ready=True, serial_shell=True, prompt=prompt)
            prompt.assert_called_once()
            self.cloud.verify_password.assert_called_once_with(FIXTURE, "fixture-hash")

    def test_verify_cli_accepts_private_credential_sources(self):
        args = M._parser().parse_args(["verify", "--state", "state", "--initial-password-file", "/private/initial"])
        self.assertEqual(args.initial_password_file, "/private/initial")
        args = M._parser().parse_args(["verify", "--state", "state", "--password-stdin"])
        self.assertTrue(args.password_stdin)

    def test_non_cloudinit_state_refused(self):
        with self.environment(source=False):
            with self.assertRaises(M.CredentialError): M.run_cloudinit_admin("state", operation="apply")

    def test_shell_is_required_before_real_operation(self):
        with self.environment():
            with self.assertRaises(M.CredentialError): M.run_cloudinit_admin("state", operation="apply", apply=True)
            self.host.read_cloudinit_seed.assert_not_called()

    def test_no_secret_in_cli_failure(self):
        with mock.patch.object(M, "run_cloudinit_admin", side_effect=RuntimeError(FIXTURE)):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = M.main(["apply", "--state", "state"])
            self.assertEqual(rc, 1)
            self.assertNotIn(FIXTURE, out.getvalue())


if __name__ == "__main__":
    unittest.main()
