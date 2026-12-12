#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 4 ]]; then
  echo "Usage: bash $0 LXD_REMOTE PROJECT INSTANCE PRIVATE_K3S_IP" >&2
  exit 2
fi

remote=$1
project=$2
instance=$3
private_ip=$4

# Run from hosted CI with the disposable project's restricted LXD client.
python3 - "$private_ip" <<'PY'
import ipaddress
import socket
import sys

address = ipaddress.ip_address(sys.argv[1])
if not address.is_private or address.is_loopback or address.is_unspecified or address.is_link_local:
    sys.exit("Supply the private K3s VM address.")
try:
    with socket.create_connection((str(address), 6443), timeout=5):
        sys.exit("K3s port 6443 is reachable directly from this runner.")
except OSError:
    print("K3s port 6443 is unreachable directly from this runner.")
PY

lxc exec "${remote}:${instance}" --project "$project" --mode non-interactive -- \
  /usr/local/bin/k3s kubectl get --raw=/readyz
printf '\nK3s readiness verified through LXD exec.\n'
