#!/usr/bin/env python3
"""Interactive host inputs and explicitly confirmed raw-disk preparation."""
import argparse
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('network_check', HERE / 'microcloud-network-check.py')
network_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(network_check)


def run(argv):
    return subprocess.check_output(argv, text=True).strip()


def privileged(argv, capture=False):
    command = ([] if os.geteuid() == 0 else ['sudo']) + argv
    if capture:
        return run(command)
    subprocess.run(command, check=True)


def walk(device):
    yield device
    for child in device.get('children', []):
        yield from walk(child)


def stable_id(device, directory=Path('/dev/disk/by-id')):
    matches = [entry for entry in directory.glob('*')
               if '-part' not in entry.name and entry.resolve() == Path(device['name']).resolve()]
    matches.sort(key=lambda entry: (not entry.name.startswith(('nvme-Samsung', 'ata-')), entry.name))
    return str(matches[0]) if matches else ''


def disks():
    inventory = json.loads(run([
        'lsblk', '--json', '--bytes', '--paths', '--output',
        'NAME,TYPE,SIZE,MODEL,SERIAL,MOUNTPOINTS,FSTYPE,RO,RM']))['blockdevices']
    result = []
    for device in inventory:
        if device['type'] == 'disk':
            device['stable_id'] = stable_id(device)
            result.append(device)
    return result


def libvirt_disk_paths():
    paths = set()
    if not shutil.which('virsh'):
        return paths
    for domain in run(['virsh', '-c', 'qemu:///system', 'list', '--all', '--name']).splitlines():
        xml = ET.fromstring(run(['virsh', '-c', 'qemu:///system', 'dumpxml', domain]))
        for source in xml.findall('.//disk//source'):
            for attribute in ('dev', 'file'):
                if source.get(attribute):
                    paths.add(str(Path(source.get(attribute)).resolve()))
    return paths


def disk_rejection(device, vm_paths):
    if device.get('ro'):
        return 'read-only disk'
    if device.get('rm'):
        return 'removable media'
    if not device.get('stable_id'):
        return 'no stable whole-disk ID'
    for node in walk(device):
        if any(node.get('mountpoints') or []):
            return 'mounted filesystem or active swap (system/data disk)'
        if node['type'] not in ('disk', 'part'):
            return 'active mapped/LVM/encrypted device'
        if str(Path(node['name']).resolve()) in vm_paths:
            return 'referenced by a libvirt VM (including stopped VMs)'
    return ''


def identity(device):
    return (device['stable_id'], device.get('serial'), device['size'], device['name'])


def recheck_disk(selected):
    current = next((device for device in disks()
                    if device['stable_id'] == selected['stable_id']), None)
    if current is None or identity(current) != identity(selected):
        raise ValueError('Disk identity changed. Restart selection before preparing storage.')
    reason = disk_rejection(current, libvirt_disk_paths())
    if reason:
        raise ValueError(f'Storage preparation refused: {reason}')
    return current


def storage_signatures(device):
    results = []
    for node in walk(device):
        output = privileged(['wipefs', '--no-act', '--noheadings', '--output', 'TYPE',
                             '--', node['name']], capture=True)
        if output:
            results.extend(output.splitlines())
    return results


def prepare_storage(selected, ask=input, execute=privileged):
    """Wipe only an eligible, revalidated disk after a serial-specific confirmation."""
    current = recheck_disk(selected)
    signatures = storage_signatures(current)
    if any(value.strip() in ('zfs_member', 'ceph_bluestore') for value in signatures):
        raise ValueError('Existing ZFS/Ceph storage requires recovery/adoption; this wizard will not erase it.')
    if not signatures and not current.get('children'):
        print('Selected disk is already raw; no preparation writes are needed.')
        return
    token = 'ERASE ' + (current.get('serial') or Path(current['stable_id']).name)
    print(f"\nPreparing {current['stable_id']} destroys ALL partitions/data on that disk.")
    print('Signature backups are saved by wipefs in the sudo user home; these are not data backups.')
    if ask(f'Type {token} to prepare it, or press Enter to cancel: ').strip() != token:
        raise ValueError('Disk preparation cancelled; no disk writes performed.')
    # Revalidate after the prompt, including new mounts and VM attachments.
    current = recheck_disk(current)
    for child in current.get('children', []):
        execute(['wipefs', '--all', '--backup', '--lock=yes', '--', child['name']])
    execute(['wipefs', '--all', '--backup', '--lock=yes', '--', current['stable_id']])
    execute(['udevadm', 'settle', '--timeout=10'])
    current = recheck_disk(current)
    if current.get('children') or storage_signatures(current):
        raise ValueError('Disk is not yet raw. Review the device/partition rescan before continuing.')
    print('Disk is raw and signature-free. MicroCloud will create ZFS during initialization.')


