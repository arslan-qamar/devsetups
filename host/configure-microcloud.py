#!/usr/bin/env python3
"""Plan or continue MicroCloud setup on this host."""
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


def prepare_storage(selected, ask=input, execute=privileged, *, erase_existing_storage=False):
    """Wipe only an eligible, revalidated disk after a serial-specific confirmation."""
    current = recheck_disk(selected)
    signatures = storage_signatures(current)
    protected = {'zfs_member', 'ceph_bluestore'}
    if protected.intersection(map(str.strip, signatures)):
        if not erase_existing_storage:
            raise ValueError('Existing ZFS/Ceph storage requires recovery/adoption. '
                             'For intentional erasure, rerun with --erase-existing-storage.')
        print('Existing ZFS/Ceph signatures detected. Continue only if this disk is no longer in use.')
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
    if not erase_existing_storage and protected.intersection(map(str.strip, storage_signatures(current))):
        raise ValueError('ZFS/Ceph signatures appeared after confirmation. Restart disk selection.')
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


def manual_profile_active(settings):
    active = run(['nmcli', '-g', 'GENERAL.CON-UUID', 'device', 'show', settings['name']])
    return active == settings['profile'] and run(
        ['nmcli', '-g', 'ipv4.method', 'connection', 'show', 'uuid', active]) == 'manual'


def repair_netplan_dhcp(settings):
    name = settings['name']
    if not re.fullmatch(r'[a-zA-Z0-9_-]+', name) or not shutil.which('netplan'):
        return False
    filename = f'/run/NetworkManager/system-connections/netplan-{name}.nmconnection'
    profiles = run(['nmcli', '-t', '-f', 'UUID,FILENAME', 'connection', 'show']).splitlines()
    if f"{settings['profile']}:{filename}" not in profiles:
        return False
    key = f'ethernets.{name}.dhcp4'
    if privileged(['netplan', 'get', key], capture=True) != 'true':
        return False

    def set_dhcp(value):
        privileged(['netplan', 'set', '--origin-hint', f'99-devsetups-microcloud-{name}', f'{key}={value}'])
        privileged(['netplan', 'generate'])
        privileged(['nmcli', 'connection', 'load', filename])
        privileged(['nmcli', 'device', 'reapply', name])

    print(f'Disabling IPv4 DHCP in Netplan for {name}.')
    try:
        set_dhcp('false')
        if manual_profile_active(settings):
            return True
    except (OSError, subprocess.SubprocessError, KeyboardInterrupt):
        set_dhcp('null')
        raise
    set_dhcp('null')
    return False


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
        if not manual_profile_active(settings):
            # Only change the Netplan DHCP flag when the static fields already match.
            if changes == {'method': 'manual'} and repair_netplan_dhcp(settings):
                return
            raise ValueError(f"{settings['name']} did not retain a manual IPv4 profile. "
                             'Check the persistent NetworkManager or Netplan configuration.')
    except (ValueError, subprocess.SubprocessError):
        print(f"Restoring previous IPv4 settings for {settings['name']}.", file=sys.stderr)
        modify(previous)
        privileged(['nmcli', 'device', 'reapply', settings['name']])
        raise


def repair_saved_network(path):
    import yaml

    try:
        values = yaml.safe_load(path.read_text())
        settings = []
        for role in ('member', 'egress'):
            prefix = f'microcloud_{role}_'
            name = values[prefix + 'interface']
            profile = run(['nmcli', '-g', 'GENERAL.CON-UUID', 'device', 'show', name])
            if not profile or profile == '--':
                raise ValueError(f'{name} has no active NetworkManager profile.')
            settings.append(dict(name=name, profile=profile,
                                 address=str(ipaddress.IPv4Interface(values[prefix + 'address'])),
                                 gateway=values[prefix + 'gateway'],
                                 dns=values[prefix + 'dns']))
    except (KeyError, TypeError, yaml.YAMLError) as exc:
        raise ValueError(f'Invalid saved network settings in {path}.') from exc

    changes = [(device, profile_changes(device)) for device in settings]
    for device, fields in changes:
        print(f"IPv4 profile changes on {device['name']}: {fields or 'none'}")
    if any(fields for _, fields in changes) and confirm(
            'Apply these saved static IPv4 settings to the active profiles?'):
        for device, fields in changes:
            apply_network(device, fields)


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


