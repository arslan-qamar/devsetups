import copy
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location(
    'configure_microcloud', Path(__file__).resolve().parents[1] / 'configure-microcloud.py')
wizard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wizard)


class DiskSafetyTests(unittest.TestCase):
    def setUp(self):
        self.disk = dict(name='/dev/testdisk', type='disk', serial='SERIAL', size=1000,
                         stable_id='/dev/disk/by-id/test-SERIAL', mountpoints=[None], ro=False, rm=False)

    def test_rejects_root_filesystem_in_nested_mapping(self):
        self.disk['children'] = [dict(name='/dev/testdisk1', type='part', mountpoints=[None], children=[
            dict(name='/dev/mapper/root', type='lvm', mountpoints=['/'])])]
        self.assertTrue(wizard.disk_rejection(self.disk, set()))

    def test_rejects_swap_on_a_partition(self):
        self.disk['children'] = [dict(name='/dev/testdisk1', type='part', mountpoints=['[SWAP]'])]
        self.assertIn('swap', wizard.disk_rejection(self.disk, set()))

    def test_rejects_unmounted_active_encrypted_mapping(self):
        self.disk['children'] = [dict(name='/dev/mapper/crypt', type='crypt', mountpoints=[None])]
        self.assertIn('mapped', wizard.disk_rejection(self.disk, set()))

    def test_rejects_disk_attached_to_stopped_vm(self):
        self.assertIn('libvirt', wizard.disk_rejection(self.disk, {'/dev/testdisk'}))

    def test_rejects_partition_attached_to_vm(self):
        self.disk['children'] = [dict(name='/dev/testdisk1', type='part', mountpoints=[None])]
        self.assertIn('libvirt', wizard.disk_rejection(self.disk, {'/dev/testdisk1'}))

    def test_rejects_missing_stable_id_and_readonly_disks(self):
        self.disk['stable_id'] = ''
        self.assertTrue(wizard.disk_rejection(self.disk, set()))
        self.disk['stable_id'] = '/dev/disk/by-id/test-SERIAL'
        self.disk['ro'] = True
        self.assertTrue(wizard.disk_rejection(self.disk, set()))

    def test_clean_disk_does_not_trigger_a_write(self):
        execute = mock.Mock()
        with mock.patch.object(wizard, 'recheck_disk', return_value=self.disk), \
                mock.patch.object(wizard, 'storage_signatures', return_value=[]):
            wizard.prepare_storage(self.disk, ask=mock.Mock(), execute=execute)
        execute.assert_not_called()

    def test_rejects_zfs_without_offering_erasure(self):
        execute, ask = mock.Mock(), mock.Mock()
        with mock.patch.object(wizard, 'recheck_disk', return_value=self.disk), \
                mock.patch.object(wizard, 'storage_signatures', return_value=['zfs_member']):
            with self.assertRaisesRegex(ValueError, 'recovery/adoption'):
                wizard.prepare_storage(self.disk, ask=ask, execute=execute)
        execute.assert_not_called()
        ask.assert_not_called()

    def test_erasure_requires_exact_disk_specific_confirmation(self):
        execute = mock.Mock()
        with mock.patch.object(wizard, 'recheck_disk', return_value=self.disk), \
                mock.patch.object(wizard, 'storage_signatures', return_value=['gpt']):
            with self.assertRaisesRegex(ValueError, 'cancelled'):
                wizard.prepare_storage(self.disk, ask=lambda _: 'yes', execute=execute)
        execute.assert_not_called()

    def test_disk_change_after_confirmation_blocks_writes(self):
        execute = mock.Mock()
        with mock.patch.object(wizard, 'recheck_disk', side_effect=[self.disk, ValueError('changed')]), \
                mock.patch.object(wizard, 'storage_signatures', return_value=['gpt']):
            with self.assertRaisesRegex(ValueError, 'changed'):
                wizard.prepare_storage(self.disk, ask=lambda _: 'ERASE SERIAL', execute=execute)
        execute.assert_not_called()

    def test_wipes_only_selected_partition_and_disk_after_confirmation(self):
        self.disk['children'] = [dict(name='/dev/testdisk1', type='part', mountpoints=[None])]
        raw = copy.deepcopy(self.disk)
        del raw['children']
        execute = mock.Mock()
        with mock.patch.object(wizard, 'recheck_disk', side_effect=[self.disk, self.disk, raw]), \
                mock.patch.object(wizard, 'storage_signatures', side_effect=[['gpt', 'ext4'], []]):
            wizard.prepare_storage(self.disk, ask=lambda _: 'ERASE SERIAL', execute=execute)
        self.assertEqual(execute.call_args_list, [
            mock.call(['wipefs', '--all', '--backup', '--lock=yes', '--', '/dev/testdisk1']),
            mock.call(['wipefs', '--all', '--backup', '--lock=yes', '--', self.disk['stable_id']]),
            mock.call(['udevadm', 'settle', '--timeout=10']),
        ])

    def test_recheck_refuses_replaced_disk(self):
        changed = {**self.disk, 'serial': 'OTHER'}
        with mock.patch.object(wizard, 'disks', return_value=[changed]):
            with self.assertRaisesRegex(ValueError, 'identity changed'):
                wizard.recheck_disk(self.disk)


class ConfigurationTests(unittest.TestCase):
    def test_nmcli_dns_list_separators(self):
        self.assertEqual(wizard.parse_dns('119.40.106.35 | 119.40.106.36\n192.168.0.1'),
                         ['119.40.106.35', '119.40.106.36', '192.168.0.1'])

    def test_network_defaults_accept_actual_nmcli_dns_format(self):
        device = dict(name='br0', profile='uuid', addresses=['192.168.0.13/24'])
        with mock.patch.object(wizard, 'run', side_effect=['192.168.0.1', '119.40.106.35 | 192.168.0.1']), \
                mock.patch('builtins.input', side_effect=['', '', '']):
            settings = wizard.network_settings(device, internet=False)
        self.assertEqual(settings['dns'], ['119.40.106.35', '192.168.0.1'])

    def test_compatible_release_pair_is_explicit(self):
        self.assertEqual(wizard.release_pair({'ID': 'ubuntu', 'VERSION_ID': '24.04'}),
                         ('2/stable', '5.21/stable'))
        with self.assertRaises(ValueError):
            wizard.release_pair({'ID': 'ubuntu', 'VERSION_ID': '20.04'})

    def test_yaml_values_are_quoted_and_previous_vars_are_preserved(self):
        import yaml
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'vars.yml'
            output.write_text('previous: true\n')
            values = {'device': 'disk: # serial', 'confirmed': True, 'dns': ['192.168.0.1']}
            wizard.write_vars(output, values)
            self.assertEqual(yaml.safe_load(output.read_text()), values)
            backups = list(Path(directory).glob('*.bak'))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(), 'previous: true\n')

    def test_failed_network_reapply_restores_previous_profile(self):
        device = dict(name='br0', profile='uuid')
        with mock.patch.object(wizard, 'run', return_value='auto'), \
                mock.patch.object(wizard, 'privileged', side_effect=[None, wizard.subprocess.CalledProcessError(1, 'nmcli'), None, None]) as execute:
            with self.assertRaises(wizard.subprocess.CalledProcessError):
                wizard.apply_network(device, {'method': 'manual'})
            self.assertIn(mock.call(['nmcli', 'connection', 'modify', 'uuid', 'uuid', 'ipv4.method', 'auto']),
                          execute.call_args_list)


if __name__ == '__main__':
    unittest.main()
