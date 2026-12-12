# MicroCloud host bootstrap

This is the explicit physical-host path. It is separate from workstation roles
and project development VMs. The [playbook](microcloud.yml) always runs read-only
preflight before any bootstrap changes, including in Ansible check mode.

## Configure this host

Choose the setup mode from the repository root as your normal user.

For a **joining compute node**, such as `testbase_vm`:

```shell
bash host/bootstrap-microcloud-join.sh
```

For the **platform host** that also runs the independent libvirt management VM:

```shell
bash host/bootstrap-microcloud.sh
```

Both entrypoints reuse the wizard, disk preparation, static network setup,
preflight, configuration backups and component snap installation. The mode
reflects what tooling the machine needs, not an elected cluster leader role.

Joining mode installs only the shared host tools and loads/persists the KVM
kernel module. LXD supplies its VM runtime. It does not install system QEMU,
libvirt, Vagrant, their plugins or a management VM, and does not require the
login user to belong to `kvm`/`libvirt`. It writes `microcloud.join.vars.yml`,
separate from the platform inputs. It does not allocate new management/workload
subnets: the existing cluster supplies platform network configuration.

The **platform** wrapper first checks for QEMU/KVM, libvirt (`virsh`), Vagrant and its libvirt
plugin, Ansible/Python and the host inspection/network tools. If prerequisites
are missing, it offers to install them using the shared
`bootstrap_host_dependencies` helper also used by the Ubuntu image builder.
The MicroCloud profile reuses the `deps,kvm,libvirt,qemu,vagrant` roles and adds
[support tools](microcloud-dependencies.yml). It does not install Packer,
virt-manager or shared-folder services, and does not apply the host bridge role.
Ansible itself is bootstrapped through apt if absent. Sudo authentication is
requested in the terminal. On a fresh server, NetworkManager must manage the
selected interfaces; the installer does not automatically switch a networkd
configuration to NetworkManager.

After new `kvm`/`libvirt` group membership, the wrapper restarts itself once as
the same non-root user through sudo to refresh its groups; a desktop logout is
not normally needed. Your existing desktop/terminal session stays unchanged.
It then checks real KVM/libvirt access; firmware/service issues still stop setup.
To install/check
only prerequisites without opening the wizard:

```shell
bash host/bootstrap-microcloud.sh --dependencies-only
```

Use the same `--dependencies-only` or read-only `--list` options on the joining
entrypoint. The common wrapper also accepts `--role platform|join` explicitly.

The wizard lists available whole disks by model, size and serial, then prompts
for the member/private communication interface and the management VM's internet
transport. On this host, choose the **980 PRO**, **br0** for member/private
communication, and **wlo1** for the management VM's internet transport. The
physical member interface is separate from the VM's private virtual bridge.
Bridge ports and existing libvirt/container interfaces are excluded from the
network menu; select their parent host bridge instead.