def management_public_key(key_path):
    if not os.path.lexists(key_path):
        if key_path.suffix != '.pub':
            raise ValueError('Use a .pub filename for the new SSH public key.')
        private_key = key_path.with_suffix('')
        if os.path.lexists(private_key):
            if not confirm(f'Recover the public key from {private_key}?'):
                return None
            public_key = run(['ssh-keygen', '-y', '-f', str(private_key)])
            if not public_key.startswith('ssh-ed25519 '):
                raise ValueError('The existing private key is not Ed25519.')
            with key_path.open('x') as stream:
                stream.write(public_key + '\n')
        else:
            if not confirm(f'Generate a dedicated Ed25519 SSH key pair at {private_key}?'):
                return None
            key_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            subprocess.run(['ssh-keygen', '-t', 'ed25519', '-f', str(private_key)], check=True)
    key = key_path.read_text().strip().split()
    if len(key) < 2 or key[0] != 'ssh-ed25519':
        raise ValueError('Select an Ed25519 SSH public key file.')
    run(['ssh-keygen', '-l', '-f', str(key_path)])
    return ' '.join(key[:2])


def generate_management_vars(host_vars, output):
    import yaml

    try:
        saved = yaml.safe_load(host_vars.read_text())
    except yaml.YAMLError as exc:
        raise ValueError(f'Invalid MicroCloud settings in {host_vars}.') from exc
    if not isinstance(saved, dict):
        raise ValueError(f'Expected MicroCloud settings in {host_vars}.')
    key_path = Path(input('Dedicated SSH public key file [~/.ssh/microcloud-management.pub]: ').strip()
                    or '~/.ssh/microcloud-management.pub').expanduser()
    public_key = management_public_key(key_path)
    if public_key is None:
        return False

    links = {link['ifname'] for link in json.loads(run(['ip', '-j', 'link', 'show']))}

    def interface(label, default):
        name = input(f'{label} [{default}]: ').strip() or default
        if name not in links or not re.fullmatch(r'[a-zA-Z0-9_.-]+', name):
            raise ValueError(f'Unknown or unsupported host interface: {name}')
        return name

    egress = interface('Management VM internet interface', saved.get('microcloud_egress_interface', ''))
    gateway = run(['nmcli', '-g', 'IP4.GATEWAY', 'device', 'show', egress])
    if gateway in ('', '--') and egress == saved.get('microcloud_egress_interface'):
        gateway = saved.get('microcloud_egress_gateway', '')
    member = saved.get('microcloud_member_address', '')
    lxd_address = str(ipaddress.IPv4Interface(member).ip) if member else ''
    default_cidr = saved.get('microcloud_workload_cidr', '172.28.241.0/24')
    cidr = ipaddress.IPv4Network(input(f'Workload subnet [{default_cidr}]: ').strip() or default_cidr)
    bridge = input('LXD workload bridge [mc-workloads]: ').strip() or 'mc-workloads'
    if not re.fullmatch(r'[a-zA-Z0-9_.-]+', bridge):
        raise ValueError(f'Invalid workload bridge name: {bridge}')
    values = {
        'management_ssh_public_key': public_key,
        'management_egress_interface': egress,
        'management_egress_gateway': ipv4_prompt('Management VM internet gateway', gateway if gateway != '--' else ''),
        'management_lxd_address': ipv4_prompt('Host LXD API IPv4 address', lxd_address),
        'management_workload_cidr': str(cidr),
        'management_workload_bridge': bridge,
        'management_workload_gateway': ipv4_prompt('Workload bridge gateway', str(next(cidr.hosts()))),
        'management_workload_egress_interface': interface(
            'Workload internet interface', saved.get('microcloud_member_interface', '')),
        'management_cluster_peer_addresses': parse_dns(input('Other cluster peer IPv4 addresses (optional): ')),
    }
    if ipaddress.IPv4Address(values['management_workload_gateway']) not in cidr:
        raise ValueError('The workload bridge gateway must be in the workload subnet.')
    print('\nManagement VM settings:\n' + render_vars(values))
    if not confirm(f'Save these settings to {output}?'):
        return False
    write_vars(output, values)
    return True


