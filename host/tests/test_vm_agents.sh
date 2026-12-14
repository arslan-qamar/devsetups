#!/usr/bin/env bash
# Offline integration checks. Never contact a real VM, agent, sshd or service manager.
set -euo pipefail
cd "$(dirname "$0")/../.."
export HOME=$(mktemp -d)
trap 'rm -rf "$HOME"' EXIT
export GIT_CONFIG_GLOBAL="$HOME/.gitconfig" GIT_NAME=Test GIT_EMAIL=test@example.org
export PATH="$HOME/bin:$PATH" XDG_RUNTIME_DIR="$HOME/runtime"
mkdir -p "$HOME/bin" "$XDG_RUNTIME_DIR/gcr"
cat > "$HOME/bin/sudo" <<'MOCK'
#!/usr/bin/env bash
set -euo pipefail
[[ $* == '-n bash -se' ]]
sed -e 's|^conf=.*|conf="$HOME/sshd.conf"|' -e 's|/usr/sbin/sshd|sshd|g' | bash -se
MOCK
cat > "$HOME/bin/sshd" <<'MOCK'
#!/usr/bin/env bash
[[ ! -f $HOME/invalid ]] || exit 1
echo 'streamlocalbindunlink yes'
MOCK
cat > "$HOME/bin/systemctl" <<'MOCK'
#!/usr/bin/env bash
echo "$*" >> "$HOME/systemctl-log"
MOCK
chmod +x "$HOME/bin/"*
setup() { bash 'dev vms/setup_git_gpg_signing.sh'; }
echo previous > "$HOME/sshd.conf"
touch "$HOME/invalid"
if setup; then exit 1; fi
grep -qx previous "$HOME/sshd.conf"
rm "$HOME/invalid"
setup
setup
[[ $(grep -c '^reload ssh.service$' "$HOME/systemctl-log") == 1 ]]
grep -Fxq 'Match User ubuntu' "$HOME/sshd.conf"
grep -Fxq '    StreamLocalBindUnlink yes' "$HOME/sshd.conf"
base="$HOME/.local/share/devsetups-agents"
for script in "$base/connect-ssh" "$base/import-signing-key" "$HOME/.local/bin/devsetups-gpg"; do bash -n "$script"; done
[[ $(grep -c '^Match ' "$HOME/.ssh/config") == 1 ]]
[[ $(git config --global gpg.format) == openpgp ]]
[[ $(git config --global gpg.program) == "$HOME/.local/bin/devsetups-gpg" ]]
[[ ! -e "$HOME/.gnupg/git-signing-passphrase" ]]
ssh -T -G -F "$HOME/.ssh/config" github.com </dev/null > "$HOME/config"
if grep -q '^identityagent ' "$HOME/config"; then exit 1; fi

# A socket inode is sufficient for test -S, even on hosts that forbid bind().
export socket=$(find /run -type s -print -quit 2>/dev/null || true)
if [[ ! -S $socket ]]; then
  socket="$HOME/socket"
  python3 -c 'import socket,sys; socket.socket(socket.AF_UNIX).bind(sys.argv[1])' "$socket"
fi
ln -s "$socket" "$XDG_RUNTIME_DIR/gcr/ssh"
ln -s "$socket" "$base/ssh"
ssh -T -G -F "$HOME/.ssh/config" github.com </dev/null > "$HOME/config"
grep -q '^identityagent .*/devsetups-agents/ssh$' "$HOME/config"
ssh -T -G -F "$HOME/.ssh/config" example.org </dev/null > "$HOME/config"
if grep -q '^identityagent ' "$HOME/config"; then exit 1; fi

