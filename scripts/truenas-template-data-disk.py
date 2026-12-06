#!/usr/bin/env python3
"""Add one blank 32 GiB data base disk to a stopped pristine TrueNAS template.

The data pool is deliberately created later in each clone using pool.create.
No guest boot, raw block device access, pool import or deletion occurs here.
"""
from __future__ import annotations

import argparse
import datetime
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess


class Refusal(RuntimeError):
    pass


def command(*args: str, timeout: int = 60) -> str:
    return subprocess.check_output(args, text=True, timeout=timeout).strip()


def config(vmid: int) -> dict[str, str]:
    return dict(line.split(': ', 1) for line in command('qm', 'config', str(vmid)).splitlines() if ': ' in line)


def disk_options(value: str) -> dict[str, str]:
    return dict(item.split('=', 1) for item in value.split(',')[1:] if '=' in item)


def validate_base(conf: dict[str, str], vmid: int, storage: str) -> None:
    if conf.get('template') != '1' or conf.get('lock'):
        raise Refusal('source must be an unlocked template')
    if not conf.get('name', '').startswith('truenas-'):
        raise Refusal('source name is not a TrueNAS template')
    if conf.get('bios') != 'ovmf' or conf.get('machine') != 'q35':
        raise Refusal('source hardware differs from the approved base')
    if conf.get('boot') != 'order=scsi0' or conf.get('onboot') != '0':
        raise Refusal('source boot/onboot differs')
    boot = conf.get('scsi0', '')
    opts = disk_options(boot)
    if opts.get('serial') != f'MANUS-TN-{vmid}' or opts.get('size') != '32G':
        raise Refusal('boot serial/size differs')
    if not re.fullmatch(re.escape(storage) + rf':base-{vmid}-disk-\d+', boot.split(',')[0]):
        raise Refusal('boot volume is not the expected immutable base')
    if not conf.get('efidisk0', '').startswith(f'{storage}:base-{vmid}-disk-'):
        raise Refusal('EFI volume is not the expected immutable base')
    if disk_options(conf.get('net0', '')).get('link_down') != '1':
        raise Refusal('template network is not isolated')
    for key in conf:
        if re.fullmatch(r'(?:scsi|sata|virtio|ide|efidisk|unused|tpmstate|hostpci)\d+', key) and key not in {'scsi0', 'scsi1', 'efidisk0'}:
            raise Refusal(f'unexpected source device: {key}')
    if 'scsi1' in conf:
        validate_data(conf['scsi1'], vmid, storage, require_base=True)


def validate_data(value: str, vmid: int, storage: str, *, require_base: bool) -> None:
    opts = disk_options(value)
    prefix = 'base' if require_base else '(?:vm|base)'
    if not re.fullmatch(re.escape(storage) + rf':{prefix}-{vmid}-disk-\d+', value.split(',')[0]):
        raise Refusal('data volume ownership/base format differs')
    if opts.get('serial') != f'MANUS-TN-DATA-{vmid}' or opts.get('size') != '32G':
        raise Refusal('data serial/size differs')
    if opts.get('discard') != 'on' or opts.get('iothread') != '1' or opts.get('ssd') != '1':
        raise Refusal('data disk options differ')


def assert_preserved(before: dict[str, str], after: dict[str, str]) -> None:
    if {k: v for k, v in before.items() if k not in {'scsi1', 'description'}} != {k: v for k, v in after.items() if k not in {'scsi1', 'description'}}:
        raise Refusal('configuration changed outside scsi1/description')
    if before.get('description') != after.get('description'):
        raise Refusal('description changed unexpectedly')


def atomic(path: Path, value: dict) -> None:
    temp = path.with_suffix('.tmp')
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w') as out:
            json.dump(value, out, indent=2, sort_keys=True)
            out.write('\n')
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if temp.exists():
            temp.unlink()