def local_lxd_clustered():
    response = run(['curl', '--fail', '--silent', '--show-error', '--max-time', '10',
                    '--unix-socket', '/var/snap/lxd/common/lxd/unix.socket',
                    'http://localhost/1.0/cluster'])
    return json.loads(response)['metadata']['enabled']


def offer_cluster_initialization(host_vars):
    import yaml

    if local_lxd_clustered():
        print('Local LXD is already clustered. Skipping MicroCloud initialization.')
        return True

    saved = yaml.safe_load(host_vars.read_text())
    disk = saved['microcloud_storage_device']
    address = ipaddress.IPv4Interface(saved['microcloud_member_address']).ip
    print(f'Initialize one member at {address} with local storage on {disk}.')
    print('In the MicroCloud prompts, select only this member and disk, and skip Ceph and OVN.')
    if not confirm('Have you reviewed the host firewall and network topology, and want to initialize now?'):
        return False
    privileged(['bash', str(HERE / 'microcloud-preflight.sh'), '--storage-device', disk,
                '--member-interface', saved['microcloud_member_interface'],
                '--egress-interface', saved['microcloud_egress_interface']])
    privileged(['/snap/bin/microcloud', 'init'])
    if not local_lxd_clustered():
        raise ValueError('MicroCloud initialization did not leave local LXD clustered.')
    return True


def offer_management_vm(host_vars, *, ready=False):
    playbook = HERE / 'microcloud-management' / 'provision.yml'
    default_vars = playbook.with_name('management.vars.yml')
    if ready:
        if offer_cluster_initialization(host_vars):
            offer_broker_setup(playbook, default_vars, host_vars)
        return
    if not confirm('Provision the management VM and apply its host routing and firewall rules?'):
        offer_cluster_initialization(host_vars)
        return
    if choose('Management VM settings', ['Generate settings', 'Use an existing vars file'], str,
              default=2 if default_vars.is_file() else 1) == 'Generate settings':
        if not generate_management_vars(host_vars, default_vars):
            return
        answer = ''
    else:
        answer = input(f'Reviewed management VM vars file [{default_vars}]: ').strip()
    variables = Path(answer).expanduser().resolve() if answer else default_vars
    if not variables.is_file():
        raise ValueError(f'Management VM vars file missing: {variables}. '
                         f'Prepare host-specific inputs using {playbook.with_name("management.vars.example.yml")}.')
    if variables == default_vars:
        import yaml

        key_path = Path.home() / '.ssh/microcloud-management.pub'
        settings = yaml.safe_load(variables.read_text())
        if not os.path.lexists(key_path.with_suffix('')):
            if os.path.lexists(key_path):
                raise ValueError(f'The private key for {key_path} is missing. Review the existing public key.')
            public_key = management_public_key(key_path)
            if public_key is None:
                return
            settings['management_ssh_public_key'] = public_key
            write_vars(variables, settings)
        elif key_path.is_file():
            public_key = ' '.join(key_path.read_text().split()[:2])
            if public_key != settings.get('management_ssh_public_key') and confirm(
                    f'Update the saved management VM settings to use {key_path}?'):
                settings['management_ssh_public_key'] = management_public_key(key_path)
                write_vars(variables, settings)
    subprocess.run(['ansible-playbook', '-i', 'localhost,', str(playbook), '--ask-become-pass',
                    '-e', json.dumps({'management_vars_file': str(variables)})],
                   check=True, cwd=HERE.parent)
    if offer_cluster_initialization(host_vars):
        offer_broker_setup(playbook, variables, host_vars)


