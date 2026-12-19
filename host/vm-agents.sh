#!/usr/bin/env bash
set -euo pipefail
umask 077
die() { echo "$*" >&2; exit 1; }

action=${1:-}
case "$action" in
  run)
    kind=${2%%-*}
    uuid=${2#*-}
    [[ $kind == ssh || $kind == gpg ]] || die 'Unknown forwarding service' ;;
  cleanup|ensure|enable|disable|check)
    profile=${2:-.}
    id="$profile/.vagrant/machines/vm/libvirt/id"
    if [[ $action == cleanup ]]; then
      [[ ! -f $id ]] || exit 0 # Cancelled destroy
      uuid=${3:?Missing VM UUID}
    else
      [[ -f $id ]] || die "No Vagrant libvirt VM at $profile"
      uuid=$(cat "$id")
    fi ;;
  *) die "Usage: $0 enable|check|disable [profile-directory]" ;;
esac
[[ $uuid =~ ^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$ ]] || die 'Invalid VM UUID'
state="$HOME/.config/devsetups-agents/$uuid"
ssh_unit="devsetups-agents@ssh-$uuid.service"
gpg_unit="devsetups-agents@gpg-$uuid.service"
legacy_unit="devsetups-agents@$uuid.service"
base=/home/ubuntu/.local/share/devsetups-agents

# Only register once. Subsequent boots (including virt-manager) belong to systemd.
registration_attempts=1
if [[ $action == ensure ]]; then
  # Older registrations had an empty marker and still need the trust setup.
  [[ ! -f $state/disabled && ! -s $state/registered ]] || exit 0
  # SPICE may have just restarted the VM. A DHCP lease can outlive the reboot.
  registration_attempts=30
  action=enable
fi
if [[ $action == disable || $action == cleanup ]]; then
  if [[ $action == cleanup && ! -d $state ]]; then exit 0; fi
  install -d -m 700 "$state"
  touch "$state/disabled"
  if [[ -f $state/agent ]]; then
    systemctl --user disable --now "$legacy_unit"
  elif [[ -f $state/identity ]]; then
    systemctl --user disable --now "$ssh_unit" "$gpg_unit"
  fi
  if [[ $action == cleanup ]]; then rm -rf -- "$state"; fi
  exit 0
fi

