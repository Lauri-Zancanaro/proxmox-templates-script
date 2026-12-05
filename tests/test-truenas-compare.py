#!/usr/bin/env python3
"""Synthetic contract tests; real guest audit evidence is collected separately."""
import copy
import json
from pathlib import Path
import subprocess
import tempfile

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'truenas-compare-audits.py'


def audit(instance, boot):
    return {
        'boot_valid': True, 'no_data_pool': True, 'no_credentials': True,
        'no_shares': True, 'pwenc_seed_valid_size': True,
        'administrator_configured': False, 'ssh_service_enabled': False,
        'machine_id': instance * 32, 'hostid_sha256': instance * 64,
        'pool_guid': instance * 8, 'smbios_uuid': 'uuid-' + instance,
        'pwenc_seed_sha256': instance * 64, 'boot_id': boot,
        'mac_addresses': {'eth0': '02:00:00:00:00:0' + instance},
        'ssh_fingerprints': {'rsa.pub': 'rsa-' + instance, 'ed25519.pub': 'ed-' + instance},
        'ui_certificate_fingerprints': ['certificate-' + instance],
    }


def run_case(values, expect_success, required_failure=None):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        paths = []
        for index, value in enumerate(values):
            path = root / f'audit-{index}.json'
            path.write_text(json.dumps(value) + '\n')
            paths.append(str(path))
        output = root / 'comparison.json'
        result = subprocess.run(['python3', str(SCRIPT), *paths, '--output', str(output)],
                                capture_output=True, text=True, check=False)
        report = json.loads(output.read_text())
        assert (result.returncode == 0) == expect_success, report
        assert (report['result'] == 'success') == expect_success, report
        if required_failure:
            assert required_failure in report['failed_checks'], report


valid = [audit('1', 'a-first'), audit('1', 'a-second'),
         audit('2', 'b-first'), audit('2', 'b-second')]
run_case(valid, True)
for index, field, value, failure in (
    (2, 'administrator_configured', True, 'b_boot.administrator_not_configured'),
    (3, 'machine_id', 'changed', 'b_persistent.machine_id'),
    (1, 'boot_id', 'a-first', 'a_reboot_changed_boot_id'),
    (0, 'ssh_service_enabled', True, 'a_boot.ssh_disabled'),
):
    values = copy.deepcopy(valid)
    values[index][field] = value
    run_case(values, False, failure)
values = copy.deepcopy(valid)
for index in (2, 3):
    values[index]['ssh_fingerprints']['rsa.pub'] = values[0]['ssh_fingerprints']['rsa.pub']
run_case(values, False, 'all_common_ssh_keys_distinct')
print('TEST_TRUENAS_COMPARE_OK')
