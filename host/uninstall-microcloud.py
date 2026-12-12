#!/usr/bin/env python3
"""Uninstall a local Dev Setups MicroCloud deployment."""

import argparse
import ipaddress
import json
import os
from pathlib import Path
import pwd
import shlex
import shutil
import socket
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

import yaml


HERE = Path(__file__).resolve().parent
VM = 'microcloud-management'
VIRSH = ('virsh', '-c', 'qemu:///system')
VM_STORAGE = Path('/var/lib/libvirt/images') / VM
VM_FILES = ('root.qcow2', 'seed.iso', 'base.img', 'meta-data', 'network-config', 'network.xml', 'user-data')
LXD_SOCKET = Path('/var/snap/lxd/common/lxd/unix.socket')
MANAGEMENT_CIDR = '172.28.240.0/24'
MANAGEMENT_IP = '172.28.240.2'
NETWORK_UNIT = 'microcloud-management-network.service'
MEMORY_UNIT = 'microcloud-zfs-memory.service'
MANAGED_FILES = (
    '/etc/NetworkManager/dispatcher.d/90-microcloud-management',
    '/etc/systemd/system/snap.lxd.daemon.service.d/management-network.conf',
    f'/etc/systemd/system/{NETWORK_UNIT}',
    '/usr/local/sbin/microcloud-management-network',
    f'/etc/systemd/system/{MEMORY_UNIT}',
    '/etc/modprobe.d/devsetups-microcloud-zfs.conf',
    '/etc/modules-load.d/devsetups-microcloud-network.conf',
    '/etc/modules-load.d/devsetups-microcloud-kvm.conf',
)
UFW_TAGS = {'devsetups-microcloud-api', 'devsetups-workload-dns', 'devsetups-workload-dhcp',
            'devsetups-management-egress', 'devsetups-workload-egress'}
CREDENTIALS = ('lxd-admin.crt', 'lxd-admin.key', 'lxd-server.crt', 'lxd-session.key')
ZFS_PARTITIONS = {
    1: '6a898cc3-1dd2-11b2-99a6-080020736631',
    9: '6a945a3b-1dd2-11b2-99a6-080020736631',
}


def run(*args):
    return subprocess.check_output(args, text=True, env={**os.environ, 'LC_ALL': 'C'}).strip()


def execute(*args):
    print('+ ' + shlex.join(map(str, args)), flush=True)
    subprocess.run(args, check=True, env={**os.environ, 'LC_ALL': 'C'})


def lxd(path):
    return json.loads(run('curl', '-fsS', '--max-time', '10', '--unix-socket', LXD_SOCKET,
                          f'http://localhost/1.0{path}'))['metadata']


def inspect_storage_disk(disk):
    if not disk.startswith('/dev/disk/by-id/') or 'REPLACE' in disk:
        raise ValueError('Saved storage device must be a stable whole-disk path.')
    columns = 'NAME,TYPE,FSTYPE,LABEL,PARTN,PARTTYPE,PTTYPE,MOUNTPOINTS,RO,SERIAL'
    devices = json.loads(run('lsblk', '-Jp', '-o', columns, disk))['blockdevices']
    if len(devices) != 1 or devices[0]['type'] != 'disk':
        raise ValueError(f'{disk} is not a whole disk.')
    device = devices[0]
    partitions = device.get('children', [])
    for entry in [device, *partitions]:
        if entry['ro'] or any(entry.get('mountpoints') or []):
            raise ValueError(f'{entry["name"]} is mounted, used as swap or read-only.')
    if device.get('fstype') or device.get('pttype') not in (None, 'gpt'):
        raise ValueError(f'{disk} does not have the expected raw disk or ZFS GPT layout.')
    for partition in partitions:
        part_number = partition.get('partn')
        expected_type = ZFS_PARTITIONS.get(part_number)
        if (partition['type'] != 'part' or partition.get('children') or not expected_type or
                partition.get('parttype') != expected_type or partition.get('fstype') not in (None, 'zfs_member') or
                (partition.get('fstype') == 'zfs_member' and
                 (part_number != 1 or partition.get('label') != 'local'))):
            raise ValueError(f'{disk} contains an unexpected or active partition: {partition["name"]}.')
    if (device.get('pttype') == 'gpt' or partitions) and (
            device.get('pttype') != 'gpt' or {part['partn'] for part in partitions} != set(ZFS_PARTITIONS)):
        raise ValueError(f'{disk} does not have the expected ZFS data and reserved partitions.')
    paths = {Path(entry['name']).resolve() for entry in [device, *device.get('children', [])]}
    if shutil.which('virsh'):
        for domain in run(*VIRSH, 'list', '--all', '--name').splitlines():
            xml = ET.fromstring(run(*VIRSH, 'dumpxml', domain, '--inactive'))
            for source in xml.findall('./devices/disk/source'):
                path = source.get('dev') or source.get('file')
                if path and Path(path).resolve() in paths:
                    raise ValueError(f'{domain} uses the selected storage device {path}.')
    return device, paths


