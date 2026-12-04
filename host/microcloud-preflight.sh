#!/usr/bin/env bash
# Read-only checks for a new MicroCloud host. Never prepares disks or networks.
set -uo pipefail

usage() {
  cat <<'EOF'
Usage: bash host/microcloud-preflight.sh --storage-device /dev/disk/by-id/ID \
         [--member-interface br0] [--egress-interface wlo1] [--role platform|join]

Run with sudo for the read-only disk signature probe. This script makes no
changes. Exit 0: automated checks passed; 1: checks failed; 2: invalid input or
missing tools. Manual topology, release, firewall and backup gates still apply.
EOF
}

storage_device=''
member_interface='br0'
egress_interface='wlo1'
node_role=platform
while (( $# )); do
  case "$1" in
    --help|-h) usage; exit 0 ;;
    --storage-device|--member-interface|--egress-interface|--role)
      if (( $# < 2 )) || [[ -z $2 || $2 == --* ]]; then
        printf 'Missing value for %s\n' "$1" >&2
        exit 2
      fi
      case "$1" in
        --storage-device) storage_device=$2 ;;
        --member-interface) member_interface=$2 ;;
        --egress-interface) egress_interface=$2 ;;
        --role) node_role=$2 ;;
      esac
      shift 2 ;;
    *) printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done
if [[ $node_role != platform && $node_role != join ]]; then
  echo '--role must be platform or join' >&2
  exit 2
fi

if [[ $storage_device != /dev/disk/by-id/* || $storage_device == *-part[0-9]* ]]; then
  printf 'Specify a stable whole-disk path with --storage-device /dev/disk/by-id/ID.\n' >&2
  exit 2
fi

missing=0
tools=(readlink lsblk wipefs ip nmcli systemctl timeout awk snap ansible-playbook python3 curl nft iptables-save ip6tables-save tar)
if [[ $node_role == platform ]]; then tools+=(virsh vagrant qemu-system-x86_64); fi
for tool in "${tools[@]}"; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    printf 'MISSING: %s (install prerequisites, then rerun)\n' "$tool" >&2
    missing=1
  fi
done
(( missing == 0 )) || exit 2

failures=0
fail() { printf 'FAIL: %s\n' "$*"; failures=$((failures + 1)); }
pass() { printf 'PASS: %s\n' "$*"; }

printf 'Read-only MicroCloud host preflight\n'
if [[ -c /dev/kvm ]]; then
  pass 'KVM device exists; LXD uses it through its service.'
else
  fail 'KVM device missing; configure host virtualization first.'
fi

if [[ -r /proc/sys/net/fan/IFLA_VXLAN_FAN_MAP ]]; then
  pass "Ubuntu FAN attribute is available: $(cat /proc/sys/net/fan/IFLA_VXLAN_FAN_MAP)"
else
  fail 'Ubuntu FAN mapping attribute is unavailable. Load vxlan through dependency setup before using the no-MicroOVN topology.'
fi

if disk=$(readlink -e -- "$storage_device") && [[ -b $disk ]]; then
  printf '\nStorage: %s -> %s\n' "$storage_device" "$disk"
  if types=$(lsblk -nr -o TYPE -- "$disk"); then
    if [[ $types == disk ]]; then
      pass 'Whole disk with no child partitions or mapped devices.'
    else
      fail 'Selected storage is not an unused whole disk; partitions/mappings remain.'
    fi
  else
    fail 'Cannot inventory selected disk.'
  fi
  if mounts=$(lsblk -nr -o MOUNTPOINTS -- "$disk"); then
    if [[ -z $(printf '%s\n' "$mounts" | awk 'NF') ]]; then
      pass 'No mountpoints reported on the disk or its children.'
    else
      fail 'Selected disk or a child has a mountpoint (including swap).'
    fi
  else
    fail 'Cannot verify disk mountpoints.'
  fi
  if signatures=$(wipefs --no-act --noheadings --output TYPE -- "$disk" 2>&1); then
    if [[ -z $signatures ]]; then
      pass 'No partition-table or filesystem signatures found.'
    else
      fail "Disk signatures remain: $signatures"
    fi
  else
    fail "Signature probe failed; rerun with sudo and resolve the error: $signatures"
  fi
else
  fail 'Selected stable disk path is absent or is not a block device.'
fi

for interface in "$member_interface" "$egress_interface"; do
  printf '\nNetwork interface: %s\n' "$interface"
  if addresses=$(ip -4 -o address show dev "$interface" scope global 2>/dev/null) && [[ -n $addresses ]]; then
    printf '%s\n' "$addresses"
  else
    fail "$interface has no global IPv4 address or does not exist."
  fi
  if profile=$(nmcli -g GENERAL.CON-UUID device show "$interface" 2>/dev/null) && [[ -n $profile && $profile != -- ]]; then
    if method=$(nmcli -g ipv4.method connection show uuid "$profile" 2>/dev/null) && [[ $method == manual ]]; then
      pass "$interface uses a persistent manual IPv4 profile."
    else
      fail "$interface needs OS-level static IPv4 configuration; router reservations alone still use DHCP."
    fi
  else
    fail "$interface has no active NetworkManager profile; review host network management."
  fi
done

printf '\nExisting host services\n'
if [[ $node_role == platform ]] && ! timeout 10 virsh -c qemu:///system list --all; then
  fail 'Cannot inventory system libvirt domains; check the service and permissions.'
fi
if routes=$(ip -4 route show default) && [[ -n $routes ]]; then
  printf '%s\n' "$routes"
else
  fail 'No IPv4 default route found, or route inspection failed.'
fi

printf '\nManual gates: router exclusions, release/OS compatibility, capacity, disk\n'
printf 'ownership (including stopped VMs), topology, firewall, Wi-Fi-only guest\n'
printf 'routing and backups. This check does not authorize disk initialization.\n'
if (( failures )); then
  printf '\n%d automated check(s) failed. Resolve them before host bootstrap.\n' "$failures"
  exit 1
fi
printf '\nAutomated checks passed; complete the manual gates before initialization.\n'
