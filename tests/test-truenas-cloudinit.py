#!/usr/bin/env python3
"""Testes locais do parser NoCloud; nenhum guest ou PVE é necessário."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import os
import secrets
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "truenas-cloudinit.py"
SPEC = importlib.util.spec_from_file_location("truenas_cloudinit", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)

MAC = "02:aa:bb:cc:dd:ee"
HOSTNAME = "nas9015"
DOMAIN = "lab.example"
META = "instance-id: 0123456789abcdef0123456789abcdef01234567\n"


def runtime_password() -> str:
    """Return a per-test value; no usable password is committed to fixtures."""
    return "seed-" + secrets.token_hex(18)


def crypt_hash(password: str) -> str:
    value = MODULE._crypt_with_python(password, "$6$tnseed$")
    if value is None:
        value = MODULE._crypt_with_ctypes(password, "$6$tnseed$")
    if value is None:
        raise unittest.SkipTest("libcrypt não disponível")
    return value


def user_data(password: Any = None, *, extra: str = "", package_upgrade: bool = True) -> str:
    lines = [
        "#cloud-config",
        f"hostname: {HOSTNAME}",
        "manage_etc_hosts: true",
        f"fqdn: {HOSTNAME}.{DOMAIN}",
        "user: truenas_admin",
    ]
    if password is not None:
        lines.append(f"password: '{password}'")
    lines.extend(
        [
            "chpasswd:",
            "  expire: false",
            "users:",
            "  - default",
            f"package_upgrade: {'true' if package_upgrade else 'false'}",
        ]
    )
    if extra:
        lines.append(extra)
    return "\n".join(lines) + "\n"


def network_v1(*, dns: str = "192.0.2.53", search: str = DOMAIN, subnet_extra: str = "") -> str:
    return f"""version: 1
config:
  - type: physical
    name: eth0
    mac_address: '{MAC}'
    subnets:
      - type: static
        address: '192.0.2.10'
        netmask: '255.255.255.0'
        gateway: '192.0.2.1'
{subnet_extra}  - type: nameserver
    address:
      - '{dns}'
    search:
      - '{search}'
"""


def network_v2(*, addresses: str = "192.0.2.10/24", dhcp: str = "false") -> str:
    return f"""version: 2
ethernets:
  ens18:
    match:
      macaddress: '{MAC}'
    set-name: eth0
    dhcp4: {dhcp}
    dhcp6: false
    addresses:
      - '{addresses}'
    gateway4: '192.0.2.1'
    nameservers:
      addresses:
        - '192.0.2.53'
      search:
        - '{DOMAIN}'
"""


class DependencyAndBasicTests(unittest.TestCase):
    def test_missing_dependency_is_generic_if_dependency_is_unavailable(self):
        with mock.patch.object(MODULE, "yaml", None):
            with self.assertRaises(MODULE.CloudInitError) as raised:
                MODULE.parse_seed(META, user_data(), network_v1(), source_vmid=9014, vmid=9015, expected_mac=MAC, expected_name=HOSTNAME)
        self.assertEqual(str(raised.exception), "PyYAML dependency unavailable")

    @unittest.skipIf(MODULE.yaml is None, "PyYAML ausente")
    def test_pve_v1_is_parsed_and_defaults_validation_to_first_dns(self):
        password = runtime_password()
        stored = crypt_hash(password)
        result = MODULE.parse_seed(
            META,
            user_data(stored),
            network_v1(),
            source_vmid=9014,
            vmid=9015,
            expected_mac=MAC.upper(),
            expected_name=HOSTNAME,
        )
        self.assertEqual(
            result["request"],
            {
                "source_vmid": 9014,
                "vmid": 9015,
                "hostname": HOSTNAME,
                "domain": DOMAIN,
                "ipv4": "192.0.2.10/24",
                "gateway": "192.0.2.1",
                "dns": ["192.0.2.53"],
                "validation": {"tcp_host": "192.0.2.53", "tcp_port": 53},
            },
        )
        self.assertEqual(result["username"], "truenas_admin")
        self.assertEqual(result["password_kind"], "hash")
        self.assertEqual(result["password"], stored)

    @unittest.skipIf(MODULE.yaml is None, "PyYAML ausente")
    def test_unset_and_plaintext_password_kinds(self):
        unset = MODULE.parse_seed(
            META,
            user_data(),
            network_v1(),
            source_vmid=9014,
            vmid=9015,
            expected_mac=MAC,
            expected_name=HOSTNAME,
        )
        self.assertEqual(unset["password_kind"], "unset")
        self.assertIsNone(unset["password"])

        password = runtime_password()
        plain = MODULE.parse_seed(
            META,
            user_data(password),
            network_v1(),
            source_vmid=9014,
            vmid=9015,
            expected_mac=MAC,
            expected_name=HOSTNAME,
        )
        self.assertEqual(plain["password_kind"], "plaintext")
        self.assertEqual(plain["password"], password)

    @unittest.skipIf(MODULE.yaml is None, "PyYAML ausente")
    def test_pve_v2_static_network_is_supported(self):
        result = MODULE.parse_seed(
            META,
            user_data(),
            network_v2(),
            source_vmid=9014,
            vmid=9015,
            expected_mac=MAC,
            expected_name=HOSTNAME,
            validation_host="validator.lab.example",
            validation_port=5353,
        )
        self.assertEqual(result["request"]["ipv4"], "192.0.2.10/24")
        self.assertEqual(result["request"]["validation"], {"tcp_host": "validator.lab.example", "tcp_port": 5353})


class StrictRejectionTests(unittest.TestCase):
    def assert_rejected_without_secret(self, user: str, *, meta: str = META, network: str = network_v1()) -> None:
        secret = None
        if "password:" in user:
            secret = user.split("password:", 1)[1].splitlines()[0].strip().strip("'")
        with self.assertRaises(MODULE.CloudInitError) as raised:
            MODULE.parse_seed(meta, user, network, source_vmid=9014, vmid=9015, expected_mac=MAC, expected_name=HOSTNAME)
        if secret:
            self.assertNotIn(secret, str(raised.exception))
            self.assertIsNone(raised.exception.__cause__)
            self.assertNotIn(secret, repr(raised.exception.__context__))

    @unittest.skipIf(MODULE.yaml is None, "PyYAML ausente")
    def test_duplicate_keys_aliases_tags_and_unsupported_cloud_init_keys(self):
        self.assert_rejected_without_secret("user: truenas_admin\nuser: other\n")
        alias = """user: truenas_admin
