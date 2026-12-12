import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location(
    'network_check', Path(__file__).resolve().parents[1] / 'microcloud-network-check.py')
network_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(network_check)


class NetworkCheckTests(unittest.TestCase):
    def setUp(self):
        self.addresses = [
            {'ifname': 'br0', 'addr_info': [
                {'family': 'inet', 'local': '192.168.0.13', 'prefixlen': 24}]},
            {'ifname': 'wlo1', 'addr_info': [
                {'family': 'inet', 'local': '192.168.1.254', 'prefixlen': 24}]},
        ]
        self.routes = [{'dst': 'default'}, {'dst': '192.168.0.0/24'}]

    def validate(self, planned=None):
        return network_check.validate(
            'br0', '192.168.0.13/24', 'wlo1', '192.168.1.254/24',
            planned or ['172.28.240.0/24', '172.28.241.0/24'],
            self.addresses, self.routes)

    def test_default_route_does_not_conflict_with_private_ranges(self):
        self.assertEqual(self.validate(), [])

    def test_join_checks_only_addresses_without_reserving_new_networks(self):
        self.routes.append({'dst': '172.28.240.0/24'})
        errors = network_check.validate('br0', '192.168.0.13/24', 'wlo1', '192.168.1.254/24',
                                        [], self.addresses, self.routes)
        self.assertEqual(errors, [])

    def test_rejects_mismatched_active_member_address(self):
        self.addresses[0]['addr_info'][0]['local'] = '192.168.0.99'
        self.assertTrue(any('expected address' in error for error in self.validate()))

    def test_rejects_assigned_wifi_subnet_even_without_route(self):
        self.assertTrue(any('existing 192.168.1.0/24' in error for error in
                            self.validate(['192.168.1.0/24', '172.28.241.0/24'])))

    def test_rejects_vpn_range_in_another_routing_table(self):
        self.routes.append({'dst': '172.28.0.0/16', 'table': 100})
        self.assertTrue(any('existing 172.28.0.0/16' in error for error in self.validate()))

    def test_rejects_overlap_between_planned_networks(self):
        self.assertTrue(any('subnets overlap' in error for error in
                            self.validate(['172.28.240.0/23', '172.28.241.0/24'])))

    def test_requires_network_boundary_for_planned_ranges(self):
        with self.assertRaises(ValueError):
            self.validate(['172.28.240.1/24', '172.28.241.0/24'])

    def test_accepts_owned_management_bridge_but_still_rejects_vpn_overlap(self):
        self.addresses.append({'ifname': 'mc-mgmt', 'addr_info': [
            {'family': 'inet', 'local': '172.28.240.1', 'prefixlen': 24}]})
        self.routes.append({'dst': '172.28.240.0/24', 'dev': 'mc-mgmt', 'protocol': 'kernel'})
        self.routes.append({'dst': '172.28.240.0/24', 'dev': 'mc-mgmt', 'table': '240', 'scope': 'link'})
        self.routes.append({'dst': '172.28.240.0/24', 'dev': 'mc-mgmt', 'table': '241', 'scope': 'link'})
        self.routes.append({'dst': '172.28.241.0/24', 'table': '240', 'type': 'unreachable'})
        arguments = ('br0', '192.168.0.13/24', 'wlo1', '192.168.1.254/24',
                     ['172.28.240.0/24', '172.28.241.0/24'], self.addresses, self.routes)
        owned = {'mc-mgmt': '172.28.240.0/24'}
        self.assertEqual(network_check.validate(*arguments, owned=owned), [])
        self.routes.append({'dst': '172.28.0.0/16', 'dev': 'tun0', 'table': 100})
        self.assertTrue(network_check.validate(*arguments, owned=owned))

    def test_owned_bridge_cannot_hide_an_unexpected_address(self):
        self.addresses.append({'ifname': 'mc-mgmt', 'addr_info': [
            {'family': 'inet', 'local': '172.28.241.1', 'prefixlen': 24}]})
        errors = network_check.validate('br0', '192.168.0.13/24', 'wlo1', '192.168.1.254/24',
            ['172.28.240.0/24', '172.28.241.0/24'], self.addresses, self.routes,
            owned={'mc-mgmt': '172.28.240.0/24'})
        self.assertTrue(errors)


if __name__ == '__main__':
    unittest.main()
