#!/usr/bin/env bash
set -euo pipefail
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
source "$script_dir/lib/virtualization-dependencies.sh"
original_args=("$@")

read_only=false
dependencies_only=false
node_role=platform
wizard_args=()
while (( $# )); do
  case "$1" in
    --list|--plan|--help|-h) read_only=true; wizard_args+=("$1"); shift ;;
    --dependencies-only) dependencies_only=true; shift ;;
    --erase-existing-storage) wizard_args+=("$1"); shift ;;
    --role)
      if (( $# < 2 )) || [[ $2 != platform && $2 != join ]]; then
        echo '--role must be platform or join' >&2
        exit 2
      fi
      node_role=$2; shift 2 ;;
    --output)
      if (( $# < 2 )) || [[ -z $2 || $2 == --* ]]; then
        echo 'Missing value for --output' >&2
        exit 2
      fi
      wizard_args+=("$1" "$2"); shift 2 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done
wizard_args+=(--role "$node_role")

# Inspection/help must not install packages, plugins or start services.
if [[ $read_only == true ]]; then
  exec python3 "$script_dir/configure-microcloud.py" "${wizard_args[@]}"
fi
if (( EUID == 0 )); then
  echo 'Run as your normal login user; dependency installation requests sudo when needed.' >&2
  exit 1
fi

refresh_virtualization_groups() {
  if [[ $node_role == platform ]] && virtualization_groups_need_refresh; then
    if [[ ${DEVSETUPS_MICROCLOUD_GROUPS_REFRESHED:-0} == 1 ]]; then
      echo 'Group refresh did not take effect. Check sudo group policy, or log out/in and rerun.' >&2
      exit 1
    fi
    echo 'Refreshing this setup process with your new virtualization groups; no logout is needed.'
    # sudo initializes the target user's supplementary groups. Stay as the same
    # non-root user, preserve arguments, and retry only once to avoid a loop.
    exec sudo -H -u "$VAGRANT_USER" -- env DEVSETUPS_MICROCLOUD_GROUPS_REFRESHED=1 \
      bash "$script_dir/bootstrap-microcloud.sh" "${original_args[@]}"
  fi
}

refresh_virtualization_groups
# Ubuntu's sudo-rs can emit a PAM prompt that the packaged Ansible does not recognize.
if [[ -z ${ANSIBLE_BECOME_EXE:-} && -z ${ANSIBLE_SUDO_EXE:-} && -x /usr/bin/sudo.ws ]] &&
   [[ $(readlink -f /usr/bin/sudo) == $(readlink -f /usr/bin/sudo-rs) ]]; then
  export ANSIBLE_SUDO_EXE=/usr/bin/sudo.ws
fi
if microcloud_host_dependencies_needed "$node_role"; then
  echo "Required prerequisites are missing/unavailable for mode: $node_role."
  if [[ $node_role == platform ]]; then
    echo 'Setup uses the existing deps/kvm/libvirt/qemu/vagrant roles plus host inspection tools.'
  else
    echo 'Joining setup installs inspection/network tools and loads KVM; no libvirt/Vagrant/system QEMU.'
  fi
  if [[ ! -t 0 ]]; then
    echo 'Rerun in a terminal to install host prerequisites.' >&2
    exit 1
  fi
  read -r -p 'Install/repair these host prerequisites now? [Y/n]: ' response
  if [[ ${response,,} == n || ${response,,} == no ]]; then
    exit 1
  fi
  if [[ $node_role == join ]]; then
    bootstrap_host_dependencies microcloud-join
  else
    bootstrap_host_dependencies microcloud
  fi
fi
refresh_virtualization_groups
if [[ ! -c /dev/kvm ]]; then
  echo '/dev/kvm is missing. Verify hardware/nested virtualization and the KVM kernel module.' >&2
  exit 1
fi
if [[ $node_role == platform ]] && { [[ ! -r /dev/kvm || ! -w /dev/kvm ]] || \
   ! timeout 10 virsh -c qemu:///system uri >/dev/null 2>&1; }; then
  echo 'KVM/libvirt access is not ready. Verify /dev/kvm permissions, hardware virtualization and libvirt.' >&2
  exit 1
fi
if [[ $dependencies_only == true ]]; then
  echo 'MicroCloud host prerequisites are ready.'
  exit 0
fi
exec python3 "$script_dir/configure-microcloud.py" "${wizard_args[@]}"
