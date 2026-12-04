#!/usr/bin/env bash
# Shared host dependency entrypoint; sourcing this file never installs anything.
DEVSETUPS_VIRTUALIZATION_REPO_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
VAGRANT_USER=${SUDO_USER:-${USER:-$(id -un)}}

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

bootstrap_host_dependencies() {
  local profile=${1:-image}
  local tags
  case "$profile" in
    image) tags=deps,virtmanager,kvm,libvirt,qemu,packer,vagrant,vm_shared_folder ;;
    microcloud) tags=deps,kvm,libvirt,qemu,vagrant ;;
    *) echo "Unknown host dependency profile: $profile" >&2; return 2 ;;
  esac

  if ! command -v ansible-playbook >/dev/null 2>&1; then
    echo '[+] Installing the Ansible/Python bootstrap prerequisites...'
    sudo apt-get update
    sudo apt-get install -y ansible python3
  fi

  if [[ $profile == microcloud ]]; then
    run_as_vagrant_user ansible-playbook \
      "$DEVSETUPS_VIRTUALIZATION_REPO_ROOT/host/microcloud-dependencies.yml" \
      -i localhost, --ask-become-pass
  fi

  echo "[+] Installing host dependencies using existing roles ($profile)..."
  run_as_vagrant_user ansible-playbook "$DEVSETUPS_VIRTUALIZATION_REPO_ROOT/main.yml" \
    -i localhost, --connection=local --extra-vars state=present --tags "$tags" --ask-become-pass

  if ! has_vagrant_libvirt_plugin; then
    echo "[+] Installing vagrant-libvirt for user $VAGRANT_USER..."
    run_as_vagrant_user vagrant plugin install vagrant-libvirt
  fi
}

microcloud_host_dependencies_needed() {
  local tool groups
  for tool in ansible-playbook python3 qemu-system-x86_64 virsh vagrant lsblk wipefs \
              udevadm ip nmcli snap curl nft iptables-save ip6tables-save tar timeout awk systemctl; do
    command -v "$tool" >/dev/null 2>&1 || return 0
  done
  has_vagrant_libvirt_plugin || return 0
  groups=$(id -nG "$VAGRANT_USER") || return 0
  [[ " $groups " == *' kvm '* && " $groups " == *' libvirt '* ]] || return 0
  systemctl is-active --quiet snapd.socket || return 0
  # A stopped libvirt service is repaired by the existing libvirt role.
  timeout 10 virsh -c qemu:///system uri >/dev/null 2>&1 || return 0
  return 1
}
