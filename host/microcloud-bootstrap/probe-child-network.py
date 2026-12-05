#!/usr/bin/env python3
"""Verify the isolated child network with two disposable LXD VMs."""

import argparse
import ipaddress
import re
import json
import secrets
import subprocess
import time
from urllib.parse import urlencode

import yaml

SOCKET = "/var/snap/lxd/common/lxd/unix.socket"
PROJECT = "ci-runners"
run_id = secrets.token_hex(4)
created = []


def api(path, method="GET", body=None, raw=False):
    if "?" in path:
        path += "&project=" + PROJECT
    else:
        path += "?project=" + PROJECT
    argv = ["curl", "-fsS", "--max-time", "12", "--unix-socket", SOCKET, "-X", method,
            "http://localhost" + path]
    if body is not None:
        argv += ["-H", "Content-Type: application/json", "--data-binary", "@-"]
    reply = subprocess.run(argv, input=None if body is None else json.dumps(body),
                           text=True, capture_output=True)
    if reply.returncode:
        try:
            reason = json.loads(reply.stdout).get("error", reply.stderr.strip())
        except ValueError:
            reason = reply.stderr.strip()
        raise RuntimeError(f"{method} {path}: {reason}")
    return reply.stdout if raw else json.loads(reply.stdout)


def wait_operation(response):
    operation = response.get("operation")
    if not operation:
        return
    for _ in range(70):
        result = api(operation)["metadata"]
        if result["status"] == "Success":
            return
        if result["status_code"] >= 400:
            raise RuntimeError(result.get("err") or result["status"])
        time.sleep(2)
    raise RuntimeError("LXD operation did not complete")


def read_result(name, path, attempts=45):
    for _ in range(attempts):
        try:
            return api(f"/1.0/instances/{name}/files?" + urlencode({"path":path}), raw=True)
        except RuntimeError:
            time.sleep(3)
    raise RuntimeError(f"{name} did not publish {path}")


def create(name, address, script, image, cert=None):
    profile = api("/1.0/profiles/staging-runner")["metadata"]
    nic = {**profile["devices"]["eth0"], "ipv4.address": address}
    files = [{"path": "/var/tmp/mc-isolation-check", "permissions": "0700", "content": script}]
    if cert:
        files.append({"path": "/var/tmp/mc-isolation-cert.pem", "permissions": "0644", "content": cert})
    config = {"write_files": files, "runcmd": [["/bin/bash", "/var/tmp/mc-isolation-check"]]}
    response = api("/1.0/instances", "POST", {
        "name":name, "type":"virtual-machine", "profiles":["staging-runner"], "ephemeral":False,
        "source":{"type":"image","fingerprint":image},
        "devices":{"eth0":nic},
        "config":{"boot.mode":"uefi-secureboot","limits.cpu":"1","limits.memory":"1GiB",
                  "user.microcloud.probe":run_id, "cloud-init.user-data":"#cloud-config\n"+yaml.safe_dump(config)}
    })
    created.append(name)
    wait_operation(response)
    wait_operation(api(f"/1.0/instances/{name}/state","PUT",{"action":"start","timeout":40,"force":False}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--lxd-name", required=True)
    parser.add_argument("--lxd-ip", required=True, type=lambda value: str(ipaddress.IPv4Address(value)))
    parser.add_argument("--lan-address", required=True, type=lambda value: str(ipaddress.IPv4Address(value)))
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9a-f]{64}", args.image) or not re.fullmatch(r"[A-Za-z0-9.-]+", args.lxd_name):
        parser.error("Expected an exact image fingerprint and LXD certificate hostname")
    peer = "mc-probe-peer-" + run_id
    runner = "mc-probe-runner-" + run_id
    try:
        certificate = api("/1.0")["metadata"]["environment"]["certificate"]
        create(peer, "172.28.242.248", """#!/bin/bash
    set -eu
    systemd-run --unit=mc-probe-canary /usr/bin/python3 -m http.server 18080 --bind 0.0.0.0
    for i in $(seq 1 15); do
      if curl -fsS --max-time 1 http://127.0.0.1:18080/ >/dev/null; then
        printf 'ready\n' > /var/tmp/mc-isolation-result
        exit 0
      fi
      sleep 1
    done
    """, args.image)
        if read_result(peer, "/var/tmp/mc-isolation-result").strip() != "ready":
            raise RuntimeError("Test peer listener did not start")
        create(runner, "172.28.242.249", """#!/bin/bash
    set -u
    report=/var/tmp/mc-isolation-result
    record() {
      local name=$1
      shift
      if "$@" >/dev/null 2>&1; then echo "$name PASS"; else echo "$name FAIL"; fi
    }
    blocked() {
      ! timeout 3 bash -c 'exec 3<>/dev/tcp/$1/$2' _ "$1" "$2"
    }
    {
      record github curl -fsS --retry 2 --max-time 8 https://api.github.com/
      record packages curl -fsS --retry 2 --max-time 8 https://archive.ubuntu.com/ubuntu/dists/noble/Release
      record lxd curl -fsS --max-time 8 --cacert /var/tmp/mc-isolation-cert.pem --resolve arslan-main:8443:192.168.1.254 https://arslan-main:8443/1.0
      record management-blocked blocked 172.28.240.2 22
      record lan-blocked blocked 192.168.0.1 443
      record workload-blocked blocked 172.28.241.1 53
      record peer-blocked blocked 172.28.242.248 18080
    } > "$report.tmp"
    mv "$report.tmp" "$report"
    """.replace("arslan-main", args.lxd_name).replace("192.168.1.254", args.lxd_ip)
               .replace("192.168.0.1", args.lan_address), args.image, certificate)
        output = read_result(runner, "/var/tmp/mc-isolation-result")
        print(output, end="", flush=True)
        if len(output.splitlines()) != 7 or "FAIL" in output:
            raise RuntimeError("Runner isolation probe did not pass")
    finally:
        cleanup_errors = []
        for name in reversed(created):
            try:
                instance = api(f"/1.0/instances/{name}")["metadata"]
                if instance["config"].get("user.microcloud.probe") != run_id:
                    raise RuntimeError("Instance ownership marker is missing")
                if instance["status"] != "Stopped":
                    wait_operation(api(f"/1.0/instances/{name}/state","PUT",{"action":"stop","timeout":10,"force":True}))
                wait_operation(api(f"/1.0/instances/{name}","DELETE"))
                print(f"Removed disposable test VM {name}", flush=True)
            except RuntimeError as exc:
                cleanup_errors.append(f"{name}: {exc}")
        if cleanup_errors:
            raise RuntimeError("Could not remove disposable test VMs: " + "; ".join(cleanup_errors))


if __name__ == "__main__":
    main()
