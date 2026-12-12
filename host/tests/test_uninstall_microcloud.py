import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import call, patch


SPEC = importlib.util.spec_from_file_location(
    'uninstall_microcloud', Path(__file__).resolve().parents[1] / 'uninstall-microcloud.py')
uninstall = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(uninstall)


class StorageCleanupTests(unittest.TestCase):
    disk = '/dev/disk/by-id/nvme-test'

    def device_with_zfs_gpt(self):
        return {'name': '/dev/nvme0n1', 'type': 'disk', 'serial': 'test', 'pttype': 'gpt', 'ro': False,
                'children': [{'name': f'/dev/nvme0n1p{number}', 'type': 'part', 'partn': number,
                              'parttype': guid, 'ro': False} for number, guid in uninstall.ZFS_PARTITIONS.items()]}

    def test_reset_removes_partition_signatures_before_the_whole_disk_gpt(self):
        retired = self.device_with_zfs_gpt()
        raw = {'name': '/dev/nvme0n1', 'type': 'disk', 'serial': 'test', 'ro': False}
        with patch.object(uninstall, 'storage_pool', return_value=(retired, None)), \
                patch.object(uninstall, 'inspect_storage_disk', return_value=(raw, set())), \
                patch.object(uninstall, 'run', return_value=''), patch.object(uninstall, 'execute') as execute:
            uninstall.reset_storage_disk(self.disk, retired)
        self.assertEqual(execute.call_args_list, [
            call('wipefs', '--all', '--lock=yes', '--', '/dev/nvme0n1p1'),
            call('wipefs', '--all', '--lock=yes', '--', '/dev/nvme0n1p9'),
            call('wipefs', '--all', '--lock=yes', '--', self.disk),
            call('udevadm', 'settle', '--timeout=10'),
        ])

    def test_rejects_an_unexpected_partition_before_reset(self):
        device = self.device_with_zfs_gpt()
        device['children'][0]['fstype'] = 'ext4'
        with patch.object(uninstall, 'run', return_value=json.dumps({'blockdevices': [device]})):
            with self.assertRaisesRegex(ValueError, 'unexpected or active partition'):
                uninstall.inspect_storage_disk(self.disk)

    def test_accepts_retired_zfs_gpt_without_an_imported_pool(self):
        device = self.device_with_zfs_gpt()
        with patch.object(uninstall, 'inspect_storage_disk', return_value=(device, set())), \
                patch.object(uninstall.shutil, 'which', return_value='/usr/sbin/zpool'), \
                patch.object(uninstall, 'run', return_value=''):
            self.assertEqual(uninstall.storage_pool(self.disk), (device, None))


class RouteCleanupTests(unittest.TestCase):
    def test_removes_only_matching_policy_rules_and_routes(self):
        rules = [
            {'priority': 10240, 'src': '172.28.240.0', 'srclen': 24, 'table': '240'},
            {'priority': 10241, 'src': '172.28.241.0', 'srclen': 24, 'table': '241'},
            {'priority': 10241, 'src': '10.10.10.0', 'srclen': 24, 'table': '241'},
            {'priority': 32766, 'table': 'main'},
        ]
        routes = [
            {'dst': '172.28.241.0/24', 'type': 'unreachable', 'table': '240'},
            {'dst': '172.28.240.0/24', 'dev': 'mc-mgmt', 'table': '241'},
            {'dst': 'default', 'dev': 'eth9', 'metric': 100, 'gateway': '10.0.0.1', 'table': '240'},
            {'dst': 'default', 'dev': 'wlo1', 'metric': 100, 'gateway': '192.168.1.1', 'table': '240'},
            {'dst': 'default', 'dev': 'wlo1', 'metric': 100, 'gateway': '192.168.1.1', 'table': 'main'},
        ]
        settings = {'management_workload_cidr': '172.28.241.0/24',
                    'management_workload_bridge': 'mc-workloads',
                    'management_egress_interface': 'wlo1', 'management_workload_egress_interface': 'enp4s0'}
        with patch.object(uninstall, 'run', side_effect=[json.dumps(rules), json.dumps(routes)]), \
                patch.object(uninstall, 'execute') as execute:
            uninstall.remove_routes(settings)
        self.assertEqual(execute.call_args_list, [
            call('ip', '-4', 'rule', 'del', 'priority', '10240', 'from', '172.28.240.0/24', 'lookup', '240'),
            call('ip', '-4', 'route', 'del', 'unreachable', '172.28.241.0/24', 'table', '240'),
            call('ip', '-4', 'route', 'del', 'default', 'via', '192.168.1.1', 'dev', 'wlo1',
                 'metric', '100', 'table', '240'),
            call('ip', '-4', 'rule', 'del', 'priority', '10241', 'from', '172.28.241.0/24', 'lookup', '241'),
            call('ip', '-4', 'route', 'del', '172.28.240.0/24', 'dev', 'mc-mgmt', 'table', '241'),
        ])

    def test_host_key_cleanup_targets_only_the_management_ip_as_the_setup_user(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            known_hosts = home / '.ssh' / 'known_hosts'
            known_hosts.parent.mkdir()
            known_hosts.touch()
            command = ('runuser', '-u', 'setup-user', '--', 'ssh-keygen', '-f', known_hosts)
            with patch.object(uninstall.subprocess, 'run', return_value=subprocess.CompletedProcess(
                    [], 0, stdout='matched', stderr='')) as lookup, patch.object(uninstall, 'execute') as execute:
                uninstall.remove_management_host_key('setup-user', home)
            lookup.assert_called_once_with([*command, '-F', '172.28.240.2'], capture_output=True, text=True)
            execute.assert_called_once_with(*command, '-R', '172.28.240.2')

    def test_login_key_cleanup_targets_only_the_dedicated_pair(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            ssh = home / '.ssh'
            ssh.mkdir()
            for name in ('microcloud-management', 'microcloud-management.pub', 'id_ed25519'):
                (ssh / name).touch()
            with patch.object(uninstall, 'execute') as execute:
                uninstall.remove_management_login_keys('setup-user', home)
            self.assertEqual(execute.call_args_list, [
                call('runuser', '-u', 'setup-user', '--', 'unlink', ssh / 'microcloud-management'),
                call('runuser', '-u', 'setup-user', '--', 'unlink', ssh / 'microcloud-management.pub'),
            ])


if __name__ == '__main__':
    unittest.main()