def apply(vmid: int, storage: str, expected_sha: str | None, *, verify: bool = False) -> dict:
    if os.geteuid() != 0:
        raise Refusal('root on PVE required')
    if command('hostname', '-s') != 'pve-eqx-sp4-02':
        raise Refusal('node differs from the authorized destination')
    cluster = command('pvecm', 'status')
    if not re.search(r'^Name:\s+DEFENSYS-DC$', cluster, re.M) or not re.search(r'^Quorate:\s+Yes$', cluster, re.M):
        raise Refusal('cluster identity/quorum differs')
    work = Path(f'/root/manus-truenas-template-disk-{vmid}')
    work.mkdir(mode=0o700, exist_ok=True)
    if work.is_symlink() or work.stat().st_mode & 0o077:
        raise Refusal('receipt directory not private')
    with open(work / 'operation.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if command('qm', 'status', str(vmid)) != 'status: stopped':
            raise Refusal('template must remain stopped')
        before = config(vmid)
        validate_base(before, vmid, storage)
        if 'scsi1' in before:
            return {'status': 'ok', 'result': 'verify_ok' if verify else 'no_op', 'changed': False, 'vmid': vmid, 'data_disk': before['scsi1'], 'template_stopped': True}
        if verify:
            raise Refusal('data disk absent')
        cfg_path = Path(f'/etc/pve/qemu-server/{vmid}.conf')
        raw = cfg_path.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        if expected_sha != sha:
            raise Refusal('exact source configuration SHA required before allocation')
        if (work / 'receipt.json').exists():
            raise Refusal('previous attempt exists; inspect it, never allocate twice')
        storage_info = json.loads(command('pvesh', 'get', f'/storage/{storage}', '--output-format', 'json'))
        if storage_info.get('type') != 'rbd' or storage_info.get('pool') != 'vm-data-simple':
            raise Refusal('storage differs from the approved RBD pool')
        # Only this storage's reported capacity is used; no unrelated VM inspection.
        capacity = command('pvesm', 'status', '--storage', storage)
        lines = [line.split() for line in capacity.splitlines() if line.startswith(storage + ' ')]
        if len(lines) != 1 or lines[0][2] != 'active' or int(lines[0][5]) * 1024 < 256 * 1024**3:
            raise Refusal('approved storage inactive or insufficient capacity for tests')
        backup = work / 'template.conf.before'
        with open(backup, 'xb') as out:
            os.chmod(backup, 0o600)
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
        receipt = {'schema': 'truenas-template-data-disk/v1', 'vmid': vmid, 'storage': storage, 'size_gib': 32, 'before_sha256': sha, 'status': 'attempted', 'created_utc': datetime.datetime.now(datetime.timezone.utc).isoformat()}
        atomic(work / 'receipt.json', receipt)
        command('qm', 'set', str(vmid), '--scsi1', f'{storage}:32,discard=on,iothread=1,ssd=1,serial=MANUS-TN-DATA-{vmid}', timeout=180)
        # PVE can append an attached drive to boot. Restore the approved order
        # in a separate operation, never combine it with drive allocation.
        command('qm', 'set', str(vmid), '--boot', before['boot'])
        allocated = config(vmid)
        assert_preserved(before, allocated)
        validate_data(allocated.get('scsi1', ''), vmid, storage, require_base=False)
        if allocated['scsi1'].split(',')[0] == before['scsi0'].split(',')[0]:
            raise Refusal('data volume equals boot volume')
        receipt.update({'data_allocated': allocated['scsi1']})
        atomic(work / 'receipt.json', receipt)
        command('qm', 'template', str(vmid), '--disk', 'scsi1', timeout=180)
        after = config(vmid)
        assert_preserved(before, after)
        validate_base(after, vmid, storage)
        if command('qm', 'status', str(vmid)) != 'status: stopped':
            raise Refusal('template unexpectedly started')
        receipt.update({'status': 'configured', 'result': 'success_apply', 'changed': True, 'data_disk': after['scsi1'], 'after_sha256': hashlib.sha256(cfg_path.read_bytes()).hexdigest(), 'boot_and_efi_preserved': True, 'template_stopped': True})
        atomic(work / 'receipt.json', receipt)
        return receipt


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--vmid', required=True, type=int)
    parser.add_argument('--storage', default='cephfs-lvm')
    parser.add_argument('--expected-config-sha')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--apply', action='store_true')
    mode.add_argument('--verify', action='store_true')
    args = parser.parse_args()
    if not 100 <= args.vmid <= 999999999 or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]*', args.storage):
        parser.error('invalid VMID/storage')
    if args.expected_config_sha and not re.fullmatch(r'[0-9a-f]{64}', args.expected_config_sha):
        parser.error('invalid expected SHA256')
    try:
        result = apply(args.vmid, args.storage, args.expected_config_sha, verify=args.verify)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (Refusal, OSError, subprocess.SubprocessError, ValueError) as error:
        print(json.dumps({'status': 'failed', 'error': str(error), 'changed': None}, sort_keys=True))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
