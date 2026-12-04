#!/usr/bin/env python3
"""Read-only address and planned-subnet checks for the host bootstrap."""
import ipaddress
import json
import subprocess
import sys


def validate(member, member_cidr, egress, egress_cidr, planned, addresses, routes):
    errors = []
    for interface, expected in ((member, member_cidr), (egress, egress_cidr)):
        expected = ipaddress.IPv4Interface(expected)
        found = {
            ipaddress.IPv4Interface(f"{address['local']}/{address['prefixlen']}")
            for device in addresses if device['ifname'] == interface
            for address in device.get('addr_info', []) if address['family'] == 'inet'
        }
        if expected not in found:
            errors.append(f'{interface} does not have expected address {expected}')

    networks = [ipaddress.IPv4Network(cidr, strict=True) for cidr in planned]
    if networks[0].overlaps(networks[1]):
        errors.append('Management and workload subnets overlap')
    existing = []
    for route in routes:
        destination = route.get('dst', 'default')
        if destination == 'default':
            continue
        network = ipaddress.IPv4Network(destination, strict=False)
        if network.prefixlen:
            existing.append(network)
    # Include assigned subnets even if their routes are missing or policy-routed.
    for device in addresses:
        for address in device.get('addr_info', []):
            if address['family'] == 'inet':
                existing.append(ipaddress.IPv4Interface(
                    f"{address['local']}/{address['prefixlen']}"
                ).network)
    for network in networks:
        for other in set(existing):
            if network.overlaps(other):
                errors.append(f'Planned {network} overlaps existing {other}')
    return errors


def main():
    if len(sys.argv) != 7:
        raise ValueError('Expected member interface/CIDR, egress interface/CIDR, management/workload CIDRs')
    member, member_cidr, egress, egress_cidr, management, workload = sys.argv[1:]
    addresses = json.loads(subprocess.check_output(['ip', '-j', '-4', 'address', 'show']))
    routes = json.loads(subprocess.check_output(['ip', '-j', '-4', 'route', 'show', 'table', 'all']))
    errors = validate(member, member_cidr, egress, egress_cidr,
                      [management, workload], addresses, routes)
    if errors:
        print('\n'.join(errors), file=sys.stderr)
        return 1
    print('Expected host addresses and nonoverlapping planned IPv4 subnets verified.')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f'Network preflight failed: {exc}', file=sys.stderr)
        sys.exit(1)
