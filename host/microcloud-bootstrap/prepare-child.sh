#!/bin/bash
# Runs as root inside the dedicated child VM via the LXD agent.
set -euo pipefail

runner_user=microcloud-deploy
runner_root=/opt/microcloud-child-runner
identity=/home/$runner_user/.config/microcloud
runner_version=2.338.2
runner_digest=baebf204307bac6193480852732f0aba2ae97b6c5597c244f4d5558390147c40

case "${1:-}" in
  prepare)
    if [[ -s "$identity/client.key" || -s "$identity/client.crt" ]]; then
      test -s "$identity/client.key" && test -s "$identity/client.crt"
    fi
    if [[ ! -x "$runner_root/config.sh" ]]; then
      export DEBIAN_FRONTEND=noninteractive
      apt-get update -qq
      apt-get install -qy ca-certificates curl gh git jq unzip python3 openssl libicu74
      getent passwd "$runner_user" >/dev/null || useradd --system --user-group --create-home --shell /bin/bash "$runner_user"
      install -d -m 0700 -o "$runner_user" -g "$runner_user" "$runner_root" "$identity"
      archive=$(mktemp)
      trap 'rm -f "$archive"' EXIT
      curl --fail --silent --show-error --location --max-time 120 \
        "https://github.com/actions/runner/releases/download/v$runner_version/actions-runner-linux-x64-$runner_version.tar.gz" -o "$archive"
      printf '%s  %s\n' "$runner_digest" "$archive" | sha256sum --check --status
      tar --extract --gzip --file "$archive" --directory "$runner_root" --no-same-owner
      chown -R "$runner_user:$runner_user" "$runner_root"
    fi
    if [[ ! -s "$identity/client.key" ]]; then
      runuser -u "$runner_user" -- sh -c 'umask 077; openssl req -x509 -newkey rsa:3072 -sha256 -nodes -days 365 -subj /CN=microcloud-child-runner -keyout "$1/client.key" -out "$1/client.crt"' sh "$identity"
    fi
    install -m 0644 /root/microcloud-lxd-server.crt "$identity/server.crt"
    if [[ ! -x /snap/lxd/current/bin/lxc ]]; then
      snap install lxd --channel=5.21/stable
    fi
    if [[ ! -x /usr/local/bin/terraform ]]; then (
      version=1.13.5
      work=$(mktemp -d)
      base="https://releases.hashicorp.com/terraform/$version"
      zip="terraform_${version}_linux_amd64.zip"
      trap 'rm -f "$work/$zip" "$work/sums"; rmdir "$work"' EXIT
      curl -fsS --retry 2 "$base/$zip" -o "$work/$zip"
      curl -fsS --retry 2 "$base/terraform_${version}_SHA256SUMS" -o "$work/sums"
      (cd "$work" && awk -v zip="$zip" '$2 == zip' sums | sha256sum --check --status)
      unzip -o "$work/$zip" terraform -d /usr/local/bin
    ); fi
    ;;
  probe)
    address=$2
    project=$3
    lxd_ip=${4:-}
    [[ "$address" =~ ^https://[A-Za-z0-9.-]+:8443$ && "$project" =~ ^[a-z][a-z0-9-]+$ ]]
    resolution=()
    if [[ -n "$lxd_ip" ]]; then
      [[ "$lxd_ip" =~ ^[0-9.]+$ ]]
      resolution=(--resolve "${address#https://}:$lxd_ip")
    fi
    check() {
      runuser -u "$runner_user" -- curl -sS --max-time 8 --output /dev/null --write-out '%{http_code}' \
        "${resolution[@]}" --cacert "$identity/server.crt" --key "$identity/client.key" --cert "$identity/client.crt" "$address$1"
    }
    [[ "$(check "/1.0/instances?project=$project")" == 200 ]]
    for denied in default ci-runners; do
      case "$(check "/1.0/instances?project=$denied")" in 403|404) ;; *) exit 1 ;; esac
    done
    # LXD 6 lists the identities the caller may view. A restricted client may
    # see its own certificate, so require exactly that one and no other.
    fingerprint=$(openssl x509 -in "$identity/client.crt" -outform DER | sha256sum | cut -d' ' -f1)
    visible=$(runuser -u "$runner_user" -- curl -sS --max-time 8 \
      "${resolution[@]}" --cacert "$identity/server.crt" --key "$identity/client.key" \
      --cert "$identity/client.crt" "$address/1.0/certificates" |
      jq -r '.metadata | sort | join(",")')
    [[ "$visible" == "/1.0/certificates/$fingerprint" ]]
    [[ "$(check "/1.0/certificates/$fingerprint")" == 200 ]]
    ;;
  registered)
    if [[ -s "$runner_root/.runner" ]]; then echo yes; else echo no; fi
    ;;
  register)
    target=$2
    group=$3
    name=$4
    [[ "$target" =~ ^[A-Za-z0-9-]+(/[A-Za-z0-9_.-]+)?$ && "$name" =~ ^[a-z][a-z0-9-]+$ ]]
    group_args=()
    if [[ "$target" == */* ]]; then
      [[ -z "$group" ]]
    else
      [[ -n "$group" ]]
      group_args=(--runnergroup "$group")
    fi
    IFS= read -r token
    [[ "$token" =~ ^[A-Za-z0-9_-]+$ ]]
    cd "$runner_root"
    runuser -u "$runner_user" -- ./config.sh --unattended --url "https://github.com/$target" \
      --token "$token" "${group_args[@]}" --name "$name" --labels "$name" --work _work
    ;;
  start)
    cat > /etc/systemd/system/microcloud-child-runner.service <<'UNIT'
[Unit]
Description=MicroCloud dedicated deployment runner
After=network-online.target
Wants=network-online.target
[Service]
User=microcloud-deploy
Group=microcloud-deploy
WorkingDirectory=/opt/microcloud-child-runner
Environment=TF_VAR_client_certificate_file=/home/microcloud-deploy/.config/microcloud/client.crt
Environment=TF_VAR_client_key_file=/home/microcloud-deploy/.config/microcloud/client.key
ExecStart=/opt/microcloud-child-runner/run.sh
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
[Install]
WantedBy=multi-user.target
UNIT
    systemctl daemon-reload
    systemctl enable --now microcloud-child-runner.service
    systemctl is-active --quiet microcloud-child-runner.service
    ;;
  *) exit 2 ;;
esac
