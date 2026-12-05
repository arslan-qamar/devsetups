#!/usr/bin/env python3
"""Reconcile a project and its dedicated VM using platform-owned settings."""

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import time
from urllib.parse import urlencode

from broker_github import Installation, api_request
from project_definition import render_definition, unique_fields

HERE = Path(__file__).resolve().parent
RUNNER_PROJECT = "ci-runners"
SETTINGS = Path("/etc/microcloud-runner-bootstrap/settings.json")


def command(argv, data=None, timeout=60):
    result = subprocess.run(argv, input=data, capture_output=True, timeout=timeout, check=False)
    if result.returncode:
        raise RuntimeError(f"{Path(argv[0]).name} {argv[1]} failed ({result.returncode})")
    return result.stdout


def lxc(*args, data=None, timeout=60):
    client = "/snap/bin/lxc" if Path("/snap/bin/lxc").exists() else "lxc"
    return command([client, *args], data, timeout)


def query(path, params=None, *, method="GET", payload=None):
    url = "platform:" + path
    if params:
        url += "?" + urlencode(params)
    args = ["query", "-X", method, url]
    if payload is not None:
        args.extend(["-d", json.dumps(payload)])
    reply = lxc(*args)
    return json.loads(reply) if reply else None


def guest(name, *args, data=None, timeout=60):
    return lxc("exec", f"platform:{name}", "--project", RUNNER_PROJECT, "--mode", "non-interactive",
               "--", *args, data=data, timeout=timeout)


def push(name, source, destination, mode):
    lxc("file", "push", "--project", RUNNER_PROJECT, "--mode", mode,
        str(source), f"platform:{name}{destination}")


def ensure_project(project):
    name = project["name"]
    settings = {
        "features.networks": "false", "features.images": "true",
        "features.profiles": "true", "features.storage.volumes": "true",
        **project["config"],
    }
    current = next((item for item in query("/1.0/projects", {"recursion": 1}) if item["name"] == name), None)
    if current is None:
        query("/1.0/projects", method="POST", payload={"name": name, "config": settings})
    elif any(current["config"].get(key) != value for key, value in settings.items()):
        raise RuntimeError("Existing application project differs from platform policy; review drift")
    profile = {
        "description": "Platform-owned restricted workload defaults",
        "config": {},
        "devices": {
            "root": {"type": "disk", "path": "/", "pool": project["pool"], "size": project["root_size"]},
            "eth0": {"type": "nic", "network": project["network"], "name": "eth0"},
        },
    }
    url = "/1.0/profiles/default"
    params = {"project": name}
    current = query(url, params)
    if not current["devices"] and not current["config"]:
        query(url, params, method="PUT", payload=profile)
    elif current["devices"] != profile["devices"] or current["config"]:
        raise RuntimeError("Existing default profile differs from platform policy; review drift")


def github_access(claim, settings):
    if "deployment_repository" in settings:
        return deployment_repository_access(claim, settings)
    org = settings["runner_organization"]
    group_id = settings["runner_group_id"]
    source = claim["source_repository"]
    if (not re.fullmatch(r"[A-Za-z0-9-]+", org) or not source.startswith(f"{org}/") or
            type(group_id) is not int or group_id < 1):
        raise RuntimeError("Child runner needs a workflow-restricted organization group in the application owner account")
    app = Installation(**settings["enrollment_app"])
    response = api_request(f"/app/installations/{app.installation_id}/access_tokens",
                           app.app_token(), {"permissions": {"organization_self_hosted_runners": "write"}})
    token = response["token"]
    endpoint = f"/orgs/{org}/actions"
    group_path = f"{endpoint}/runner-groups/{group_id}"
    group = api_request(group_path, token)
    allowed_workflow = f"{source}/.github/workflows/staging-microcloud.yml@refs/heads/main"
    if (group["visibility"] != "selected" or group.get("allows_public_repositories") is not False or
            group.get("restricted_to_workflows") is not True or group.get("selected_workflows") != [allowed_workflow]):
        raise RuntimeError("Child runner group must allow only the intended private staging workflow")
    repositories = api_request(group_path + "/repositories?per_page=2", token)
    if (repositories["total_count"] != 1 or repositories["repositories"][0]["full_name"] != source or
            str(repositories["repositories"][0]["id"]) != claim["repository_id"]):
        raise RuntimeError("Child runner group must be dedicated to the requesting repository")
    return token, endpoint, group_path + "/runners", org, group["name"]


