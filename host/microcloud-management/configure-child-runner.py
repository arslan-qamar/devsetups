#!/usr/bin/env python3
"""Verify runner isolation and prepare the staging management runner."""

import argparse
import base64
from contextlib import nullcontext
import hashlib
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
BOOTSTRAP = HERE.parent / "microcloud-bootstrap"
SOCKET = "/var/snap/lxd/common/lxd/unix.socket"
CLIENT_NAME = "microcloud-bootstrap-management"
IMAGE_SOURCE = "https://cloud-images.ubuntu.com/releases"

sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("management_services", HERE / "configure-broker-tunnel.py")
services = importlib.util.module_from_spec(spec)
spec.loader.exec_module(services)


def lxd(path, body=None):
    command = ["curl", "--fail-with-body", "--silent", "--show-error", "--max-time", "15",
               "--unix-socket", SOCKET, f"http://localhost{path}"]
    if body is not None:
        command.extend(["-H", "Content-Type: application/json", "--data-binary", "@-"])
    result = subprocess.run(command, input=json.dumps(body) if body is not None else None,
                            capture_output=True, text=True)
    if result.returncode:
        reply = json.loads(result.stdout) if result.stdout else {}
        raise RuntimeError(reply.get("error") or "Cannot reach local LXD")
    return json.loads(result.stdout)


def prepare_image(fingerprint):
    path = "/1.0/images?project=default"
    if f"/1.0/images/{fingerprint}" in lxd(path)["metadata"]:
        return
    reply = lxd(path, {
        "public": False, "auto_update": False,
        "source": {"type": "image", "mode": "pull", "protocol": "simplestreams",
                   "server": IMAGE_SOURCE, "fingerprint": fingerprint, "image_type": "virtual-machine"},
    })
    operation = reply["operation"]
    for _ in range(90):
        status = lxd(operation)["metadata"]
        if status["status"] == "Success":
            return
        if status["status_code"] >= 400:
            raise RuntimeError(f"Cannot import pinned Ubuntu image: {status['err']}")
        time.sleep(4)
    raise RuntimeError("Pinned image import is still running")


def authorize_management_certificate(certificate):
    der = ssl.PEM_cert_to_DER_cert(certificate)
    fingerprint = hashlib.sha256(der).hexdigest()
    matches = [item for item in lxd("/1.0/certificates?recursion=1")["metadata"]
               if item["name"] == CLIENT_NAME or item["fingerprint"] == fingerprint]
    if matches:
        if (len(matches) != 1 or matches[0]["name"] != CLIENT_NAME or matches[0]["fingerprint"] != fingerprint or
                matches[0]["restricted"] or matches[0]["type"] != "client"):
            raise RuntimeError("Existing LXD management trust differs. Review it before rerunning.")
        return
    lxd("/1.0/certificates", {
        "name": CLIENT_NAME, "type": "client", "certificate": base64.b64encode(der).decode(), "restricted": False,
    })
    print("Registered the management VM public certificate with LXD.", flush=True)


def private_file(path, content):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(content)


def configure(args):
    settings = json.loads(args.settings.read_text(encoding="utf-8"))
    parsed = urlsplit(settings["lxd_address"])
    lxd_ip = str(ipaddress.IPv4Address(settings["lxd_probe_ip"]))
    fingerprint = settings["runner_image_fingerprint"]
    if (not re.fullmatch(r"[0-9a-f]{64}", fingerprint) or
            not re.fullmatch(r"[A-Za-z0-9.-]+", parsed.hostname or "") or
            parsed.scheme != "https" or parsed.port != 8443 or parsed.username or parsed.path or
            parsed.query or parsed.fragment):
        raise ValueError("Review the pinned image and LXD HTTPS endpoint in the settings.")
    lxd("/1.0/profiles/staging-runner?project=ci-runners")
    app, key = services.doppler_app("DEPLOYMENT_RUNNER", "enrollment-app.pem")
    app["key_path"] = "/etc/microcloud-runner-bootstrap/enrollment-app.pem"
    settings["enrollment_app"] = app
    prepare_image(fingerprint)
    subprocess.run([sys.executable, str(BOOTSTRAP / "probe-child-network.py"), "--image", fingerprint,
                    "--lxd-name", parsed.hostname, "--lxd-ip", lxd_ip, "--lan-address", args.lan_address],
                   check=True)
    settings["isolation_verified"] = True

    server_cert = lxd("/1.0")["metadata"]["environment"]["certificate"]
    base_command = ["ansible-playbook", "-i", str(args.inventory), str(HERE / "child-runner-settings.yml")]
    env_scope = nullcontext(os.environ) if args.use_agent else services.management_ssh_environment(args.private_key)
    with tempfile.TemporaryDirectory(prefix="mc-child-settings-") as temporary, env_scope as ssh_env:
        directory = Path(temporary)
        private_file(directory / "settings.json", json.dumps(settings))
        private_file(directory / "enrollment-app.pem", key)
        private_file(directory / "lxd-server.crt", server_cert)
        public = directory / "client.crt"
        variables = {
            "runner_client_public": str(public),
            "runner_settings_source": str(directory / "settings.json"),
            "runner_enrollment_key": str(directory / "enrollment-app.pem"),
            "runner_server_certificate": str(directory / "lxd-server.crt"),
            "runner_platform_url": f"https://{lxd_ip}:8443",
            "ansible_ssh_private_key_file": str(args.private_key),
            "ansible_ssh_args": "-C -o ControlMaster=no -o ControlPath=none",
            "ansible_ssh_extra_args": "-o BatchMode=yes -o ConnectTimeout=5 -o ConnectionAttempts=1",
        }
        def run_stage(stage):
            subprocess.run([*base_command, "--tags", stage, "-e", json.dumps(variables)], env=ssh_env, check=True)
        run_stage("identity")
        authorize_management_certificate(public.read_text(encoding="utf-8"))
        run_stage("settings")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, default=BOOTSTRAP / "runner-settings.gaspeep-staging.example.json")
    parser.add_argument("--inventory", type=Path, default=HERE / "inventory.ini")
    parser.add_argument("--private-key", type=Path, default=Path.home() / ".ssh/microcloud-management")
    parser.add_argument("--lan-address", required=True, type=lambda value: str(ipaddress.IPv4Address(value)))
    parser.add_argument("--use-agent", action="store_true", help="Use the SSH identity already unlocked in your session")
    args = parser.parse_args()
    try:
        configure(args)
    except (ValueError, RuntimeError, KeyError, OSError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Child runner preparation stopped: {exc}\n")
    print("Isolation verified and management runner settings installed.")


if __name__ == "__main__":
    main()