# Exercise the actual GnuPG trust database using public Ubuntu archive keys.
archive=/usr/share/keyrings/ubuntu-archive-keyring.gpg
if [[ -r $archive ]]; then
  export GNUPGHOME="$HOME/fixture"
  mkdir -m 700 "$GNUPGHOME"
  gpg --no-autostart --batch --import "$archive"
  mapfile -t keys < <(gpg --no-autostart --batch --with-colons --list-keys |
    awk -F: '$1=="pub" {primary=1} $1=="fpr" && primary {print $10; primary=0}')
  first=${keys[0]}
  second=${keys[1]}
  gpg --no-autostart --batch --export "$first" > "$HOME/first"
  gpg --no-autostart --batch --export "$second" > "$HOME/second"
  import_key="$base/import-signing-key"
  ownertrust() { "$HOME/.local/bin/devsetups-gpg" --batch --export-ownertrust | awk -F: '$2==6 {print $1}'; }
  "$import_key" "$first" < "$HOME/first"
  "$import_key" "$first" < "$HOME/first"
  [[ $(ownertrust) == "$first" ]]
  # A cached matching key must not mask a mismatched or multi-key payload.
  if "$import_key" "$first" < "$HOME/second"; then exit 1; fi
  if "$import_key" "$second" < "$archive"; then exit 1; fi
  [[ $(ownertrust) == "$first" && $(git config --global user.signingkey) == "$first" ]]
  "$import_key" "$second" < "$HOME/second"
  [[ $(ownertrust) == "$second" && $(git config --global user.signingkey) == "$second" ]]
  [[ -z $(gpg --no-autostart --batch --export-ownertrust | awk -F: '$2==6 {print $1}') ]]
  git config --global --unset user.signingkey
  unset GNUPGHOME
fi

export fingerprint=1234567890ABCDEF1234567890ABCDEF12345678
uuid=11111111-1111-1111-1111-111111111111
profile="$HOME/test vm"
state="$HOME/.config/devsetups-agents/$uuid"
mkdir -p "$profile/.vagrant/machines/vm/libvirt"
echo "$uuid" > "$profile/.vagrant/machines/vm/libvirt/id"
export VAGRANT_CUSTOM_KEY_PATH="$HOME/test key"
touch "$VAGRANT_CUSTOM_KEY_PATH"
cat > "$HOME/bin/mock" <<'MOCK'
#!/usr/bin/env bash
set -eu
case "${0##*/}" in
  ssh-add) exit 0 ;;
  virsh)
    case $3 in
      domstate) if [[ -f $HOME/stopped ]]; then echo 'shut off'; else echo running; fi ;;
      event) echo "$*" >> "$HOME/events"; rm "$HOME/stopped" ;;
      domifaddr) echo "vnet0 mac ipv4 $ip/24" ;;
      *) exit 1 ;;
    esac ;;
  gpgconf)
    case "$*" in
      '--list-dirs agent-extra-socket') echo "$socket" ;;
      '--list-dirs agent-socket') echo "$GNUPGHOME/S.gpg-agent" ;;
      '--launch gpg-agent') [[ ! -f $HOME/no-gpg ]] ;;
      *) exit 1 ;;
    esac ;;
  gpg)
    case "$*" in
      *--list-secret-keys*) printf 'sec:::::::::\nfpr:::::::::%s:\n' "$fingerprint" ;;
      "--batch --export $fingerprint") echo public ;;
      '--no-autostart --batch --import') [[ $(cat) == public ]]; echo imported >> "$HOME/imports" ;;
      '--no-autostart --batch --with-colons --show-keys')
        [[ $(cat) == public ]]
        printf 'pub:::::::::\nfpr:::::::::%s:\nsub:::::::::\nfpr:::::::::ABCD:\n' "$fingerprint" ;;
      "--no-autostart --batch --quick-set-ownertrust $fingerprint ultimate") exit 0 ;;
      '--no-autostart --batch --quick-set-ownertrust '*" undefined") exit 0 ;;
      '--no-autostart --batch --check-trustdb') exit 0 ;;
      *) exit 1 ;;
    esac ;;
  ssh)
    case " $* " in
      *' -A '*) [[ $SSH_AUTH_SOCK == "$XDG_RUNTIME_DIR/gcr/ssh" ]]; echo "$*" >> "$HOME/ssh-log" ;;
      *' -R '*) echo "$*" >> "$HOME/gpg-log" ;;
      *"/import-signing-key $fingerprint "*) "$HOME/.local/share/devsetups-agents/import-signing-key" "$fingerprint" ;;
      *'test -x '*) exit 0 ;;
      *) exit 1 ;;
    esac ;;