def interfaces():
    result = []
    for link in json.loads(run(['ip', '-j', 'link', 'show'])):
        name = link['ifname']
        if name == 'lo' or name.startswith(('virbr', 'vnet', 'veth', 'tap', 'docker', 'br-')) or link.get('master'):
            continue
        if 'UP' not in link.get('flags', []):
            continue
        profile = run(['nmcli', '-g', 'GENERAL.CON-UUID', 'device', 'show', name])
        kind = run(['nmcli', '-g', 'GENERAL.TYPE', 'device', 'show', name])
        if not profile or profile == '--' or kind not in ('ethernet', 'wifi', 'bridge'):
            continue
        addresses = json.loads(run(['ip', '-j', '-4', 'address', 'show', 'dev', name]))[0]
        cidrs = [f"{entry['local']}/{entry['prefixlen']}" for entry in addresses.get('addr_info', [])
                 if entry['scope'] == 'global']
        result.append({'name': name, 'kind': kind, 'profile': profile, 'addresses': cidrs})
    return sorted(result, key=lambda device: (device['kind'] == 'wifi', device['name']))


def choose(prompt, options, label, default=1):
    if not options:
        raise ValueError(f'No eligible choices for {prompt}')
    print(f'\n{prompt}')
    for index, option in enumerate(options, 1):
        print(f'  {index}. {label(option)}')
    while True:
        answer = input(f'Select [{default}]: ' if default is not None else 'Select a number: ').strip()
        if not answer and default is not None:
            answer = str(default)
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return options[int(answer) - 1]
        print('Enter a listed number.')


def confirm(prompt):
    return input(f'{prompt} [y/N]: ').strip().lower() in ('y', 'yes')


def ipv4_prompt(prompt, default, cidr=False, allow_empty=False):
    while True:
        value = input(f'{prompt}' + (f' [{default}]' if default else '') + ': ').strip() or default
        if allow_empty and (not value or value == '-'):
            return ''
        try:
            if cidr and '/' not in value:
                raise ValueError('An explicit prefix is required.')
            return str(ipaddress.IPv4Interface(value) if cidr else ipaddress.IPv4Address(value))
        except ValueError:
            print('Enter a valid IPv4 address' + (' with prefix, for example 192.168.0.13/24.' if cidr else '.'))


def parse_dns(text):
    return [str(ipaddress.IPv4Address(value))
            for value in re.split(r'[\s,|;]+', text.strip()) if value and value != '--']


def network_settings(device, internet):
    current = device['addresses']
    default = current[0] if current else ''
    if len(current) > 1:
        default = choose('Select the interface address to retain', current, str)
    address = ipv4_prompt(f"Static address/prefix for {device['name']}", default, cidr=True)
    gateway = run(['nmcli', '-g', 'IP4.GATEWAY', 'device', 'show', device['name']])
    if gateway == '--':
        gateway = ''
    gateway = ipv4_prompt('Gateway (enter - for none on an isolated member network)', gateway,
                          allow_empty=not internet)
    if gateway and ipaddress.IPv4Address(gateway) not in ipaddress.IPv4Interface(address).network:
        raise ValueError('The gateway must be on the selected interface subnet.')
    dns = parse_dns(run(['nmcli', '-g', 'IP4.DNS', 'device', 'show', device['name']]))
    default_dns = ','.join(dns)
    dns_text = input(f'DNS servers, comma-separated [{default_dns}]: ').strip() or default_dns
    dns = parse_dns(dns_text)
    if internet and not dns:
        raise ValueError('Configure DNS servers for the internet interface.')
    return {**device, 'address': address, 'gateway': gateway, 'dns': dns}


def profile_changes(settings):
    profile = settings['profile']
    current = {
        field: run(['nmcli', '-g', 'ipv4.' + field, 'connection', 'show', 'uuid', profile])
        for field in ('method', 'addresses', 'gateway', 'dns')
    }
    current['dns'] = ','.join(parse_dns(current['dns']))
    wanted = {'method': 'manual', 'addresses': settings['address'],
              'gateway': settings['gateway'], 'dns': ','.join(settings['dns'])}
    return {key: value for key, value in wanted.items() if current[key] != value}