def storage_pool(disk):
    if not shutil.which('zpool'):
        raise ValueError('--destroy-storage requires the host zpool command (zfsutils-linux).')
    device, paths = inspect_storage_disk(disk)
    pools = {line.split('\t')[0] for line in run('zpool', 'list', '-H', '-o', 'name').splitlines()}
    if 'local' not in pools:
        for partition in device.get('children', []):
            if partition.get('fstype') == 'zfs_member':
                destroyed = run('zpool', 'import', '-D', '-d', partition['name'])
                if [line.strip() for line in destroyed.splitlines() if line.lstrip().startswith('pool:')] != ['pool: local']:
                    raise ValueError(f'{disk} has ZFS labels for a pool whose destruction could not be verified.')
        return device, None
    status = run('zpool', 'status', '-LP', 'local')
    vdevs = [Path(line.split()[0]).resolve() for line in status.splitlines() if line.lstrip().startswith('/dev/')]
    if len(vdevs) != 1 or vdevs[0] not in paths:
        raise ValueError(f'Pool local does not have exactly one device on {disk}.')
    guid = run('zpool', 'get', '-H', '-o', 'value', 'guid', 'local')
    return device, (str(vdevs[0]), guid)


def remove_storage(pool):
    device, guid = pool
    pools = run('zpool', 'list', '-H', '-o', 'name').splitlines()
    if 'local' not in pools:
        execute('zpool', 'import', '-N', '-d', device, guid)
    if run('zpool', 'get', '-H', '-o', 'value', 'guid', 'local') != guid:
        raise ValueError('The GUID of pool local changed during uninstall.')
    execute('zpool', 'destroy', 'local')


def reset_storage_disk(disk, planned_device):
    device, pool = storage_pool(disk)
    if pool:
        raise ValueError('The local ZFS pool is still imported. Refusing to reset the disk.')
    if device != planned_device:
        # ZFS destruction may change the signature reported on the data partition.
        def identity(item):
            return (item['name'], item['serial'], item['pttype'],
                    [(part['name'], part['partn'], part['parttype']) for part in item.get('children', [])])

        if identity(device) != identity(planned_device):
            raise ValueError('The selected disk or its partition layout changed during uninstall.')
    for partition in device.get('children', []):
        execute('wipefs', '--all', '--lock=yes', '--', partition['name'])
    execute('wipefs', '--all', '--lock=yes', '--', disk)
    execute('udevadm', 'settle', '--timeout=10')
    clean, _ = inspect_storage_disk(disk)
    if (clean.get('children') or clean.get('pttype') or
            run('wipefs', '--no-act', '--noheadings', '--output', 'TYPE', '--', disk)):
        raise ValueError(f'{disk} still has partitions or disk signatures after reset.')