def offer_broker_setup(playbook, management_vars, host_vars):
    if confirm('Set up the MicroCloud LXD broker and Cloudflare tunnels?'):
        import yaml

        if management_vars.is_file():
            lxd_address = str(ipaddress.IPv4Address(yaml.safe_load(management_vars.read_text())['management_lxd_address']))
        else:
            lxd_address = str(ipaddress.IPv4Interface(
                yaml.safe_load(host_vars.read_text())['microcloud_member_address']).ip)
        default_key = Path('~/.ssh/microcloud-management').expanduser()
        answer = input(f'Management VM SSH private key [{default_key}]: ').strip()
        key = Path(answer).expanduser().resolve() if answer else default_key
        if not key.is_file():
            raise ValueError(f'Management VM SSH private key missing: {key}')
        helper = [sys.executable, str(playbook.with_name('configure-broker-tunnel.py'))]
        subprocess.run([*helper, '--setup-broker', '--private-key', str(key), '--lxd-address', lxd_address],
                       check=True, cwd=HERE.parent)


def platform_stages():
    snap_names = {line.split()[0] for line in run(['snap', 'list']).splitlines() if line.split()}
    components = {'lxd', 'microcloud'} <= snap_names
    clustered = 'lxd' in snap_names and local_lxd_clustered()

    virsh = ['virsh', '-c', 'qemu:///system']
    name = 'microcloud-management'
    networks = run([*virsh, 'net-list', '--name']).splitlines()
    domains = run([*virsh, 'list', '--state-running', '--name']).splitlines()
    owned = {}
    if name in networks:
        network = ET.fromstring(run([*virsh, 'net-dumpxml', name]))
        if (network.find("./bridge[@name='mc-mgmt']") is None or
                network.find("./ip[@address='172.28.240.1'][@netmask='255.255.255.0']") is None):
            raise ValueError('The existing management network has unexpected settings. Review its libvirt definition.')
        owned['mc-mgmt'] = '172.28.240.0/24'
    management = (bool(owned) and name in domains and
                  subprocess.run(['systemctl', 'is-active', '--quiet', 'microcloud-management-network.service'],
                                 check=False).returncode == 0)
    if management:
        domain = ET.fromstring(run([*virsh, 'dumpxml', name]))
        management = domain.find(f"./devices/interface/source[@network='{name}']") is not None
    return components, management, clustered, owned


def show_platform_plan(path, stages):
    components, management, clustered, _ = stages
    print(f'\nSaved host settings: {path}')
    print(f'  MicroCloud and LXD snaps: {"installed" if components else "installation pending"}')
    print(f'  Management VM and network: {"running" if management else "provisioning pending"}')
    print(f'  Local cluster: {"initialized" if clustered else "initialization pending"}')
    print('  Broker and tunnels: optional setup or repair')


def continue_platform(path, stages):
    import yaml

    components, management, clustered, owned = stages
    if not clustered:
        settings = yaml.safe_load(path.read_text())
        errors = network_check.validate(
            settings['microcloud_member_interface'], settings['microcloud_member_address'],
            settings['microcloud_egress_interface'], settings['microcloud_egress_address'],
            [settings['microcloud_management_cidr'], settings['microcloud_workload_cidr']],
            json.loads(run(['ip', '-j', '-4', 'address', 'show'])),
            json.loads(run(['ip', '-j', '-4', 'route', 'show', 'table', 'all'])),
            owned=owned)
        if errors:
            raise ValueError('\n'.join(errors))
    if not components:
        if clustered:
            raise ValueError('Local LXD is already clustered and a required snap is missing. Review the existing cluster.')
        bootstrap_playbook(path, 'platform', owned=owned)
    offer_management_vm(path, ready=management)