def deployment_repository_access(claim, settings):
    target = settings["deployment_repository"]
    repository = target["repository"]
    same_repository = repository.casefold() == claim["source_repository"].casefold()
    if (not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repository) or
            not re.fullmatch(r"[1-9][0-9]*", target["repository_id"]) or
            not re.fullmatch(r"[1-9][0-9]*", target["owner_id"]) or
            claim["repository_id"] != target["source_repository_id"] or
            claim["source_repository"] != target["source_repository"] or
            (same_repository and (target.get("allow_source_repository") is not True or
                                  target["repository_id"] != claim["repository_id"]))):
        raise RuntimeError("No dedicated deployment repository is approved for this application")
    app = Installation(**settings["enrollment_app"])
    token = app.token(target["repository_id"], {"administration": "write"})
    endpoint = f"/repos/{repository}/actions"
    metadata = api_request(f"/repos/{repository}", token)
    if (str(metadata.get("id")) != target["repository_id"] or
            str((metadata.get("owner") or {}).get("id")) != target["owner_id"] or
            metadata.get("full_name") != repository or metadata.get("visibility") != "private" or
            metadata.get("archived") is not False or metadata.get("fork") is not False):
        raise RuntimeError("Deployment repository must be the approved private standalone repository")
    return token, endpoint, endpoint + "/runners", repository, ""


def wait_for(check, message, attempts=30, interval=4):
    for _ in range(attempts):
        if check():
            return
        time.sleep(interval)
    raise RuntimeError(message)


def ensure_vm(name, settings, repository_id):
    params = {"project": RUNNER_PROJECT}
    instances = query("/1.0/instances", params | {"recursion": 1})
    existing = next((item for item in instances if item["name"] == name), None)
    profile = settings["runner_profile"]
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", profile):
        raise ValueError("Invalid platform runner profile")
    runner_profile = query(f"/1.0/profiles/{profile}", params)
    network = settings["runner_network"]
    if (runner_profile["config"] != {"limits.cpu": "2", "limits.memory": "4GiB"} or
            set(runner_profile["devices"]) != {"root", "eth0"} or
            runner_profile["devices"]["eth0"].get("network") != network or
            runner_profile["devices"]["eth0"].get("security.port_isolation") != "true" or
            runner_profile["devices"]["root"].get("type") != "disk" or
            runner_profile["devices"]["root"].get("path") != "/" or
            runner_profile["devices"]["root"].get("source")):
        raise RuntimeError("Platform runner profile does not match the isolated VM policy")
    if existing is None:
        image = settings["runner_image_fingerprint"]
        if not re.fullmatch(r"[0-9a-f]{64}", image):
            raise ValueError("Expected a platform-approved image fingerprint")
        lxc("init", f"platform:{image}", f"platform:{name}", "--project", RUNNER_PROJECT,
            "--vm", "--profile", profile, "--config", "boot.mode=uefi-secureboot",
            "--config", f"user.microcloud.repository-id={repository_id}",
            timeout=180)
    elif (existing["type"] != "virtual-machine" or existing["profiles"] != [profile] or
          existing["config"].get("boot.mode") != "uefi-secureboot" or
          existing["config"].get("user.microcloud.repository-id") != repository_id or
          existing["config"].get("volatile.base_image") != settings["runner_image_fingerprint"] or
          existing["devices"]):
        raise RuntimeError("Existing child VM ownership, image, or devices do not match")
    if existing is None or existing["status"] == "Stopped":
        lxc("start", f"platform:{name}", "--project", RUNNER_PROJECT, timeout=90)
    elif existing["status"] != "Running":
        raise RuntimeError("Child VM is in an unexpected state")

    def agent_ready():
        try:
            guest(name, "/usr/bin/true", timeout=5)
            return True
        except (RuntimeError, subprocess.TimeoutExpired):
            return False

    wait_for(agent_ready, "Child VM agent did not become ready")