def inspect_vm():
    if not shutil.which('virsh'):
        if VM_STORAGE.exists():
            raise ValueError('Install virsh to verify ownership of the management VM storage.')
        return set(), set(), set()
    domains = set(run(*VIRSH, 'list', '--all', '--name').splitlines())
    networks = set(run(*VIRSH, 'net-list', '--all', '--name').splitlines())
    pools = set(run(*VIRSH, 'pool-list', '--all', '--name').splitlines())
    if VM in networks:
        network = ET.fromstring(run(*VIRSH, 'net-dumpxml', VM))
        if network.find("./bridge[@name='mc-mgmt']") is None:
            raise ValueError(f'The existing {VM} network does not own mc-mgmt.')
    if VM in pools:
        pool = ET.fromstring(run(*VIRSH, 'pool-dumpxml', VM))
        if pool.findtext('./target/path') != str(VM_STORAGE):
            raise ValueError(f'The {VM} libvirt pool points outside its dedicated directory.')
    for domain in domains:
        xml = ET.fromstring(run(*VIRSH, 'dumpxml', domain, '--inactive'))
        sources = [source.get('file') for source in xml.findall('./devices/disk/source')]
        if domain == VM and str(VM_STORAGE / 'root.qcow2') not in sources:
            raise ValueError(f'The {VM} domain does not use its expected disk.')
        if domain != VM:
            if any(source and Path(source).resolve().is_relative_to(VM_STORAGE) for source in sources):
                raise ValueError(f'{domain} uses the management VM storage.')
            if xml.find(f"./devices/interface/source[@network='{VM}']") is not None:
                raise ValueError(f'{domain} uses the management VM network.')
    if VM_STORAGE.is_symlink():
        raise ValueError(f'{VM_STORAGE} is a symlink.')
    if VM_STORAGE.exists():
        try:
            unexpected = {path.name for path in VM_STORAGE.iterdir()} - set(VM_FILES)
        except PermissionError:
            if os.geteuid() == 0:
                raise
            print('  Management VM storage contents will be checked when run with sudo.')
        else:
            if unexpected:
                raise ValueError(f'{VM_STORAGE} contains unexpected files. Review it before uninstalling.')
    return domains, networks, pools


def remove_vm(inventory):
    domains, networks, pools = inventory
    if VM in domains:
        if run(*VIRSH, 'domstate', VM) == 'running':
            execute(*VIRSH, 'shutdown', VM)
            for _ in range(15):
                if run(*VIRSH, 'domstate', VM) == 'shut off':
                    break
                time.sleep(1)
        if run(*VIRSH, 'domstate', VM) != 'shut off':
            execute(*VIRSH, 'destroy', VM)
        execute(*VIRSH, 'undefine', VM)
    if VM in networks:
        if VM in run(*VIRSH, 'net-list', '--name').splitlines():
            execute(*VIRSH, 'net-destroy', VM)
        execute(*VIRSH, 'net-undefine', VM)
    if VM in pools:
        if VM in run(*VIRSH, 'pool-list', '--name').splitlines():
            execute(*VIRSH, 'pool-destroy', VM)
        execute(*VIRSH, 'pool-undefine', VM)
    if VM_STORAGE.is_dir():
        for name in VM_FILES:
            (VM_STORAGE / name).unlink(missing_ok=True)
        VM_STORAGE.rmdir()


def remove_management_host_key(user, home):
    known_hosts = home / '.ssh' / 'known_hosts'
    if not known_hosts.is_file():
        return
    command = ('runuser', '-u', user, '--', 'ssh-keygen', '-f', known_hosts)
    lookup = subprocess.run([*command, '-F', MANAGEMENT_IP], capture_output=True, text=True)
    if lookup.returncode == 0:
        execute(*command, '-R', MANAGEMENT_IP)
    elif lookup.returncode != 1 or lookup.stderr.strip():
        raise ValueError(f'Could not inspect the management VM SSH entry in {known_hosts}.')


def remove_management_login_keys(user, home):
    for name in ('microcloud-management', 'microcloud-management.pub'):
        key = home / '.ssh' / name
        if os.path.lexists(key):
            execute('runuser', '-u', user, '--', 'unlink', key)