virsh_cmd=(virsh -c qemu:///system)
export LC_ALL=C
if [[ $action == run ]]; then
  # A stopped guest has no usable SSH endpoint, even if its lease still exists.
  # Bound the wait in case a boot races with event subscription.
  while true; do
    domain_state=$("${virsh_cmd[@]}" domstate "$uuid")
    [[ $domain_state != 'shut off' ]] && break
    timeout 120s "${virsh_cmd[@]}" event --domain "$uuid" --event lifecycle ||
      [[ $? == 124 ]] || exit 1
  done
fi
addresses=$("${virsh_cmd[@]}" domifaddr "$uuid" --source lease)
ip=$(awk '$3=="ipv4" {split($4,a,"/"); print a[1]; exit}' <<< "$addresses")
[[ -n $ip ]] || die "No DHCP lease for $uuid"

if [[ $action == enable ]]; then
  here=$(cd "$(dirname "$0")" && pwd)
  identity=${VAGRANT_CUSTOM_KEY_PATH:-$here/../ubuntu-autoinstall/vagrant_custom_key}
  [[ -r $identity ]] || die "Missing Vagrant identity: $identity"
  identity=$(realpath "$identity")
  install -d -m 700 "$state"
else
  identity=$(cat "$state/identity")
fi
target="ubuntu@$ip"
opts=(-T -F /dev/null -i "$identity" -o IdentitiesOnly=yes -o ConnectTimeout=8
  -o HostKeyAlias="$uuid" -o UserKnownHostsFile="$state/known_hosts"
  -o HostKeyAlgorithms=ssh-ed25519 -o PreferredAuthentications=publickey
  -o ServerAliveInterval=15 -o ServerAliveCountMax=3)
client=(ssh "${opts[@]}" -o BatchMode=yes -o StrictHostKeyChecking=yes)

if [[ $action == run ]]; then
  if [[ $kind == ssh ]]; then
    runtime=${XDG_RUNTIME_DIR:-/run/user/$UID}
    if [[ -S $runtime/gcr/ssh ]]; then
      export SSH_AUTH_SOCK="$runtime/gcr/ssh"
    elif [[ ! -S ${SSH_AUTH_SOCK:-} ]]; then
      export SSH_AUTH_SOCK="$runtime/openssh_agent"
    fi
    [[ -S ${SSH_AUTH_SOCK:-} ]] || die 'No session SSH agent'
    exec "${client[@]}" -A "$target" "$base/connect-ssh"
  fi
  gpgconf --launch gpg-agent
  extra=$(gpgconf --list-dirs agent-extra-socket)
  [[ -S $extra ]] || die 'Missing GPG extra socket'
  exec "${client[@]}" -a -N -o ExitOnForwardFailure=yes -R "$base/gpg:$extra" "$target"
fi

if [[ $action == check ]]; then
  exec "${client[@]}" "$target" 'bash -s' <<'CHECK'
set -eu
base="$HOME/.local/share/devsetups-agents"
status=0
if ssh -G github.com 2>/dev/null | grep -Fxq -e "identityagent $base/ssh" -e 'identityagent ~/.local/share/devsetups-agents/ssh' &&
    SSH_AUTH_SOCK="$base/ssh" ssh-add -l; then
  echo 'GitHub SSH agent connected'
else
  echo 'GitHub SSH agent unavailable' >&2
  status=1
fi
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
test "$(git config --global --get gpg.format)" = openpgp
git init -q "$tmp"
git -C "$tmp" commit -q --allow-empty -S -m 'Test OpenPGP signing'
git -C "$tmp" -c gpg.minTrustLevel=ultimate verify-commit HEAD
exit "$status"
CHECK
fi

echo 'Compare the fingerprint with ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub in the VM console.'
ssh "${opts[@]}" -o ConnectionAttempts="$registration_attempts" -o StrictHostKeyChecking=ask \
  "$target" "test -x $base/connect-ssh && test -x $base/import-signing-key" ||
  case $? in
    1) die 'Missing guest helpers. Run vagrant provision --provision-with setup_git_signing first.' ;;
    *) die "SSH registration check failed for $target. See SSH output above." ;;
  esac
if [[ -f $state/agent ]]; then
  systemctl --user disable --now "$legacy_unit"
  rm -f "$state/agent"
fi
printf '%s\n' "$identity" > "$state/identity"
install -Dm755 "$here/vm-agents.sh" "$HOME/.local/libexec/devsetups-vm-agents"
install -Dm644 "$here/devsetups-agents@.service" "$HOME/.config/systemd/user/devsetups-agents@.service"
systemctl --user daemon-reload
rm -f "$state/disabled" "$state/registered"
systemctl --user enable "$ssh_unit"
systemctl --user restart "$ssh_unit"
echo "SSH forwarding enabled. Logs: journalctl --user -u $ssh_unit"

# Export only the public certificate during registration, never during reconnect.
key=$(git config --global --get user.signingkey) || die 'Set host user.signingkey and rerun enable. SSH remains enabled.'
keys=$(gpg --batch --with-colons --list-secret-keys -- "$key")
fingerprint=$(awk -F: '/^sec:/ {n++} /^fpr:/ && !f {f=$10} END {if(n==1) print f}' <<< "$keys")
[[ $fingerprint =~ ^([0-9A-F]{40}|[0-9A-F]{64})$ ]] || die 'Expected one host OpenPGP key'
gpg --batch --export "$fingerprint" | "${client[@]}" "$target" "$base/import-signing-key $fingerprint"
systemctl --user enable "$gpg_unit"
systemctl --user restart "$gpg_unit"
printf '%s\n' "$fingerprint" > "$state/registered"
echo "GPG forwarding enabled. Logs: journalctl --user -u $gpg_unit"