def apply_network(settings, changes):
    if not changes:
        return
    # The role's existing configuration snapshots are separate from this wizard.
    # Preserve the previous IP fields so a failed in-place reapply can be reverted.
    previous = {field: run(['nmcli', '-g', 'ipv4.' + field, 'connection', 'show',
                            'uuid', settings['profile']]) for field in changes}
    def modify(values):
        args = ['nmcli', 'connection', 'modify', 'uuid', settings['profile']]
        for key, value in values.items():
            args.extend(['ipv4.' + key, value])
        privileged(args)
    try:
        modify(changes)
        privileged(['nmcli', 'device', 'reapply', settings['name']])
    except subprocess.SubprocessError:
        print(f"Restoring previous IPv4 settings for {settings['name']}.", file=sys.stderr)
        modify(previous)
        privileged(['nmcli', 'device', 'reapply', settings['name']])
        raise


def release_pair(os_release):
    if os_release.get('ID') != 'ubuntu':
        raise ValueError('This bootstrap supports Ubuntu hosts.')
    if os_release.get('VERSION_ID') in ('22.04', '24.04'):
        return '2/stable', '5.21/stable'
    if os_release.get('VERSION_ID') == '26.04':
        return '3/stable', '6/stable'
    raise ValueError('No reviewed MicroCloud release pair for this Ubuntu version.')


def render_vars(values):
    # JSON scalar syntax is valid YAML; avoids an extra YAML dependency in the wizard.
    return '---\n# Generated by configure-microcloud.py; contains no credentials.\n' + ''.join(
        f'{key}: {json.dumps(value)}\n' for key, value in values.items())


def write_vars(path, values):
    path = path.resolve()
    if path.exists():
        backup = path.with_name(path.name + f'.{time.time_ns()}.bak')
        shutil.copy2(path, backup)
        print(f'Previous vars backed up to {backup}')
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix='.microcloud-', delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(render_vars(values))
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    print(f'Saved {path}')