It captures static addresses, gateways and DNS, suggests nonoverlapping private
subnets, and asks you to accept the OS-compatible stable release pair. For this
Ubuntu 24.04 host that is MicroCloud `2/stable` with LXD `5.21/stable`; Ubuntu
26.04 uses `3/stable` with `6/stable`. The wizard does not upgrade Ubuntu. Check
[Canonical's matrix](https://canonical.com/microcloud/docs/default/reference/releases-snaps/)
before updating the encoded mapping.

Before any disk/network changes, it displays the full selection. Disk selection
has no default: enter an explicit number. Mounted disks (including the OS disk
and active swap), read-only/removable disks, active mappings and disks referenced
by libvirt VMs are blocked. Unmount intended data disks yourself before running
the wizard; it never unmounts a system or data filesystem automatically.

A dirty eligible disk requires typing `ERASE <serial>` before its partition and
filesystem signatures are removed. The disk identity and usage are rechecked
before erasure. For a retired ZFS/Ceph disk whose data you intend to discard,
run `bash host/bootstrap-microcloud.sh --erase-existing-storage` and choose
**Configure again** if prompted. The option also works with
`host/bootstrap-microcloud-join.sh`. Confirm that the disk is no longer used
by its pool or cluster before entering the erase token. An already raw disk
such as the prepared 980 PRO is inspected and left untouched.
The result is a raw disk, **not an ext4/NTFS format**: MicroCloud creates ZFS later
at initialization. `wipefs --backup` saves signature bytes in the privileged
user's home; these are not recoverable copies of the disk's data.

Router address exclusions must be confirmed before the wizard converts chosen
NetworkManager profiles to static IPv4, preserving the selected address/gateway/
DNS and existing route priorities. Any needed profile changes are displayed and
reapplied in place; a failed reapply attempts to restore the previous profile.
Use a local console when changing networking. This selection does not yet create
the management VM, its bridge, firewall policy or Wi-Fi-specific routing.

The wizard writes [microcloud.vars.yml](microcloud.vars.yml) for platform mode
or `microcloud.join.vars.yml` for joining mode automatically and
keeps a timestamped copy before replacing an existing file. These vars contain
no credentials. On a fresh platform, the wizard shows the host settings and
stage plan before asking to apply disk and network changes and continue. It
then installs missing component snaps, offers management VM provisioning, and
offers cluster initialization before broker setup. If you skip VM provisioning,
the wizard still offers cluster initialization.

On subsequent runs, select **Continue setup** to inspect the local stages and
resume from the installed snaps, running management VM, or initialized cluster.
**Preview setup** shows the same stage status. For a preview that bypasses
prerequisite installation and the interactive wizard entirely, run
`bash host/bootstrap-microcloud.sh --plan` from the repository root. It uses the
saved settings path, or the file supplied with `--output`. A joining node still
offers its separate finish, preflight, preview, and apply actions.

Management VM provisioning asks you to confirm the host routing and firewall
changes and offers to generate a management vars file or use an existing one.
Choose **Generate management VM settings** to save the file without
provisioning. The generator asks for a dedicated Ed25519 public key file and
offers to generate a key pair if it is missing. If the private key already
exists, it offers to recover the public key from it. It uses the saved
MicroCloud network settings as editable defaults.
The [standalone provisioning playbook](microcloud-management/provision.yml)
is still available.
Sudo authentication happens in your terminal when needed.
**Continue setup** reuses the existing file without repeating disk preparation.
Use **Configure again** to review and replace those saved settings.

Other options:

```shell
bash host/bootstrap-microcloud.sh --list
bash host/bootstrap-microcloud.sh --output /absolute/path/to/host-inputs.yml
```

`--list` only inventories the host; it never prompts, requests sudo or changes
anything. [The example vars](microcloud.vars.example.yml) remains a reference for
noninteractive provisioning; hand-authoring YAML is not required.

### One-time Docker removal on the existing host

Fresh MicroCloud hosts are assumed not to have Docker. There is no Docker
removal, image/volume inventory or cleanup logic in the reusable playbook.
For this existing host only, run:

```shell
sudo bash host/remove-host-docker.sh
```

This uses apt's normal confirmation prompt to remove installed Docker engine/
CLI/plugins packages. Docker data directories, images, volumes and the shared
containerd runtime are retained. It does not prune data or flush firewall rules.
Reboot afterward to clear stale runtime networking, then check existing libvirt
VM connectivity before continuing with the wizard. Run this script only on the
physical host, not inside development VMs.

## Run from the repository root

First run the integrated read-only stage:

```shell
ansible-playbook -i localhost, host/microcloud.yml --ask-become-pass \
  -e microcloud_preflight_only=true
```

Then preview and apply the reviewed bootstrap:

```shell
ansible-playbook -i localhost, host/microcloud.yml --ask-become-pass --check
ansible-playbook -i localhost, host/microcloud.yml --ask-become-pass
```

An alternate vars file can be selected with
`-e microcloud_vars_file=/absolute/path/to/host-inputs.yml`. Do not skip tasks or
start in the middle of the play; the mandatory preflight is the safety boundary.
Check mode executes read-only probes but skips backups and snap writes. It is a
preview, not evidence that snap installation ran.

Preflight checks the disk, expected active static IPv4 addresses, planned subnet
overlap with assigned addresses and all IPv4 route tables, host capacity, KVM,
libvirt, installed snap tracks and existing LXD resources. Initialized/offline
LXD requires recovery/adoption rather than this fresh bootstrap. VPN routes only
appear if present during inspection; check disconnected VPN ranges manually.

The playbook takes protected configuration snapshots under
`microcloud_backup_root`. Snapshotting firewall rules does not replace reviewing
them. NetworkManager backups contain Wi-Fi credentials: the backup directory is
root-only; keep any off-host copies protected.

Only absent LXD/MicroCloud snaps are installed, with explicit compatible tracks
and cohorts. Existing snaps are not automatically refreshed or switched between
tracks. Automatic refreshes are held; coordinate tested updates as a separate
maintenance operation. Ceph and OVN are omitted for this local-storage design.
Rerunning before initialization rechecks the host and leaves installed versions
alone, while retaining a fresh configuration snapshot.

MicroCloud 2.x automatically creates an Ubuntu FAN bridge when MicroOVN is
omitted; skipping OVN does not leave networking unconfigured. Dependency setup
loads `vxlan` before its first use and persists it across boots. This lets
iproute2 see `/proc/sys/net/fan/IFLA_VXLAN_FAN_MAP` before forming its request.
Otherwise an initial request can use legacy attribute 33 while a newer kernel
expects another value, producing `binary attribute size out of range`.
Preflight stops if the kernel's FAN attribute is unavailable. This check does
not guarantee compatibility with every kernel/iproute2 combination; see the
[upstream FAN issue](https://github.com/canonical/lxd/issues/16714).

After initialization, inspect `lxc network show lxdfan0`. FAN's underlay may be
selected from the default route rather than the MicroCloud member interface.
Confirm it is reachable between all members and fits the intended firewall/
routing policy. A later replacement with another workload network is a separate
platform change, not an effect of skipping OVN.

On a fresh host, snapd may be running before its initial seeding completes. Both
modes wait up to five minutes for `snap wait system seed.loaded` before component
installation; a short remaining device-registration race is retried only for
the specific "device not yet seeded or device model not acknowledged" error.
Other installation failures stop immediately. If seeding times out, inspect
`sudo snap changes` and `sudo journalctl -u snapd.service` and rerun after fixing
the reported issue. Check-mode previews skip the wait. The seed timeout can be
overridden with `microcloud_snap_seed_timeout` in host inputs.

## Cluster initialization

### Joining node

After the joining-node bootstrap succeeds, compare `snap list microcloud lxd`
with the existing member. The versions must match before joining; matching
tracks alone do not prove matching revisions. Use a unique hostname and fixed
address on the same discovery subnet, allow the required multicast/service
traffic, and give the joining node its own raw storage disk. The existing
member must have a live `microcloud init` discovery session, or run
`sudo microcloud add` there if initialization has already completed.

On the joining node:

```shell
sudo microcloud join
```

Do not run `microcloud init` on the joining node. Enter the passphrase from the
existing member and finish the prompts on both sides. The bootstrap never
captures join passphrases or joins automatically. The current component set
omits Ceph/OVN; a cluster using additional services needs matching services on
the joining node. Local storage remains per-member and is not replicated.

### Platform initialization

Run the platform bootstrap from the physical console. When the wizard asks to
initialize MicroCloud, review the local managed-bridge topology and host firewall.
After confirmation, the wizard rechecks the selected raw disk and opens
`microcloud init` in the same terminal. It skips this stage if local LXD is
already clustered.

In the MicroCloud prompts, select one member, the displayed member address, and
the displayed stable disk ID for local storage. Skip distributed Ceph/OVN. Use
the exact disk ID when filtering disks. Keep inbound API traffic limited to the
reviewed administration paths and inspect listeners and firewall rules afterward.

Verify cluster membership, pools and networks using `microcloud cluster list`,
`lxc cluster list`, `lxc storage list` and `lxc network list`; check both existing
libvirt VMs' networking. Broker setup also requires separately prepared LXD
credentials. See the [broker setup guide](microcloud-bootstrap/broker.md).

## Recovery and fresh reinstalls

### Uninstall a single-member deployment

Run the uninstall script from the same account that ran bootstrap. Start with
the read-only plan:

```shell
bash host/uninstall-microcloud.sh
```

To preview and then remove the deployment including its dedicated ZFS pool:

```shell
sudo bash host/uninstall-microcloud.sh --destroy-storage
sudo bash host/uninstall-microcloud.sh --apply --destroy-storage
```

The apply command asks you to type `UNINSTALL <hostname>`. It purges the
MicroCloud and LXD snaps, removes the dedicated management VM and network,
cleans up their host routing and firewall rules, and removes the broker's local
certificate and signing files. After VM teardown, it removes the saved SSH host
entry for `172.28.240.2` and the dedicated `~/.ssh/microcloud-management`
login key pair. Bootstrap offers to generate a replacement login key and
updates the saved management VM settings with the new public key. A new
management VM generates fresh SSH host keys on its first boot.
Omit `--destroy-storage` to keep the ZFS pool.
That flag requires `zfsutils-linux`. It checks the saved whole-disk ID and,
if the pool exists, verifies that the pool has exactly one device on that disk.
It then clears the ZFS signatures and GPT from the dedicated disk, including
when an earlier uninstall already destroyed the pool and left its partitions.
The script refuses disks with unexpected partitions, mounts or VM attachments.

The script keeps the saved bootstrap settings and backups, physical NIC
configuration, shared host packages, reviewed broker policy,
and Cloudflare resources. It removes the bootstrap-owned persistent module
settings. Existing runtime sysctl values are left in place because they may be
shared with other services. Multi-member clusters require a cluster
decommissioning procedure.

If initialization fails after peers join, inspect both `microcloud cluster list`
and `lxc cluster list` before retrying anything. They may already be clustered,
while network/pool definitions were rolled back. Do not blindly rerun `init`,
bootstrap or disk preparation: initialization can leave ZFS signatures behind
even when `lxc storage list` is empty. Inventory native ZFS pools/import
candidates and preserve them through an explicit recovery review.

The 2026-12-04 two-VM lab hit this failure before its default profile was written.
After VXLAN preloading, `lxdfan0` was created on both existing members with the
original `192.168.121.0/24` underlay. The rollback had marked each native ZFS
`local` pool destroyed; they were recovered by their verified per-disk GUIDs,
without formatting. LXD's logical `local` pool now uses the new empty dataset
`local/microcloud` on each native pool, preserving the recovered old contents.
The default root/NIC profile and per-member image/backup volumes were completed.
This records that lab's recovery, not a generic instruction to import arbitrary
destroyed pools or bypass storage preflight. Review actual state per recovery.

Configuration snapshots contain addresses/routes, libvirt network definitions,
firewall rules and NetworkManager profiles. Restore only the affected settings
from the console after review; do not blindly flush/replace live firewall rules.
They are not instance/volume backups. After initialization, use LXD recovery and
off-host workload backups. A fresh OS with retained storage must take adoption/
recovery, even if no LXD packages are installed yet.