def remove_firewall(settings):
    if shutil.which('ufw'):
        for line in run('ufw', 'show', 'added').splitlines():
            if not line.startswith('ufw '):
                continue
            rule = shlex.split(line)[1:]
            if len(rule) >= 2 and rule[-2] == 'comment' and rule[-1] in UFW_TAGS:
                execute('ufw', '--force', 'delete', *rule[:-2])
    if shutil.which('iptables') and settings:
        bridge = settings['management_workload_bridge']
        uplink = settings['management_workload_egress_interface']
        established = ('-m', 'conntrack', '--ctstate', 'ESTABLISHED,RELATED', '-j', 'ACCEPT')
        for rule in (('-d', '172.28.240.2/32', *established),
                     ('-i', bridge, '-o', uplink, '-j', 'ACCEPT'),
                     ('-o', bridge, *established)):
            probe = subprocess.run(['iptables', '-C', 'FORWARD', *rule], capture_output=True)
            if probe.returncode == 0:
                execute('iptables', '-D', 'FORWARD', *rule)
            elif probe.returncode != 1:
                raise ValueError('Unable to inspect legacy management iptables rules.')
    if shutil.which('nft') and ('inet', 'microcloud_management') in {
            (entry['table']['family'], entry['table']['name'])
            for entry in json.loads(run('nft', '-j', 'list', 'tables'))['nftables'] if 'table' in entry}:
        execute('nft', 'delete', 'table', 'inet', 'microcloud_management')


