#!/bin/bash
set -e
echo "Validating basic setup..."

# SSH key
if [ "${1:-}" = "--forwarded-agent" ]; then
  ssh-add -l >/dev/null || { echo "ERROR: No forwarded SSH identity"; exit 1; }
else
  [ -f ~/.ssh/id_ed25519 ] || (echo "ERROR: SSH key missing!" && exit 1)
fi

git config --global --get user.name
git config --global --get user.email
test "$(git config --global --get gpg.format)" = openpgp
test -x "$(git config --global --get gpg.openpgp.program)"
base="$HOME/.local/share/devsetups-agents"
test -x "$base/connect-ssh"
test -x "$base/import-signing-key"
echo "Guest configuration validated. Run vm-agents.sh check on the host after registration."
