#!/usr/bin/env python3
"""Validate application project data and produce platform-owned Ansible inputs."""

import argparse
import hashlib
import hmac
import json
from pathlib import Path
import re
import subprocess

MAX_DEFINITION_BYTES = 4096
LIMITS = {"virtual_machines", "cpu", "memory_gib", "disk_gib"}
RESOURCE_NAME = re.compile(r"[a-z][a-z0-9-]{0,62}")

RESTRICTIONS = {
    "restricted": "true",
    "restricted.devices.disk": "managed",
    "restricted.devices.nic": "managed",
    "restricted.devices.proxy": "block",
    "restricted.devices.gpu": "block",
    "restricted.devices.pci": "block",
    "restricted.devices.unix-block": "block",
    "restricted.devices.unix-char": "block",
    "restricted.containers.privilege": "unprivileged",
    "restricted.containers.nesting": "block",
    "restricted.containers.lowlevel": "block",
    "restricted.virtual-machines.lowlevel": "block",
    "limits.containers": "0",
}


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate project definition field")
        result[key] = value
    return result


def require_fields(value, fields):
    if not isinstance(value, dict) or value.keys() != fields:
        raise ValueError("unexpected or missing project definition fields")


def bounded_int(value, maximum):
    if type(value) is not int or type(maximum) is not int or not 1 <= value <= maximum:
        raise ValueError("resource quantity exceeds platform policy")
    return value


def render_definition(raw, policy, expected_digest):
    """Return a single project accepted by host/microcloud-platform.yml."""
    if len(raw) > MAX_DEFINITION_BYTES:
        raise ValueError("project definition is too large")
    if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected_digest):
        raise ValueError("project definition digest does not match request")
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
    require_fields(data, {"schema_version", "project", "pool", "network", "root_size_gib", "limits"})
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise ValueError("unsupported project definition schema")
    for field in ("project", "pool", "network"):
        if (
            not isinstance(data[field], str)
            or not RESOURCE_NAME.fullmatch(data[field])
            or data[field] != policy[field]
        ):
            raise ValueError(f"{field} is outside platform policy")
    if data["project"] in {"default", "ci-runners"}:
        raise ValueError("project is reserved for platform operations")
    require_fields(data["limits"], LIMITS)
    limits = {
        name: bounded_int(data["limits"][name], policy["limits"][name])
        for name in sorted(LIMITS)
    }
    root_size = bounded_int(data["root_size_gib"], policy["root_size_gib"])
    if root_size > limits["disk_gib"]:
        raise ValueError("root disk exceeds project disk quota")
    cluster_target = policy["cluster_target"]
    if cluster_target not in {"allow", "block"}:
        raise ValueError("invalid platform cluster targeting policy")
    config = {
        **RESTRICTIONS,
        "restricted.networks.access": data["network"],
        "restricted.cluster.target": cluster_target,
        "limits.virtual-machines": str(limits["virtual_machines"]),
        "limits.instances": str(limits["virtual_machines"]),
        "limits.cpu": str(limits["cpu"]),
        "limits.memory": f'{limits["memory_gib"]}GiB',
        "limits.disk": f'{limits["disk_gib"]}GiB',
    }
    return {
        "microcloud_projects": [{
            "name": data["project"],
            "pool": data["pool"],
            "network": data["network"],
            "root_size": f"{root_size}GiB",
            "config": config,
        }]
    }


def inspect_drift(project, query):
    """Compare existing project settings and default profile without mutating LXD."""
    name = project["name"]
    current = query("/1.0/projects", {"recursion": "1"})
    existing = next((entry for entry in current if entry["name"] == name), None)
    if existing is None:
        return ["project missing"]
    config = {
        **project["config"],
        "features.networks": "false",
        "features.images": "true",
        "features.profiles": "true",
        "features.storage.volumes": "true",
    }
    differences = [
        f"project setting differs: {key}"
        for key, value in sorted(config.items())
        if existing["config"].get(key) != value
    ]
    profile = query("/1.0/profiles/default", {"project": name})
    expected_devices = {
        "root": {"type": "disk", "path": "/", "pool": project["pool"], "size": project["root_size"]},
        "eth0": {"type": "nic", "network": project["network"], "name": "eth0"},
    }
    if profile["config"]:
        differences.append("unexpected default profile configuration")
    if profile["devices"] != expected_devices:
        differences.append("default profile devices differ")
    return differences


def lxd_query(path, params):
    from urllib.parse import urlencode

    response = subprocess.run(
        ["lxc", "query", "-X", "GET", f"{path}?{urlencode(params)}"],
        capture_output=True, check=True, timeout=15,
    )
    return json.loads(response.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("definition", type=Path)
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--inspect-lxd", action="store_true", help="Report drift using read-only LXD queries")
    args = parser.parse_args()
    try:
        with args.definition.open("rb") as definition:
            raw = definition.read(MAX_DEFINITION_BYTES + 1)
        policy = json.loads(args.policy.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
        rendered = render_definition(raw, policy, args.sha256)
        if args.inspect_lxd:
            differences = inspect_drift(rendered["microcloud_projects"][0], lxd_query)
            print(json.dumps({"differences": differences}, indent=2))
            return 2 if differences else 0
        print(json.dumps(rendered, indent=2))
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        parser.exit(1, f"Project definition rejected ({type(exc).__name__}).\n")
    except subprocess.SubprocessError:
        parser.exit(1, "Could not inspect the LXD project. Check daemon health and access.\n")


if __name__ == "__main__":
    raise SystemExit(main())
