#!/usr/bin/env bash
# One-time cleanup for an existing host; never invoked by MicroCloud bootstrap.
set -euo pipefail

if [[ ${1:-} == --help ]]; then
  echo 'Usage: sudo bash host/remove-host-docker.sh'
  echo 'Removes installed Docker packages. Leaves images/volumes/data and shared containerd alone.'
  exit 0
fi
if (( EUID != 0 )); then
  echo 'Run with sudo: sudo bash host/remove-host-docker.sh' >&2
  exit 1
fi

candidates=(docker-ce docker-ce-cli docker-ce-rootless-extras docker-buildx-plugin
            docker-compose-plugin docker.io docker-compose docker-doc)
mapfile -t packages < <(
  dpkg-query -W -f='${binary:Package} ${db:Status-Status}\n' "${candidates[@]}" 2>/dev/null |
    awk '$2 == "installed" {print $1}'
)
if (( ${#packages[@]} == 0 )); then
  echo 'No matching Docker packages are installed.'
  exit 0
fi
printf 'Removing Docker packages stops the host Docker engine.\n'
printf 'Docker data directories and shared containerd are retained.\n'
# apt displays the removal plan and prompts before making changes.
apt-get remove -- "${packages[@]}"
echo 'Docker package removal finished. Reboot before MicroCloud setup to clear stale runtime rules.'