def bootstrap_playbook(path, node_role, *, action='Apply bootstrap', owned=None):
    variables = {'microcloud_vars_file': str(path.resolve()), 'microcloud_node_role': node_role}
    if owned:
        variables['microcloud_owned_networks'] = owned
    command = ['ansible-playbook', '-i', 'localhost,', str(HERE / 'microcloud.yml'),
               '--ask-become-pass', '-e', json.dumps(variables)]
    if action == 'Run read-only preflight':
        command += ['-e', 'microcloud_preflight_only=true']
    elif action == 'Preview bootstrap':
        command += ['--check']
    subprocess.run(command, check=True, cwd=HERE.parent)


def next_step(path, node_role='platform'):
    if node_role == 'platform':
        stages = platform_stages()
        show_platform_plan(path, stages)
        if confirm('Continue setup from the current stage?'):
            continue_platform(path, stages)
        return

    actions = ['Finish (skip playbook)', 'Run read-only preflight', 'Preview bootstrap', 'Apply bootstrap']
    action = choose('Next step', actions, str)
    if action != 'Finish (skip playbook)':
        bootstrap_playbook(path, node_role, action=action)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--role', choices=['platform', 'join'], default='platform')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--list', action='store_true', help='List disks/interfaces without sudo, prompts or writes')
    parser.add_argument('--plan', action='store_true', help='Show platform setup progress without applying changes')
    parser.add_argument('--erase-existing-storage', action='store_true',
                        help='Allow erasing existing ZFS/Ceph signatures after disk-specific confirmation')
    args = parser.parse_args()
    if args.output is None:
        args.output = HERE / ('microcloud.join.vars.yml' if args.role == 'join' else 'microcloud.vars.yml')
    if args.plan:
        if args.role != 'platform':
            parser.error('--plan is available for platform setup')
        if args.output.is_file():
            show_platform_plan(args.output, platform_stages())
        else:
            print(f'No saved settings at {args.output}.')
            print('Planned stages: host prerequisites, disk and network settings, component snaps, '
                  'optional management VM, cluster initialization, optional broker and tunnels.')
        return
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
        actions = ['Continue setup', 'Preview setup', 'Configure again', 'Repair saved NIC settings',
                   'Generate management VM settings', 'Exit'] if args.role == 'platform' else [
                       'Configure again', 'Reuse it', 'Repair saved NIC settings']
        action = choose('An existing vars file is available', actions, str)
        if action == 'Exit':
            return
        if action == 'Preview setup':
            show_platform_plan(args.output, platform_stages())
            return
        if action == 'Generate management VM settings':
            generate_management_vars(args.output, HERE / 'microcloud-management' / 'management.vars.yml')
            return
        if action == 'Repair saved NIC settings':
            repair_saved_network(args.output)
            return
        if action in ('Reuse it', 'Continue setup'):
            next_step(args.output, args.role)
            return
    if args.role == 'platform':
        stages = platform_stages()
        if stages[2]:
            raise ValueError('Local LXD is already clustered. Use Continue setup or Repair saved NIC settings.')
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
    if args.role == 'platform':
        show_platform_plan(args.output, stages)
    if not confirm('Apply the reviewed disk and network settings and continue setup?'):
        return
    prepare_storage(selected, erase_existing_storage=args.erase_existing_storage)
    for device, fields in changes:
        apply_network(device, fields)
    write_vars(args.output, values)
    if args.role == 'platform':
        continue_platform(args.output, stages)
    else:
        next_step(args.output, args.role)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.SubprocessError, ET.ParseError, EOFError) as exc:
        print(f'Setup stopped: {exc}', file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print('\nSetup cancelled.', file=sys.stderr)
        sys.exit(130)