esac
MOCK
chmod +x "$HOME/bin/mock"
for tool in ssh-add virsh gpgconf gpg ssh; do ln -s mock "$HOME/bin/$tool"; done
export ip=192.0.2.1
ruby - "$profile" <<'RUBY'
require_relative 'dev vms/project_vm'
triggers = Object.new
def triggers.after(*actions)
  t = Struct.new(:info, :on_error, :run).new
  yield t
  actions.each { |action| File.write(File.join(ARGV.first, action.to_s), t.run.fetch(:inline)) }
end
ProjectVM.agent_triggers(Struct.new(:trigger).new(triggers), Dir.pwd, ARGV.first)
RUBY

# An unconfigured OpenPGP key must leave SSH operational.
if bash "$profile/up"; then exit 1; fi
grep -Fq "restart devsetups-agents@ssh-$uuid.service" "$HOME/systemctl-log"
[[ ! -f $state/registered ]]
git config --global user.signingkey "$fingerprint"
touch "$state/registered" # Upgrade a VM with the old, empty marker.
for action in provision reload up; do bash "$profile/$action"; done
[[ $(cat "$state/registered") == "$fingerprint" ]]
[[ $(grep -c "restart devsetups-agents@gpg-$uuid.service" "$HOME/systemctl-log") == 1 ]]
[[ $(readlink "$base/gnupg/S.gpg-agent") == "$base/gpg" ]]
bash 'dev vms/provision_validate_setup.sh' --forwarded-agent
runner="$HOME/.local/libexec/devsetups-vm-agents"
unset SSH_AUTH_SOCK
touch "$HOME/stopped" "$HOME/no-gpg"
"$runner" run "ssh-$uuid"
grep -Fq "event --domain $uuid --event lifecycle" "$HOME/events"
if "$runner" run "gpg-$uuid"; then exit 1; fi
rm "$HOME/no-gpg"
for ip in 192.0.2.1 192.0.2.2; do
  "$runner" run "ssh-$uuid"
  "$runner" run "gpg-$uuid"
  grep -F "ubuntu@$ip " "$HOME/ssh-log" | grep -Fq 'StrictHostKeyChecking=yes'
  grep -F "ubuntu@$ip" "$HOME/gpg-log" | grep -Fq " -a -N -o ExitOnForwardFailure=yes -R /home/ubuntu/.local/share/devsetups-agents/gpg:$socket "
done
[[ $(wc -l < "$HOME/imports") == 1 ]]
rm "$XDG_RUNTIME_DIR/gcr/ssh"
"$runner" run "gpg-$uuid"
bash "$profile/destroy"
if grep -q disable "$HOME/systemctl-log"; then exit 1; fi
host/vm-agents.sh disable "$profile"
cp "$HOME/systemctl-log" "$HOME/disabled-log"
for action in up provision reload; do bash "$profile/$action"; done
cmp "$HOME/disabled-log" "$HOME/systemctl-log"
host/vm-agents.sh enable "$profile"
[[ ! -f $state/disabled && -f $state/registered ]]
rm "$profile/.vagrant/machines/vm/libvirt/id"
bash "$profile/destroy"
[[ ! -d $state ]]
grep -Fxq -- "--user disable --now devsetups-agents@ssh-$uuid.service devsetups-agents@gpg-$uuid.service" "$HOME/systemctl-log"
echo 'VM agent tests passed'
