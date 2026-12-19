#!/usr/bin/env bash
# Shared host dependency entrypoint; sourcing this file never installs anything.
DEVSETUPS_VIRTUALIZATION_REPO_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
if [[ ${EUID} -eq 0 ]]; then
  VAGRANT_USER=${SUDO_USER:-$(id -un)}
else
  VAGRANT_USER=$(id -un)
fi

run_as_vagrant_user() {
  if [[ ${EUID} -eq 0 && -n ${SUDO_USER:-} ]]; then
    sudo -u "$VAGRANT_USER" "$@"
  else
    "$@"
  fi
}

has_vagrant_libvirt_plugin() {
  command -v vagrant >/dev/null 2>&1 || return 1
  run_as_vagrant_user vagrant plugin list 2>/dev/null | grep -q '^vagrant-libvirt '
}

virtualization_groups_need_refresh() {
  local account_groups session_groups group
  account_groups=$(id -nG "$VAGRANT_USER") || return 1
  session_groups=$(id -nG) || return 1
  for group in kvm libvirt; do
    if [[ " $account_groups " == *" $group "* && " $session_groups " != *" $group "* ]]; then
      return 0
    fi
  done
  return 1
}

bootstrap_host_dependencies() {
  local profile=${1:-image}
  local tags
  case "$profile" in
    image) tags=deps,virtmanager,kvm,libvirt,qemu,packer,vagrant,vm_shared_folder ;;
    microcloud) tags=deps,kvm,libvirt,qemu,vagrant ;;
    microcloud-join) tags='' ;;
    *) echo "Unknown host dependency profile: $profile" >&2; return 2 ;;
  esac

  if ! command -v ansible-playbook >/dev/null 2>&1; then
    echo '[+] Installing the Ansible/Python bootstrap prerequisites...'
    sudo apt-get update
    sudo apt-get install -y ansible python3
  fi

  if [[ $profile == microcloud || $profile == microcloud-join ]]; then
    local node_role=platform
    [[ $profile == microcloud-join ]] && node_role=join
    run_as_vagrant_user ansible-playbook \
      "$DEVSETUPS_VIRTUALIZATION_REPO_ROOT/host/microcloud-dependencies.yml" \
      -i localhost, --ask-become-pass -e "microcloud_node_role=$node_role"
  fi

  if [[ -n $tags ]]; then
    echo "[+] Installing host dependencies using existing roles ($profile)..."
    # Use classic sudo for Ansible when sudo-rs is the system default.
    if [[ $profile == image && /usr/bin/sudo -ef /usr/bin/sudo-rs &&
          -x /usr/bin/sudo.ws && -z ${ANSIBLE_BECOME_EXE:-} && -z ${ANSIBLE_SUDO_EXE:-} ]]; then
      local -x ANSIBLE_BECOME_EXE=/usr/bin/sudo.ws
    fi
    run_as_vagrant_user ansible-playbook "$DEVSETUPS_VIRTUALIZATION_REPO_ROOT/main.yml" \
      -i localhost, --connection=local --extra-vars state=present --tags "$tags" --ask-become-pass
  fi

  if [[ $profile != microcloud-join ]] && ! has_vagrant_libvirt_plugin; then
    echo "[+] Installing vagrant-libvirt for user $VAGRANT_USER..."
    run_as_vagrant_user vagrant plugin install vagrant-libvirt
  fi
}

microcloud_host_dependencies_needed() {
  local tool groups node_role=${1:-platform}
  local tools=(ansible-playbook python3 lsblk wipefs \
              udevadm ip nmcli snap curl nft iptables-save ip6tables-save tar timeout awk systemctl)
  if [[ $node_role == platform ]]; then
    tools+=(qemu-system-x86_64 virsh vagrant)
  fi
  for tool in "${tools[@]}"; do
    command -v "$tool" >/dev/null 2>&1 || return 0
  done
  systemctl is-active --quiet snapd.socket || return 0
  # iproute2 must see the kernel's FAN attribute before its first VXLAN request.
  [[ -r /proc/sys/net/fan/IFLA_VXLAN_FAN_MAP ]] || return 0
  if [[ $node_role == platform ]]; then
    has_vagrant_libvirt_plugin || return 0
    groups=$(id -nG "$VAGRANT_USER") || return 0
    [[ " $groups " == *' kvm '* && " $groups " == *' libvirt '* ]] || return 0
    # A stopped libvirt service is repaired by the existing libvirt role.
    timeout 10 virsh -c qemu:///system uri >/dev/null 2>&1 || return 0
  else
    [[ -c /dev/kvm ]] || return 0
  fi
  return 1
}
