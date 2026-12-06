#!/usr/bin/env python3
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('template_disk', Path(__file__).resolve().parents[1] / 'scripts/truenas-template-data-disk.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class Guards(unittest.TestCase):
    def setUp(self):
        self.conf = {'template': '1', 'name': 'truenas-ce-2510-template', 'bios': 'ovmf', 'machine': 'q35', 'boot': 'order=scsi0', 'onboot': '0', 'net0': 'virtio=02:00:00:00:00:01,bridge=vmbr1,link_down=1', 'scsi0': 'cephfs-lvm:base-9014-disk-1,serial=MANUS-TN-9014,size=32G', 'efidisk0': 'cephfs-lvm:base-9014-disk-0,size=1M'}
        self.data = 'cephfs-lvm:base-9014-disk-2,discard=on,iothread=1,ssd=1,serial=MANUS-TN-DATA-9014,size=32G'

    def test_approved_base(self):
        m.validate_base(self.conf, 9014, 'cephfs-lvm')

    def test_approved_two_disk_base(self):
        self.conf['scsi1'] = self.data
        m.validate_base(self.conf, 9014, 'cephfs-lvm')

    def test_template_required(self):
        self.conf['template'] = '0'
        with self.assertRaises(m.Refusal):
            m.validate_base(self.conf, 9014, 'cephfs-lvm')

    def test_isolation_required(self):
        self.conf['net0'] = self.conf['net0'].replace('link_down=1', 'link_down=0')
        with self.assertRaises(m.Refusal):
            m.validate_base(self.conf, 9014, 'cephfs-lvm')

    def test_extra_disk_refused(self):
        self.conf['scsi2'] = self.data
        with self.assertRaises(m.Refusal):
            m.validate_base(self.conf, 9014, 'cephfs-lvm')

    def test_unconverted_data_refused(self):
        self.conf['scsi1'] = self.data.replace(':base-', ':vm-')
        with self.assertRaises(m.Refusal):
            m.validate_base(self.conf, 9014, 'cephfs-lvm')

    def test_wrong_boot_serial_refused(self):
        self.conf['scsi0'] = self.conf['scsi0'].replace('MANUS-TN-9014', 'MANUS-TN-DATA-9014')
        with self.assertRaises(m.Refusal):
            m.validate_base(self.conf, 9014, 'cephfs-lvm')

    def test_wrong_size_refused(self):
        with self.assertRaises(m.Refusal):
            m.validate_data(self.data.replace('size=32G', 'size=64G'), 9014, 'cephfs-lvm', require_base=True)

    def test_wrong_storage_refused(self):
        with self.assertRaises(m.Refusal):
            m.validate_data(self.data.replace('cephfs-lvm:', 'other:'), 9014, 'cephfs-lvm', require_base=True)

    def test_wrong_owner_refused(self):
        with self.assertRaises(m.Refusal):
            m.validate_data(self.data.replace('base-9014-', 'base-9019-'), 9014, 'cephfs-lvm', require_base=True)

    def test_boot_mutation_refused(self):
        changed = dict(self.conf, scsi0='changed')
        with self.assertRaises(m.Refusal):
            m.assert_preserved(self.conf, changed)

    def test_data_only_delta(self):
        m.assert_preserved(self.conf, dict(self.conf, scsi1=self.data))

    def test_description_mutation_refused(self):
        with self.assertRaises(m.Refusal):
            m.assert_preserved(self.conf, dict(self.conf, description='unexpected'))

    def test_raw_allocation_can_be_checked_before_conversion(self):
        m.validate_data(self.data.replace(':base-', ':vm-'), 9014, 'cephfs-lvm', require_base=False)


if __name__ == '__main__':
    unittest.main()
