#!/usr/bin/env python3
"""Read-only address and planned-subnet checks for the host bootstrap."""
import ipaddress
import json
import subprocess
import sys
import argparse


def validate(member, member_cidr, egress, egress_cidr, planned, addresses, routes, owned=None):
    owned = {name: ipaddress.IPv4Network(cidr) for name, cidr in (owned or {}).items()}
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
    if any(left.overlaps(right) for index, left in enumerate(networks) for right in networks[index + 1:]):
        errors.append('Management and workload subnets overlap')
    existing = []
    for route in routes:
        destination = route.get('dst', 'default')
        if destination == 'default':
            continue
        network = ipaddress.IPv4Network(destination, strict=False)
        owner = owned.get(route.get('dev'))
        if owner and route.get('protocol') == 'kernel' and network.subnet_of(owner):
            continue
        if (owner == network and str(route.get('table')) in ('240', '241') and
                route.get('scope') == 'link' and not route.get('gateway')):
            continue
        if owned and str(route.get('table')) == '240' and route.get('type') == 'unreachable' and network in networks:
            continue
        if network.prefixlen:
            existing.append(network)
    # Include assigned subnets even if their routes are missing or policy-routed.
    for device in addresses:
        for address in device.get('addr_info', []):
            if address['family'] == 'inet':
                assigned = ipaddress.IPv4Interface(
                    f"{address['local']}/{address['prefixlen']}"
                ).network
                if owned.get(device['ifname']) != assigned:
                    existing.append(assigned)
    for network in networks:
        for other in set(existing):
            if network.overlaps(other):
                errors.append(f'Planned {network} overlaps existing {other}')
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--owned-networks', type=json.loads, default={})
    parser.add_argument('inputs', nargs='+')
    args = parser.parse_args()
    if len(args.inputs) not in (4, 6):
        raise ValueError('Expected member/egress interface/CIDR pairs, optionally followed by two planned CIDRs')
    member, member_cidr, egress, egress_cidr = args.inputs[:4]
    addresses = json.loads(subprocess.check_output(['ip', '-j', '-4', 'address', 'show']))
    routes = json.loads(subprocess.check_output(['ip', '-j', '-4', 'route', 'show', 'table', 'all']))
    errors = validate(member, member_cidr, egress, egress_cidr,
                      args.inputs[4:], addresses, routes, owned=args.owned_networks)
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
