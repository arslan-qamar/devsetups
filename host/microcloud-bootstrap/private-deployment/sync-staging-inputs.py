#!/usr/bin/env python3
"""Sync only staging deployment inputs to the trusted private GitHub repository."""

import argparse
import base64
import ipaddress
import json
from pathlib import Path
import subprocess

REPOSITORY = "arslan-qamar/gaspeep-staging-deploy"
ENVIRONMENT = "microcloud-staging"


def checked(command, *, data=None):
    result = subprocess.run(command, input=data, capture_output=True, text=True, timeout=40)
    if result.returncode:
        raise RuntimeError(f"{Path(command[0]).name} could not complete the {command[1]} step.")
    return result.stdout.strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ssh-key", type=Path, default=Path.home() / ".ssh/microcloud-management")
    parser.add_argument("--k3s-ip", required=True, type=ipaddress.IPv4Address)
    args = parser.parse_args()
    if args.k3s_ip not in ipaddress.IPv4Network("172.28.241.0/24"):
        parser.error("Use the K3s node IP on the staging workload bridge.")

    ssh = ["ssh", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=5",
           "-o", "StrictHostKeyChecking=yes", "-i", str(args.ssh_key), "platform-admin@172.28.240.2"]
    kube = "sudo -n -H -u microcloud-bootstrap /snap/bin/lxc exec platform:gaspeep-staging-k3s --project gaspeep-staging -- k3s kubectl "
    public_ca = checked([*ssh, kube + "config view --raw --minify -o jsonpath='{.clusters[0].cluster.certificate-authority-data}'"])
    token_encoded = checked([*ssh, kube + "get secret deployer-token --namespace gaspeep -o jsonpath='{.data.token}'"])
    if not base64.b64decode(public_ca, validate=True).startswith(b"-----BEGIN CERTIFICATE-----"):
        raise ValueError("K3s returned an invalid certificate authority.")
    token = base64.b64decode(token_encoded, validate=True).decode()
    if not token:
        raise ValueError("The scoped deployer token is empty.")
    server = f"https://{args.k3s_ip}:6443"
    kubeconfig = {
        "apiVersion": "v1", "kind": "Config", "current-context": "gaspeep-microcloud-staging",
        "clusters": [{"name": "microcloud-staging", "cluster": {
            "server": server, "certificate-authority-data": public_ca}}],
        "users": [{"name": "deployer", "user": {"token": token}}],
        "contexts": [{"name": "gaspeep-microcloud-staging", "context": {
            "cluster": "microcloud-staging", "user": "deployer", "namespace": "gaspeep"}}],
    }
    values = {"STAGING_KUBECONFIG_B64": base64.b64encode(json.dumps(kubeconfig).encode()).decode()}
    names = ("STAGING_MIGRATION_DATABASE_URL", "STAGING_RUNTIME_ENV_FILE",
             "STAGING_GHCR_PULL_TOKEN", "STAGING_GHCR_PULL_USERNAME")
    for name in names:
        value = checked(["doppler", "secrets", "get", name, "--plain", "--project", "gaspeep", "--config", "stg"])
        if not value:
            raise ValueError(f"Doppler returned an empty {name}.")
        values[name] = value
    username = values.pop("STAGING_GHCR_PULL_USERNAME")
    target = ["--repo", REPOSITORY, "--env", ENVIRONMENT]
    for name, value in values.items():
        checked(["gh", "secret", "set", name, *target], data=value)
    for name, value in {"MICROCLOUD_K3S_SERVER": server, "STAGING_GHCR_PULL_USERNAME": username}.items():
        checked(["gh", "variable", "set", name, *target, "--body", value])
    print(f"Scoped kubeconfig and staging deployment inputs synced to {REPOSITORY}/{ENVIRONMENT}.")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(str(exc)) from None
