#!/usr/bin/env bash
set -euo pipefail
umask 077
base="$HOME/.local/share/devsetups-agents"
install -d -m 700 "$base" "$base/gnupg" "$HOME/.ssh"
mkdir -p "$HOME/.local/bin"

# Only the ubuntu account needs permission to replace stale forwarded sockets.
sudo -n bash -se <<'SSHD'
set -eu
conf=/etc/ssh/sshd_config.d/60-devsetups-agents.conf
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
printf '%s\n' 'Match User ubuntu' '    StreamLocalBindUnlink yes' 'Match all' > "$tmp/new"
if ! cmp -s "$tmp/new" "$conf"; then
  if [ -f "$conf" ]; then cp -p "$conf" "$tmp/old"; fi
  install -m 644 "$tmp/new" "$conf"
  if ! /usr/sbin/sshd -t ||
     ! /usr/sbin/sshd -T -C user=ubuntu,host=localhost,addr=127.0.0.1 | grep -qx 'streamlocalbindunlink yes' ||
     ! systemctl reload ssh.service; then
    if [ -f "$tmp/old" ]; then cp -p "$tmp/old" "$conf"; else rm -f "$conf"; fi
    echo 'Could not enable StreamLocalBindUnlink for ubuntu' >&2
    exit 1
  fi
fi
SSHD

# Keep Git independent of the guest's default keyring and systemd agent sockets.
cat > "$HOME/.local/bin/devsetups-gpg" <<'WRAPPER'
#!/usr/bin/env bash
set -eu
base="$HOME/.local/share/devsetups-agents"
export GNUPGHOME="$base/gnupg"
socket=$(gpgconf --list-dirs agent-socket)
if [[ $(readlink "$socket" || true) != "$base/gpg" ]]; then
  [[ ! -e "$socket" || -L "$socket" ]] || { echo "Unexpected agent at $socket" >&2; exit 1; }
  ln -sfnT "$base/gpg" "$socket"
fi
exec gpg --no-autostart "$@"
WRAPPER

cat > "$base/import-signing-key" <<'IMPORT'
#!/usr/bin/env bash
set -euo pipefail
umask 077
[[ $1 =~ ^([0-9A-F]{40}|[0-9A-F]{64})$ ]]
base="$HOME/.local/share/devsetups-agents"
program="$HOME/.local/bin/devsetups-gpg"
certificate=$(mktemp "$base/certificate.XXXXXXXX")
trap 'rm -f "$certificate"' EXIT
cat > "$certificate"

# Check the incoming certificate itself. A previously imported key must not
# make a mismatched export pass, and a signing subkey is not the primary key.
primary=$("$program" --batch --with-colons --show-keys < "$certificate" |
  awk -F: '$1=="sec" {exit 1} $1=="pub" {primary=1} $1=="fpr" && primary {print $10; primary=0}')
if [[ $primary != "$1" ]]; then
  echo 'Expected exactly one public certificate matching the host signing fingerprint' >&2
  exit 1
fi

exec 9>"$base/import.lock"
flock 9
"$program" --batch --import < "$certificate"
managed="$base/gnupg/managed-fingerprint"
if [[ -f $managed ]]; then
  previous=$(cat "$managed")
  if [[ $previous != "$1" ]]; then
    [[ $previous =~ ^([0-9A-F]{40}|[0-9A-F]{64})$ ]]
    "$program" --batch --quick-set-ownertrust "$previous" undefined
  fi
fi
printf '%s\n' "$1" > "$certificate"
mv -fT "$certificate" "$managed"
"$program" --batch --quick-set-ownertrust "$1" ultimate
"$program" --batch --check-trustdb
git config --global user.signingkey "$1"
IMPORT

# OpenSSH removes its own socket on disconnect. A dangling link is ignored
# by the Match rule and replaced by the next authenticated session.
cat > "$base/connect-ssh" <<'CONNECT'
#!/usr/bin/env bash
set -eu
[[ -S ${SSH_AUTH_SOCK:?} ]]
ln -sfnT "$SSH_AUTH_SOCK" "$HOME/.local/share/devsetups-agents/ssh"
while [[ -S $SSH_AUTH_SOCK ]]; do sleep 60; done
CONNECT
chmod 700 "$HOME/.local/bin/devsetups-gpg" "$base/import-signing-key" "$base/connect-ssh"

# OpenSSH uses the first matching setting. Leave Vagrant's transient agent
# available when the persistent tunnel isn't up.
config="$HOME/.ssh/config"
touch "$config"
if ! grep -Fxq '# devsetups GitHub agent' "$config"; then
  {
    echo '# devsetups GitHub agent'
    echo 'Match host github.com,ssh.github.com exec "test -S ~/.local/share/devsetups-agents/ssh"'
    echo '    IdentityAgent ~/.local/share/devsetups-agents/ssh'
    echo 'Host *'
    cat "$config"
  } > "$base/ssh-config"
  cat "$base/ssh-config" > "$config"
  rm "$base/ssh-config"
fi

git config --global commit.gpgsign true
git config --global tag.gpgSign true
git config --global gpg.format openpgp
git config --global gpg.program "$HOME/.local/bin/devsetups-gpg"
git config --global gpg.openpgp.program "$HOME/.local/bin/devsetups-gpg"
if [[ -n ${GIT_NAME:-} ]]; then git config --global user.name "$GIT_NAME"; fi
if [[ -n ${GIT_EMAIL:-} ]]; then git config --global user.email "$GIT_EMAIL"; fi
git config --global rebase.autostash true
git config --global merge.autostash true
echo 'Desktop SSH and OpenPGP helpers installed.'
