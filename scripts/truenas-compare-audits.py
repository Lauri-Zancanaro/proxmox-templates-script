#!/usr/bin/env python3
"""Compare four safe audit JSONs: clone A boot/reboot, clone B boot/reboot."""
import argparse
import json
from pathlib import Path
import re


def load(path):
    text = Path(path).read_text()
    text = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', text)
    if 'MANUS_AUDIT_BEGIN' in text:
        text = text.split('MANUS_AUDIT_BEGIN', 1)[1].split('MANUS_AUDIT_END', 1)[0]
    for line in text.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and 'boot_id' in value:
            return value
    return json.loads(text)


def main():
    p = argparse.ArgumentParser()
    p.add_argument('a_boot')
    p.add_argument('a_reboot')
    p.add_argument('b_boot')
    p.add_argument('b_reboot')
    p.add_argument('--output', required=True)
    args = p.parse_args()
    a, ar, b, br = [load(getattr(args, k)) for k in ('a_boot', 'a_reboot', 'b_boot', 'b_reboot')]
    checks = {}
    for label, audit in zip(('a_boot', 'a_reboot', 'b_boot', 'b_reboot'), (a, ar, b, br)):
        for field in ('boot_valid', 'no_data_pool', 'no_credentials', 'no_shares', 'pwenc_seed_valid_size'):
            checks[f'{label}.{field}'] = audit.get(field) is True
        checks[f'{label}.administrator_not_configured'] = audit.get('administrator_configured') is False
        checks[f'{label}.ssh_disabled'] = audit.get('ssh_service_enabled') is False
        checks[f'{label}.ssh_keys_generated'] = bool(audit.get('ssh_fingerprints'))
        checks[f'{label}.ui_certificate_generated'] = bool(audit.get('ui_certificate_fingerprints'))
    fields = ('machine_id', 'hostid_sha256', 'pool_guid', 'smbios_uuid', 'pwenc_seed_sha256', 'mac_addresses', 'ssh_fingerprints', 'ui_certificate_fingerprints')
    for field in fields:
        checks[f'clones_distinct.{field}'] = bool(a.get(field)) and bool(b.get(field)) and a[field] != b[field]
        checks[f'a_persistent.{field}'] = bool(a.get(field)) and a.get(field) == ar.get(field)
        checks[f'b_persistent.{field}'] = bool(b.get(field)) and b.get(field) == br.get(field)
    checks['a_reboot_changed_boot_id'] = a['boot_id'] != ar['boot_id']
    checks['b_reboot_changed_boot_id'] = b['boot_id'] != br['boot_id']
    # Every common SSH algorithm must have a different key, not merely one changed key.
    common = set(a['ssh_fingerprints']) & set(b['ssh_fingerprints'])
    checks['all_common_ssh_keys_distinct'] = bool(common) and all(a['ssh_fingerprints'][k] != b['ssh_fingerprints'][k] for k in common)
    checks['ui_certificate_sets_disjoint'] = not (set(a['ui_certificate_fingerprints']) & set(b['ui_certificate_fingerprints']))
    checks['mac_sets_disjoint'] = not (set(a['mac_addresses'].values()) & set(b['mac_addresses'].values()))
    result = {'result': 'success' if all(checks.values()) else 'failed', 'checks': checks, 'failed_checks': [k for k, v in checks.items() if not v]}
    Path(args.output).write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if all(checks.values()) else 1


if __name__ == '__main__':
    raise SystemExit(main())
