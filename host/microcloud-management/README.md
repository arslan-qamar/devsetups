# Physical MicroCloud management VM

## Current deployment, 2026-12-04

The physical machine `main-host` was initialized successfully using MicroCloud
`2/stable`, LXD `5.21/stable`, and the previously approved Samsung 980 PRO
serial `S5GXNX0T245929W`. The `local` ZFS pool uses that disk. Its ARC limit is
8 GiB. The host OS and libvirt images remain on the 970 EVO.

The independent libvirt domain `microcloud-management` has 2 vCPUs, 3 GiB RAM,
a 32 GiB root disk, one NIC, and address `172.28.240.2/24` on `mc-mgmt`.
It was built from the checksum-pinned Ubuntu cloud image in
[provision.yml](./provision.yml). It has no host folders or forwarded SSH agent.
The dedicated administration key is outside this repository, at
`~/.ssh/microcloud-management` on the physical host.

```bash
ssh -i ~/.ssh/microcloud-management platform-admin@172.28.240.2
```

The `gaspeep-staging` LXD project has isolated profiles/volumes, managed NIC/disk
restrictions, blocked low-level VM configuration, and quotas. Its profile uses
the platform bridge `mc-workloads`, `172.28.241.1/24`, with IPv6 disabled.
See [project inventory](../microcloud-platform.vars.yml).

The repository runner `microcloud-gaspeep-staging-main-host` registered and
reported online before the incident below. The old lab runner was removed
from GitHub. The service runs as `gaspeep-release`, without sudo or LXD group
membership. Its private LXD client key is generated inside the management VM
at `/home/gaspeep-release/.config/microcloud/client.key`; only its public
certificate was exported and registered, restricted to `gaspeep-staging`.

The server fingerprint read directly from the physical host's cluster certificate:

```text
24a935426bdeb7e5a37d20b72bae143c6c5b2224b8de9e1074543b56561bdfa5
```

Ethernet remains the host's preferred default route. Source routing sends
management traffic through `wlo1` and gateway `192.168.1.1`, and the runner and
workload subnets each carry their own policy table (`242` and `241`) with an
unreachable fallback and egress filtering. Without table `241` the workload
subnet fell through to the main table, left through the Ethernet uplink, and was
dropped by the isolation `oifname` rule; the 2026-12-06 first boot exposed this.
Direct guest HTTPS worked after restoring Ethernet preference. Wi-Fi
loss/recovery and reboot acceptance remain outstanding.

## Recovery required before further deployment

At about 23:18 Sydney time, kernel `7.0.0-44-generic` logged:

```text
Voluntary context switch within RCU read-side critical section!
CPU: 14 ... Comm: nmbd
```

Subsequent reports show RCU stalls, `wpa_supplicant` holding the routing mutex,
and PID 1, NetworkManager, and network inspection commands blocked in kernel
waits. Approximately 45 GiB RAM was available. These are kernel stalls, rather
than evidence of memory exhaustion. The trace closely resembles
[Ubuntu bug 2064176](https://bugs.launchpad.net/ubuntu/+source/linux/+bug/2064176),
which documents FAN-related RCU locking failures and hung SSH/LXD operations.
The exact defect in the running kernel has not been confirmed.

MicroCloud created the fallback `lxdfan0` network during initialization, even
though this single-host project's profile uses the separate regular bridge.
Review and remove the unused FAN configuration under a recovered, verified
kernel before accepting this host. Do not change kernels without checking ZFS
module/pool compatibility and existing hardware drivers.

Kernel evidence is saved outside the checkout at
`~/.local/state/devsetups/microcloud-kernel-2026-12-04.log`.
Host bootstrap backups are under
`/var/backups/devsetups-microcloud/bootstrap-n36171b5` (root-only).

[prepare-recovery.py](./prepare-recovery.py) writes a reversible boot gate for
LXD. It does not reboot or stop anything. Check whether it completed before
rebooting; a successful run prints its confirmation. With the gate installed,
LXD requires `/run/devsetups-microcloud-lxd-reviewed` to exist before it starts.
The independent management VM remains separately owned by libvirt.

Save desktop work before recovering/rebooting the physical host. The hung
kernel may prevent an ordinary service-managed shutdown. No automatic reboot
has been requested by this setup.

The recovery-gate command also stalled before it could write its file. Do not
assume that gate is installed. For a single recovery boot, edit the selected
Ubuntu entry in GRUB (`e`), append the following to its `linux` line, and boot
with Ctrl+X or F10:

```text
systemd.mask=snap.lxd.daemon.service
```

This temporarily prevents LXD from recreating the FAN network while the host
is recovered. It does not delete MicroCloud configuration, ZFS storage or the
independent libvirt management guest. Resolve the FAN/kernel issue before
removing the mask and starting LXD. Keep the existing kernel selection until
an alternative kernel's storage and hardware compatibility has been checked.

## Resume checklist

1. Check that the host kernel and networking are responsive after recovery.
   Inspect the FAN issue before re-enabling LXD. Do not rerun initialization.
2. Confirm storage imports and review the default profile/FAN network from
   the host's local admin context. The project already uses `mc-workloads`.
3. Apply [verification playbook](../verify-physical-microcloud.yml) after the
   kernel gate is resolved. It installs the updated routing service, reconnect
   hooks, persistent ARC service, and [UFW rules](./ufw-tasks.yml).
   These final updates were **not applied** before the stall.
4. Confirm the API through the runner identity and prove that other projects,
   trust escalation, raw VM configuration, host paths, and unmanaged NICs fail.
   Test Wi-Fi loss, return traffic, DNS, and service restart behavior.
5. Configure the private `gaspeep-staging-deploy` repository's
   `microcloud-staging` environment for `https://192.168.1.254:8443`, member
   `arslan-main`, and the fingerprint above. Set `MICROCLOUD_STATE_KEY` to
   `gaspeep/staging-microcloud-host/terraform.tfstate`; preserve the old lab state.
6. Run the deployment repository's plan and apply workflows from the current
   GasPeep main SHA. The first apply replaced the tainted K3s VM, K3s reached
   `Ready`, and `/srv/gaspeep/uploads` stayed on the retained 10 GiB volume. The
   child identity is restricted to `gaspeep-staging`: `default` and `ci-runners`
   return 403 and low-level VM configuration is blocked. Resize and
   retained-volume recovery tests remain.

The one-time [physical setup playbook](../setup-physical-microcloud.yml) was
already applied successfully. Its initialization stage expects a blank approved
disk and is **not** an adoption or rerun procedure for this initialized host.