users: &defaults
  - default
password: *defaults
hostname: nas9015
fqdn: nas9015.lab.example
chpasswd:
  expire: false
"""
        self.assert_rejected_without_secret(alias)
        self.assert_rejected_without_secret("!custom user: truenas_admin\n")
        secret = runtime_password()
        unsupported = user_data(secret, extra="runcmd:\n  - [echo, blocked]")
        self.assert_rejected_without_secret(unsupported)
        self.assert_rejected_without_secret(user_data(extra="ssh_authorized_keys:\n  - ssh-ed25519 AAAA"))

    @unittest.skipIf(MODULE.yaml is None, "PyYAML ausente")
    def test_yaml_size_and_depth_are_bounded(self):
        huge = "a: '" + ("x" * (MODULE.MAX_YAML_SCALAR_BYTES + 10)) + "'\n"
        self.assert_rejected_without_secret(huge)
        nested = "".join("a:\n" + "  " * index for index in range(MODULE.MAX_YAML_DEPTH + 3)) + "  value\n"
        self.assert_rejected_without_secret(nested)

    @unittest.skipIf(MODULE.yaml is None, "PyYAML ausente")
    def test_dhcp_ipv6_multiple_interfaces_and_fqdn_expected_name_are_rejected(self):
        self.assert_rejected_without_secret(user_data(), network=network_v2(dhcp="true"))
        self.assert_rejected_without_secret(user_data(), network=network_v2(addresses="2001:db8::10/64"))
        multiple = network_v1().replace("  - type: nameserver", "  - type: physical\n    name: eth1\n    mac_address: '02:aa:bb:cc:dd:ef'\n    subnets: []\n  - type: nameserver")
        self.assert_rejected_without_secret(user_data(), network=multiple)
        with self.assertRaises(MODULE.CloudInitError):
            MODULE.parse_seed(META, user_data(), network_v1(), source_vmid=9014, vmid=9015, expected_mac=MAC, expected_name=f"{HOSTNAME}.{DOMAIN}")

    @unittest.skipIf(MODULE.yaml is None, "PyYAML ausente")
    def test_hash_algorithm_and_validation_inputs_are_rejected_without_secret(self):
        unsupported_hash = "$y$bad$" + ("a" * 80)
        self.assert_rejected_without_secret(user_data(unsupported_hash))
        with self.assertRaises(MODULE.CloudInitError):
            MODULE.parse_seed(META, user_data(), network_v1(), source_vmid=9014, vmid=9015, expected_mac=MAC, expected_name=HOSTNAME, validation_port=0)
        with self.assertRaises(MODULE.CloudInitError):
            MODULE.parse_seed(META, user_data(), network_v1(dns="2001:db8::53"), source_vmid=9014, vmid=9015, expected_mac=MAC, expected_name=HOSTNAME)


class PasswordTests(unittest.TestCase):
    def test_verify_password_uses_libcrypt_and_does_not_accept_hash_as_password(self):
        password = runtime_password()
        stored = crypt_hash(password)
        self.assertTrue(MODULE.verify_password(password, stored))
        self.assertFalse(MODULE.verify_password(runtime_password(), stored))
        self.assertFalse(MODULE.verify_password(stored, stored))
        self.assertFalse(MODULE.verify_password(password, "$argon2id$v=19$m=1,t=1,p=1$not-supported"))
        self.assertFalse(MODULE.verify_password(password, runtime_password()))

    def test_verify_password_without_python_crypt_uses_libcrypt(self):
        password = runtime_password()
        stored = crypt_hash(password)
        with mock.patch.object(MODULE, "_python_crypt", None):
            self.assertTrue(MODULE.verify_password(password, stored))
            self.assertFalse(MODULE.verify_password(runtime_password(), stored))

    def test_verify_password_never_raises_on_bad_inputs(self):
        for password, stored in ((None, None), ("", ""), ("x\n", "$6$salt$bad"), (runtime_password(), "$6$bad")):
            self.assertFalse(MODULE.verify_password(password, stored))


@unittest.skipUnless(shutil.which("xorriso"), "xorriso ausente")
class IsoTests(unittest.TestCase):
    @unittest.skipIf(MODULE.yaml is None, "PyYAML ausente")
    def test_read_seed_iso_hashes_media_and_does_not_print_or_return_extra_files(self):
        with tempfile.TemporaryDirectory(prefix="cloudinit-test-") as directory:
            root = Path(directory)
            files: Dict[str, str] = {
                "meta-data": META,
                "user-data": user_data(),
                "network-config": network_v1(),
            }
            for name, content in files.items():
                (root / name).write_text(content, encoding="utf-8")
            iso = root / "seed.iso"
            subprocess.run(
                ["xorriso", "-as", "mkisofs", "-quiet", "-V", "cIdAtA", "-o", str(iso), *(str(root / name) for name in files)],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            with iso.open("ab") as handle:
                handle.truncate(4 * 1024 * 1024)
            result = MODULE.read_seed_iso(
                iso,
                source_vmid=9014,
                vmid=9015,
                expected_mac=MAC,
                expected_name=HOSTNAME,
            )
            expected_sha = hashlib.sha256(iso.read_bytes()).hexdigest()
            self.assertEqual(result["media_sha256"], expected_sha)
            self.assertEqual(result["request"]["hostname"], HOSTNAME)
            self.assertEqual(set(result), {"request", "username", "password_kind", "password", "media_sha256"})
            self.assertNotIn("seed.iso", repr(result["request"]))

    def test_read_seed_iso_rejects_oversized_media_before_xorriso(self):
        with tempfile.TemporaryDirectory(prefix="cloudinit-test-") as directory:
            path = Path(directory) / "too-large.iso"
            with path.open("wb") as handle:
                handle.truncate(MODULE.MAX_ISO_BYTES + 1)
            with self.assertRaises(MODULE.CloudInitError):
                MODULE.read_seed_iso(
                    path,
                    source_vmid=9014,
                    vmid=9015,
                    expected_mac=MAC,
                    expected_name=HOSTNAME,
                )


class RunnerBoundaryTests(unittest.TestCase):
    @unittest.skipIf(MODULE.yaml is None, "PyYAML ausente")
    def test_injected_runner_receives_argv_without_shell_or_mount(self):
        calls = []
        source_text = {"meta-data": META, "user-data": user_data(), "network-config": network_v1()}

        def runner(command):
            calls.append(list(command))
            if "-pvd_info" in command:
                return (0, "Volume id    : 'CIDATA'\n")
            if "-find" in command:
                return (0, "\n".join(
                    f"-rw-r--r--    1 1000     1000           {len(value.encode('utf-8'))} Dec  7 01:30 '/{name}'"
                    for name, value in source_text.items()
                ) + "\n")
            target = Path(command[command.index("-extract") + 2])
            name = Path(command[command.index("-extract") + 1]).name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source_text[name], encoding="utf-8")
            return (0, "")

        with tempfile.TemporaryDirectory(prefix="cloudinit-test-") as directory:
            iso = Path(directory) / "opaque.iso"
            iso.write_bytes(b"not-an-iso-but-runner-is-injected")
            result = MODULE.read_seed_iso(iso, runner=runner, source_vmid=9014, vmid=9015, expected_mac=MAC, expected_name=HOSTNAME)
        self.assertEqual(result["request"]["hostname"], HOSTNAME)
        flattened = " ".join(" ".join(call) for call in calls)
        self.assertNotIn("mount", flattened)
        self.assertTrue(all(call[0] == "xorriso" for call in calls))
        self.assertTrue(all("-osirrox" in call or "-pvd_info" in call or "-find" in call for call in calls))


if __name__ == "__main__":
    unittest.main(verbosity=2)