def next_step(path, node_role='platform'):
    action = choose('Next step', ['Finish (skip playbook)', 'Run read-only preflight', 'Preview bootstrap', 'Apply bootstrap'], str)
    if action == 'Finish (skip playbook)':
        return
    command = ['ansible-playbook', '-i', 'localhost,', str(HERE / 'microcloud.yml'),
               '--ask-become-pass', '-e', json.dumps({'microcloud_vars_file': str(path.resolve()),
                                                      'microcloud_node_role': node_role})]
    if action == 'Run read-only preflight':
        command += ['-e', 'microcloud_preflight_only=true']
    elif action == 'Preview bootstrap':
        command += ['--check']
    subprocess.run(command, check=True, cwd=HERE.parent)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--role', choices=['platform', 'join'], default='platform')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--list', action='store_true', help='List disks/interfaces without sudo, prompts or writes')
    args = parser.parse_args()
    if args.output is None:
        args.output = HERE / ('microcloud.join.vars.yml' if args.role == 'join' else 'microcloud.vars.yml')
    tools = ['lsblk', 'wipefs', 'udevadm', 'nmcli', 'ip', 'ansible-playbook']
    if args.role == 'platform':
        tools += ['virsh', 'qemu-system-x86_64']
    for tool in tools:
        if not shutil.which(tool):
            raise ValueError(f'Missing prerequisite: {tool}. Install host prerequisites first.')
    if args.list:
        vm_paths = libvirt_disk_paths()
        for device in disks():
            reason = disk_rejection(device, vm_paths)
            print(f"{device['name']}: {device.get('model')} {device.get('serial')} "
                  f"{device['size'] / 2**30:.1f} GiB; {reason or 'eligible'}")
        for device in interfaces():
            print(f"{device['name']}: {device['kind']}; {', '.join(device['addresses']) or 'no IPv4'}")
        return
    if not sys.stdin.isatty():
        raise ValueError('Run this wizard in a terminal, or use --list for a read-only inventory.')
    if not args.output.parent.is_dir():
        raise ValueError('The output directory must already exist.')
    if args.output.exists():
        action = choose('An existing vars file is available', ['Configure again', 'Reuse it'], str)
        if action == 'Reuse it':
            next_step(args.output, args.role)
            return
    print(f'MicroCloud setup mode: {args.role}. Select one local storage disk; MicroCloud creates ZFS later.')
    vm_paths = libvirt_disk_paths()
    available = disks()
    for device in available:
        if reason := disk_rejection(device, vm_paths):
            print(f"Unavailable: {device['name']} ({device.get('model')}): {reason}")
    selected = choose('Storage disk (all existing data will be lost if preparation is needed)',
                      [device for device in available if not disk_rejection(device, vm_paths)],
                      lambda d: f"{d['name']} | {d.get('model')} | {d['size'] / 2**30:.1f} GiB | serial {d.get('serial')}",
                      default=None)
    available_interfaces = interfaces()
    member = choose('Member/private communication interface', available_interfaces,
                    lambda d: f"{d['name']} ({d['kind']}) {', '.join(d['addresses'])}")
    egress = choose('Node internet interface' if args.role == 'join' else
                    'Management VM internet transport (Wi-Fi is supported through host NAT)',
                    [device for device in available_interfaces if device['name'] != member['name']],
                    lambda d: f"{d['name']} ({d['kind']}) {', '.join(d['addresses'])}")
    if args.role == 'platform':
        print('The management VM will use a separate private virtual bridge; these choices do not bridge Wi-Fi.')
    else:
        print('Joining-node setup does not create a management VM or new cluster networks.')
    member = network_settings(member, internet=False)
    egress = network_settings(egress, internet=True)
    if not confirm('Are both chosen addresses excluded/reserved for this host on their routers?'):
        raise ValueError('Arrange router exclusions before applying static addresses.')
    planned = []
    subnet_prompts = [] if args.role == 'join' else [
        ('Management VM subnet', '172.28.240.0/24'), ('Workload subnet', '172.28.241.0/24')]
    for label, default in subnet_prompts:
        cidr = input(f'{label} [{default}]: ').strip() or default
        network = ipaddress.IPv4Network(cidr, strict=True)
        if not network.is_private:
            raise ValueError('Use a private subnet for the new virtual networks.')
        planned.append(str(network))
    addresses = json.loads(run(['ip', '-j', '-4', 'address', 'show']))
    routes = json.loads(run(['ip', '-j', '-4', 'route', 'show', 'table', 'all']))
    # Expected new addresses may not be applied yet; verify subnet conflicts separately.
    expected = [{'ifname': d['name'], 'addr_info': [dict(family='inet',
                 local=str(ipaddress.IPv4Interface(d['address']).ip),
                 prefixlen=ipaddress.IPv4Interface(d['address']).network.prefixlen)]} for d in (member, egress)]
    errors = network_check.validate(member['name'], member['address'], egress['name'], egress['address'],
                                    planned, addresses + expected, routes)
    if errors:
        raise ValueError('\n'.join(errors))
    channel, lxd_channel = release_pair(platform.freedesktop_os_release())
    print(f'OS-compatible stable releases: MicroCloud {channel}, LXD {lxd_channel}.')
    if not confirm('Use this release pair (a newer global release may require an OS upgrade)?'):
        raise ValueError('Release choice cancelled before disk/network changes.')
    if args.role == 'join' and not confirm('Does this pair match the existing cluster? Verify exact snap versions before joining.'):
        raise ValueError('Match the existing cluster release pair before preparing the joining node.')
    values = {
        'microcloud_node_role': args.role,
        'microcloud_storage_device': selected['stable_id'],
        'microcloud_member_interface': member['name'], 'microcloud_member_address': member['address'],
        'microcloud_member_gateway': member['gateway'], 'microcloud_member_dns': member['dns'],
        'microcloud_egress_interface': egress['name'], 'microcloud_egress_address': egress['address'],
        'microcloud_egress_gateway': egress['gateway'], 'microcloud_egress_dns': egress['dns'],
        'microcloud_min_available_memory_mib': 8192,
        'microcloud_min_root_available_gib': 20 if args.role == 'join' else 40,
        'microcloud_channel': channel, 'microcloud_lxd_channel': lxd_channel,
        'microcloud_release_choice_confirmed': True,
        'microcloud_backup_root': '/var/backups/devsetups-microcloud',
    }
    if args.role == 'platform':
        values.update(microcloud_management_cidr=planned[0], microcloud_workload_cidr=planned[1])
    print('\nSelected host configuration:\n' + render_vars(values))
    changes = [(device, profile_changes(device)) for device in (member, egress)]
    for device, fields in changes:
        print(f"IPv4 profile changes on {device['name']}: {fields or 'none'}")
    if not confirm('Continue with this configuration and the listed static network changes?'):
        return
    prepare_storage(selected)
    for device, fields in changes:
        apply_network(device, fields)
    write_vars(args.output, values)
    next_step(args.output, args.role)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError, ET.ParseError, EOFError) as exc:
        print(f'Setup stopped: {exc}', file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print('\nSetup cancelled.', file=sys.stderr)
        sys.exit(130)