def remove_routes(settings):
    if not settings:
        return
    workload = str(ipaddress.IPv4Network(settings['management_workload_cidr']))
    workload_bridge = settings['management_workload_bridge']
    rules = json.loads(run('ip', '-j', '-4', 'rule', 'show'))
    routes = json.loads(run('ip', '-j', '-4', 'route', 'show', 'table', 'all'))
    for priority, source, table, uplink in (
        (10240, MANAGEMENT_CIDR, '240', settings['management_egress_interface']),
        (10241, workload, '241', settings['management_workload_egress_interface']),
    ):
        for rule in rules:
            address = rule.get('src')
            if not address:
                continue
            if '/' not in address and 'srclen' in rule:
                address = f"{address}/{rule['srclen']}"
            if (rule.get('priority'), address, str(rule.get('table'))) == (priority, source, table):
                execute('ip', '-4', 'rule', 'del', 'priority', str(priority), 'from', source, 'lookup', table)
        for route in routes:
            if str(route.get('table')) != table:
                continue
            dst = route.get('dst', 'default')
            device = route.get('dev')
            kind = route.get('type')
            metric = route.get('metric')
            if kind == 'unreachable':
                if (dst == 'default' and metric == 32767) or (table == '240' and dst == workload):
                    args = ['unreachable', dst]
                else:
                    continue
            elif (dst, device) in ((MANAGEMENT_CIDR, 'mc-mgmt'), (workload, workload_bridge)):
                args = [dst, 'dev', device]
            elif dst == 'default' and device == uplink and metric == 100 and route.get('gateway'):
                args = [dst, 'via', route['gateway'], 'dev', device]
            else:
                continue
            if metric is not None:
                args += ['metric', str(metric)]
            execute('ip', '-4', 'route', 'del', *args, 'table', table)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='Prompt and remove the local deployment')
    parser.add_argument('--destroy-storage', action='store_true', help='Destroy the local ZFS pool and reset its dedicated disk')
    parser.add_argument('--host-vars', type=Path, default=HERE / 'microcloud.vars.yml')
    parser.add_argument('--management-vars', type=Path, default=HERE / 'microcloud-management/management.vars.yml')
    parser.add_argument('--broker-config', type=Path, help='Reviewed broker config path for the local user')
    args = parser.parse_args()
    if args.apply and os.geteuid() != 0:
        parser.error('Run --apply with sudo from the account that ran bootstrap.')
    if args.destroy_storage and os.geteuid() != 0:
        parser.error('Run --destroy-storage with sudo to inspect the ZFS pool, even for a preview.')
    user = os.environ.get('SUDO_USER') or pwd.getpwuid(os.getuid()).pw_name
    home = Path(pwd.getpwnam(user).pw_dir)
    broker = args.broker_config or home / '.config/microcloud-bootstrap/config.json'
    credentials = broker.parent / 'lxd'
    if credentials.is_symlink() or not credentials.resolve().is_relative_to(home.resolve()):
        raise ValueError('The broker credential directory must be inside the setup user’s home and must not be a symlink.')
    snaps = {line.split()[0] for line in run('snap', 'list').splitlines()[1:] if line.split()}
    components = snaps & {'microcloud', 'lxd'}
    if 'lxd' in components:
        if not LXD_SOCKET.exists():
            raise ValueError('Local LXD socket is unavailable. Review the LXD installation before uninstalling.')
        if lxd('/cluster')['enabled'] and len(lxd('/cluster/members')) != 1:
            raise ValueError('This deployment has more than one cluster member. Decommission it at the cluster level.')
        workloads = lxd('/instances?all-projects=true')
    else:
        workloads = []
    inventory = inspect_vm()
    settings = yaml.safe_load(args.management_vars.read_text()) if args.management_vars.is_file() else {}
    if not settings and Path(f'/etc/systemd/system/{NETWORK_UNIT}').exists():
        raise ValueError('Provide the settings used to provision the management network with --management-vars.')
    pool = None
    disk = None
    if args.destroy_storage:
        host_settings = yaml.safe_load(args.host_vars.read_text())
        disk = host_settings['microcloud_storage_device']
        disk_device, pool = storage_pool(disk)
    print(f'Local uninstall plan for {socket.gethostname()}')
    print(f'  Purge snaps and their local state: {", ".join(sorted(components)) or "already absent"}')
    for workload in workloads:
        print(f'  Remove workload with LXD: {workload}')
    print('  Remove management VM, dedicated libvirt network/storage, routing hooks and firewall rules')
    print(f'  Remove the SSH host key entry for {MANAGEMENT_IP} from {home / ".ssh" / "known_hosts"}')
    print(f'  Remove the management SSH login key pair at {home / ".ssh" / VM} and its .pub file')
    print(f'  Remove generated broker credential files from {credentials}')
    print(f'  Destroy verified local ZFS pool: {pool[0] if pool else "no"}')
    if disk:
        print(f'  Clear GPT and partition signatures on {disk}')
    print('  Keep host NIC settings, shared packages, setup vars, backups,')
    print('  reviewed broker policy and Cloudflare resources.')
    if not args.apply:
        return
    token = f'UNINSTALL {socket.gethostname()}'
    if input(f'Type {token} to proceed: ').strip() != token:
        raise ValueError('Uninstall cancelled.')
    if disk and storage_pool(disk) != (disk_device, pool):
        raise ValueError('The storage layout changed after the uninstall plan was displayed.')
    for unit in (NETWORK_UNIT, MEMORY_UNIT):
        if Path('/etc/systemd/system', unit).exists():
            execute('systemctl', 'disable', '--now', unit)
    for name in MANAGED_FILES:
        Path(name).unlink(missing_ok=True)
    execute('systemctl', 'daemon-reload')
    remove_vm(inventory)
    remove_management_host_key(user, home)
    remove_management_login_keys(user, home)
    remove_routes(settings)
    if pool:
        for name in ('microcloud', 'lxd'):
            if name in components:
                execute('snap', 'stop', name)
        remove_storage(pool)
    for name in ('microcloud', 'lxd'):
        if name in components:
            execute('snap', 'remove', '--purge', name)
    if disk:
        reset_storage_disk(disk, disk_device)
    remove_firewall(settings)
    for name in CREDENTIALS:
        (credentials / name).unlink(missing_ok=True)
    if credentials.is_dir() and not any(credentials.iterdir()):
        credentials.rmdir()
    print('Local MicroCloud uninstall finished.')


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.SubprocessError, ET.ParseError, yaml.YAMLError) as exc:
        sys.exit(f'Uninstall stopped: {exc}')