def grant_project_trust(name, vm, project):
    cert = guest(vm, "cat", "/home/microcloud-deploy/.config/microcloud/client.crt").decode()
    der = ssl.PEM_cert_to_DER_cert(cert)
    fingerprint = hashlib.sha256(der).hexdigest()
    existing = query("/1.0/certificates", {"recursion": 1})
    matches = [record for record in existing if record["name"] == name or record["fingerprint"] == fingerprint]
    if matches:
        if (len(matches) != 1 or matches[0]["name"] != name or matches[0]["fingerprint"] != fingerprint or
                not matches[0]["restricted"] or matches[0]["projects"] != [project]):
            raise RuntimeError("Existing child runner trust needs operator review")
        return
    query("/1.0/certificates", method="POST", payload={
        "name": name, "type": "client", "restricted": True, "projects": [project],
        "certificate": base64.b64encode(der).decode(),
    })


def reconcile(claim, settings):
    if claim.get("environment") != "microcloud-staging":
        raise ValueError("Only staging runner reconciliation is enabled")
    raw = base64.b64decode(claim["definition_base64"], validate=True)
    project, = render_definition(raw, claim["project_policy"], claim["definition_digest"])["microcloud_projects"]
    name = claim["runner_label"]
    if name != f"microcloud-{project['name']}" or not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", name):
        raise ValueError("Unexpected runner label")
    token, endpoint, runners_path, registration_target, group = github_access(claim, settings)
    if settings.get("isolation_verified") is not True:
        raise RuntimeError("Verify the platform runner network isolation before enrolling a child")
    query(f"/1.0/networks/{project['network']}", {"project": "default"})
    query(f"/1.0/projects/{RUNNER_PROJECT}")
    ensure_project(project)
    # Give the new registration a separate guest and key during cutover.
    direct_repository = (not group and registration_target == claim["source_repository"])
    guest_name = f"{name}-app" if direct_repository else name
    ensure_vm(guest_name, settings, claim["repository_id"])
    push(guest_name, HERE / "prepare-child.sh", "/root/prepare-child.sh", "0700")
    push(guest_name, Path(settings["lxd_server_certificate"]), "/root/microcloud-lxd-server.crt", "0600")
    guest(guest_name, "/root/prepare-child.sh", "prepare", timeout=420)
    grant_project_trust(guest_name, guest_name, project["name"])
    guest(guest_name, "/root/prepare-child.sh", "probe", settings["lxd_address"], project["name"],
          settings.get("lxd_probe_ip", ""), timeout=45)

    def matching_runner():
        records = api_request(runners_path + (f"?per_page=2&name={name}" if direct_repository else "?per_page=2"), token)
        matches = [runner for runner in records["runners"] if runner["name"] == name]
        if len(matches) > 1 or (not direct_repository and records["total_count"] > 1):
            raise RuntimeError("Found unexpected runners in the approved registration target")
        return matches[0] if matches else None

    existing = matching_runner()
    enrolled = guest(guest_name, "/root/prepare-child.sh", "registered").strip() == b"yes"
    if enrolled != bool(existing):
        raise RuntimeError("Local and GitHub registrations disagree; review stale runner state")
    if not enrolled:
        registration = api_request(endpoint + "/runners/registration-token", token, {})["token"]
        guest(guest_name, "/root/prepare-child.sh", "register", registration_target, group, name,
              data=(registration + "\n").encode(), timeout=120)
    guest(guest_name, "/root/prepare-child.sh", "start")
    wait_for(lambda: (runner := matching_runner()) and runner["status"] == "online" and
             {label["name"].lower() for label in runner["labels"]} >=
             {"self-hosted", "linux", "x64", name}, "GitHub child runner did not become online")


def main():
    envelope = base64.b64decode(os.environ["MICROCLOUD_BOOTSTRAP_CLAIM"], validate=True)
    if len(envelope) > 32768:
        raise ValueError("Bootstrap claim is too large")
    claim = json.loads(envelope, object_pairs_hook=unique_fields)
    with SETTINGS.open(encoding="utf-8") as file:
        settings = json.load(file, object_pairs_hook=unique_fields)
    reconcile(claim, settings)


if __name__ == "__main__":
    try:
        main()
    except FileNotFoundError as exc:
        raise SystemExit(f"Platform child runner setup is incomplete: {exc.filename}") from None
    except Exception as exc:
        raise SystemExit(str(exc) if isinstance(exc, RuntimeError) else "Child runner reconciliation failed closed.") from None
