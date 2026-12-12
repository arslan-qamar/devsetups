import copy
import importlib.util
import json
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
                mock.patch.object(wizard, 'storage_signatures', return_value=['ceph_bluestore']):
            with self.assertRaisesRegex(ValueError, 'cancelled'):
                wizard.prepare_storage(self.disk, ask=lambda _: 'yes', execute=execute,
                                       erase_existing_storage=True)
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
                mock.patch.object(wizard, 'storage_signatures', side_effect=[['gpt', 'zfs_member'], []]):
            wizard.prepare_storage(self.disk, ask=lambda _: 'ERASE SERIAL', execute=execute,
                                   erase_existing_storage=True)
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
    def test_join_wizard_generates_minimal_vars_without_libvirt_or_subnet_prompts(self):
        import json
        import yaml
        disk = dict(name='/dev/vdb', type='disk', size=80 * 2**30, serial='test-data',
                    stable_id='/dev/disk/by-id/virtio-test-data', mountpoints=[None])
        member = dict(name='ens8', kind='ethernet', profile='member',
                      addresses=['192.168.0.25/24'], address='192.168.0.25/24',
                      gateway='192.168.0.1', dns=['192.168.0.1'])
        egress = dict(name='ens7', kind='ethernet', profile='egress',
                      addresses=['192.168.121.212/24'], address='192.168.121.212/24',
                      gateway='192.168.121.1', dns=['192.168.121.1'])
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'join.yml'
            with mock.patch.object(wizard.sys, 'argv', ['configure', '--role', 'join', '--output', str(output)]), \
                    mock.patch.object(wizard.sys.stdin, 'isatty', return_value=True), \
                    mock.patch.object(wizard.shutil, 'which', side_effect=lambda tool: None if tool in ('virsh', 'qemu-system-x86_64') else '/usr/bin/tool'), \
                    mock.patch.object(wizard, 'disks', return_value=[disk]), \
                    mock.patch.object(wizard, 'interfaces', return_value=[member, egress]), \
                    mock.patch.object(wizard, 'choose', side_effect=[disk, member, egress]), \
                    mock.patch.object(wizard, 'network_settings', side_effect=[member, egress]), \
                    mock.patch.object(wizard, 'confirm', return_value=True), \
                    mock.patch.object(wizard, 'run', side_effect=[json.dumps([]), json.dumps([])]) as run, \
                    mock.patch.object(wizard.platform, 'freedesktop_os_release', return_value={'ID': 'ubuntu', 'VERSION_ID': '24.04'}), \
                    mock.patch.object(wizard, 'prepare_storage'), \
                    mock.patch.object(wizard, 'profile_changes', return_value={}), \
                    mock.patch.object(wizard, 'apply_network'), \
                    mock.patch.object(wizard, 'next_step') as next_step, \
                    mock.patch('builtins.input', side_effect=AssertionError('Unexpected subnet prompt')):
                wizard.main()
            values = yaml.safe_load(output.read_text())
            self.assertEqual(values['microcloud_node_role'], 'join')
            self.assertNotIn('microcloud_management_cidr', values)
            self.assertNotIn('microcloud_workload_cidr', values)
            self.assertEqual(values['microcloud_min_root_available_gib'], 20)
            self.assertEqual(run.call_count, 2)
            next_step.assert_called_once_with(output, 'join')

    def test_disk_inventory_on_compute_only_node_does_not_require_libvirt(self):
        with mock.patch.object(wizard.shutil, 'which', return_value=None), \
                mock.patch.object(wizard, 'run') as run:
            self.assertEqual(wizard.libvirt_disk_paths(), set())
            run.assert_not_called()

    def test_join_action_uses_selected_mode_and_vars_without_initializing(self):
        with mock.patch.object(wizard, 'choose', return_value='Apply bootstrap'), \
                mock.patch.object(wizard.subprocess, 'run') as run:
            wizard.next_step(Path('/tmp/join vars.yml'), 'join')
        arguments = run.call_args.args[0]
        inputs = json.loads(arguments[-1])
        self.assertEqual(inputs['microcloud_node_role'], 'join')
        self.assertEqual(inputs['microcloud_vars_file'], '/tmp/join vars.yml')
        self.assertNotIn('init', arguments)
        self.assertNotIn('join', arguments)

    def test_nmcli_dns_list_separators(self):
        self.assertEqual(wizard.parse_dns('119.40.106.35 | 119.40.106.36\n192.168.0.1'),
                         ['119.40.106.35', '119.40.106.36', '192.168.0.1'])

    def test_platform_setup_provisions_missing_management_vm_with_its_own_vars(self):
        with tempfile.TemporaryDirectory() as directory:
            variables = Path(directory) / 'reviewed management.yml'
            variables.touch()
            with mock.patch.object(wizard, 'choose', return_value='Use an existing vars file'), \
                    mock.patch.object(wizard, 'confirm', side_effect=[True, False]), \
                    mock.patch.object(wizard, 'offer_cluster_initialization', return_value=True) as initialize, \
                    mock.patch('builtins.input', return_value=str(variables)), \
                    mock.patch.object(wizard.subprocess, 'run') as run:
                wizard.offer_management_vm(Path('/tmp/host vars.yml'))
            initialize.assert_called_once_with(Path('/tmp/host vars.yml'))
            management = run.call_args.args[0]
            self.assertIn(str(wizard.HERE / 'microcloud-management' / 'provision.yml'), management)
            self.assertEqual(json.loads(management[-1]), {'management_vars_file': str(variables)})

    def test_platform_resumes_with_existing_management_network(self):
        settings = {
            'microcloud_member_interface': 'wlo1', 'microcloud_member_address': '192.168.1.254/24',
            'microcloud_egress_interface': 'enp4s0', 'microcloud_egress_address': '192.168.2.12/24',
            'microcloud_management_cidr': '172.28.240.0/24', 'microcloud_workload_cidr': '172.28.241.0/24',
        }
        owned = {'mc-mgmt': '172.28.240.0/24'}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'host.yml'
            path.write_text(json.dumps(settings))
            with mock.patch.object(wizard, 'platform_stages', return_value=(True, True, False, owned)), \
                    mock.patch.object(wizard, 'confirm', return_value=True), \
                    mock.patch.object(wizard, 'run', return_value='[]'), \
                    mock.patch.object(wizard.network_check, 'validate', return_value=[]) as validate, \
                    mock.patch.object(wizard, 'bootstrap_playbook') as bootstrap, \
                    mock.patch.object(wizard, 'offer_management_vm') as management:
                wizard.next_step(path)
            bootstrap.assert_not_called()
            management.assert_called_once_with(path, ready=True)
            self.assertEqual(validate.call_args.kwargs['owned'], owned)

    def test_management_tunnel_runs_after_vm_provisioning_when_approved(self):
        with tempfile.TemporaryDirectory() as directory:
            variables = Path(directory) / 'management.yml'
            key = Path(directory) / 'management-key'
            variables.write_text('management_lxd_address: 192.0.2.10\n')
            key.touch()
            with mock.patch.object(wizard, 'choose', return_value='Use an existing vars file'), \
                    mock.patch.object(wizard, 'confirm', side_effect=[True, True]), \
                    mock.patch.object(wizard, 'offer_cluster_initialization', return_value=True), \
                    mock.patch('builtins.input', side_effect=[str(variables), str(key)]), \
                    mock.patch.object(wizard.subprocess, 'run') as run:
                wizard.offer_management_vm(Path('/tmp/host vars.yml'))
            management, tunnel = [call.args[0] for call in run.call_args_list]
            self.assertIn(str(wizard.HERE / 'microcloud-management' / 'provision.yml'), management)
            self.assertEqual(tunnel[-6:], [
                str(wizard.HERE / 'microcloud-management' / 'configure-broker-tunnel.py'),
                '--setup-broker', '--private-key', str(key), '--lxd-address', '192.0.2.10',
            ])

    def test_cluster_init_rechecks_saved_disk_and_skips_existing_cluster(self):
        with tempfile.TemporaryDirectory() as directory:
            variables = Path(directory) / 'host.yml'
            disk = '/dev/disk/by-id/nvme-test'
            variables.write_text(f'microcloud_storage_device: {disk}\n'
                                 'microcloud_member_address: 192.168.0.28/24\n'
                                 'microcloud_member_interface: enp4s0\n'
                                 'microcloud_egress_interface: wlo1\n')
            with mock.patch.object(wizard, 'local_lxd_clustered', side_effect=[False, True, True]), \
                    mock.patch.object(wizard, 'confirm', return_value=True) as confirm, \
                    mock.patch.object(wizard, 'privileged') as privileged:
                self.assertTrue(wizard.offer_cluster_initialization(variables))
                self.assertTrue(wizard.offer_cluster_initialization(variables))
            confirm.assert_called_once()
            self.assertEqual(privileged.call_args_list, [
                mock.call(['bash', str(wizard.HERE / 'microcloud-preflight.sh'), '--storage-device', disk,
                           '--member-interface', 'enp4s0', '--egress-interface', 'wlo1']),
                mock.call(['/snap/bin/microcloud', 'init']),
            ])

    def test_generate_management_vars_uses_host_defaults(self):
        import yaml

        with tempfile.TemporaryDirectory() as directory:
            host_vars = Path(directory) / 'host.yml'
            output = Path(directory) / 'management.yml'
            public_key = Path(directory) / 'management.pub'
            public_key.write_text('ssh-ed25519 public-key operator\n')
            host_vars.write_text('microcloud_egress_interface: wlo1\n'
                                 'microcloud_member_interface: enp4s0\n'
                                 'microcloud_member_address: 192.168.0.28/24\n')
            with mock.patch('builtins.input', side_effect=[str(public_key)] + [''] * 8), \
                    mock.patch.object(wizard, 'run', side_effect=[
                        'fingerprint', '[{"ifname":"wlo1"},{"ifname":"enp4s0"}]', '192.168.1.1']), \
                    mock.patch.object(wizard, 'confirm', return_value=True):
                self.assertTrue(wizard.generate_management_vars(host_vars, output))
            values = yaml.safe_load(output.read_text())
            self.assertEqual(values['management_ssh_public_key'], 'ssh-ed25519 public-key')
            self.assertEqual(values['management_lxd_address'], '192.168.0.28')
            self.assertEqual(values['management_workload_gateway'], '172.28.241.1')
            self.assertEqual(values['management_egress_gateway'], '192.168.1.1')

    def test_missing_management_public_key_can_be_recovered_without_replacing_private_key(self):
        with tempfile.TemporaryDirectory() as directory:
            host_vars = Path(directory) / 'host.yml'
            private_key = Path(directory) / 'management'
            public_key = private_key.with_suffix('.pub')
            host_vars.write_text('{}\n')
            private_key.write_text('existing private key')
            with mock.patch('builtins.input', return_value=str(public_key)), \
                    mock.patch.object(wizard, 'confirm', return_value=True), \
                    mock.patch.object(wizard, 'run', side_effect=['ssh-ed25519 recovered', 'fingerprint', '[]']) as run, \
                    mock.patch.object(wizard.subprocess, 'run') as execute:
                with self.assertRaisesRegex(ValueError, 'Unknown or unsupported host interface'):
                    wizard.generate_management_vars(host_vars, Path(directory) / 'management.yml')
            run.assert_any_call(['ssh-keygen', '-y', '-f', str(private_key)])
            execute.assert_not_called()
            self.assertEqual(private_key.read_text(), 'existing private key')
            self.assertEqual(public_key.read_text(), 'ssh-ed25519 recovered\n')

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

    def test_network_reapply_rejects_profile_that_stays_on_dhcp(self):
        device = dict(name='enp4s0', profile='uuid')
        with mock.patch.object(wizard, 'run', side_effect=['auto', 'uuid', 'auto']), \
                mock.patch.object(wizard, 'repair_netplan_dhcp', return_value=False), \
                mock.patch.object(wizard, 'privileged') as execute:
            with self.assertRaisesRegex(ValueError, 'did not retain a manual IPv4 profile'):
                wizard.apply_network(device, {'method': 'manual'})
        execute.assert_any_call(
            ['nmcli', 'connection', 'modify', 'uuid', 'uuid', 'ipv4.method', 'auto'])

    def test_netplan_dhcp_repair_rolls_back_if_profile_stays_on_dhcp(self):
        device = dict(name='enp4s0', profile='uuid')
        filename = '/run/NetworkManager/system-connections/netplan-enp4s0.nmconnection'
        with mock.patch.object(wizard.shutil, 'which', return_value='/usr/sbin/netplan'), \
                mock.patch.object(wizard, 'run', return_value=f'uuid:{filename}'), \
                mock.patch.object(wizard, 'manual_profile_active', return_value=False), \
                mock.patch.object(wizard, 'privileged', return_value='true') as execute:
            self.assertFalse(wizard.repair_netplan_dhcp(device))
        set_command = ['netplan', 'set', '--origin-hint', '99-devsetups-microcloud-enp4s0']
        execute.assert_any_call(set_command + ['ethernets.enp4s0.dhcp4=false'])
        execute.assert_any_call(set_command + ['ethernets.enp4s0.dhcp4=null'])
        execute.assert_any_call(['nmcli', 'connection', 'load', filename])


if __name__ == '__main__':
    unittest.main()
