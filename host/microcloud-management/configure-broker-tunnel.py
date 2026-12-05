#!/usr/bin/env python3
"""Publish the broker through Cloudflare using the provisioning user's cf login."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid

HERE = Path(__file__).resolve().parent
NAME = "mc-bootstrap"
ZONE = "lannylabs.com"
HOSTNAME = f"{NAME}.{ZONE}"
ORIGIN = "http://127.0.0.1:8080"
INGRESS = [{"hostname": HOSTNAME, "path": "^/v1/", "service": ORIGIN}, {"service": "http_status:404"}]
DOPPLER_PROJECT = "mc-creds"
DOPPLER_CONFIG = "stg"


def cf(*args, account=None):
    env = {name: value for name, value in os.environ.items() if name not in {
        "CLOUDFLARE_API_TOKEN", "CLOUDFLARE_API_KEY", "CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_ZONE_ID",
        "CLOUDFLARE_API_BASE_URL", "CLOUDFLARE_API_HEADERS",
    }}
    if account:
        env["CLOUDFLARE_ACCOUNT_ID"] = account
    # cf can load an API token from a project-local .env file.
    with tempfile.TemporaryDirectory(prefix="mc-cf-") as directory:
        result = subprocess.run(["cf", *args], cwd=directory, env=env,
                                capture_output=True, text=True, timeout=60)
    if result.returncode:
        operation = " ".join(args[:2])
        raise ValueError(f"Cloudflare CLI failed during {operation}. Check the host login and account permissions.")
    if args == ("auth", "whoami"):
        return None
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise ValueError("Cloudflare CLI returned unexpected output. Check the installed cf version.") from None


def only_match(items, name):
    matches = [item for item in items if item.get("name") == name]
    if len(matches) > 1:
        raise ValueError(f"Multiple Cloudflare resources match {name}. Resolve the conflict before retrying.")
    return matches[0] if matches else None


def verify_dns(record, expected):
    if record and any(record.get(field) != value for field, value in expected.items()):
        raise ValueError(f"Existing DNS record for {HOSTNAME} conflicts with the broker tunnel.")


def configure(install):
    cf("auth", "whoami")
    zone = only_match(cf("zones", "list", "--name", ZONE), ZONE)
    if not zone or zone.get("status") != "active":
        raise ValueError(f"The signed-in Cloudflare account must have an active {ZONE} zone.")
    zone_id = zone["id"]
    account = zone["account"]["id"]
    if not all(re.fullmatch(r"[0-9a-f]{32}", value) for value in (zone_id, account)):
        raise ValueError("Cloudflare returned invalid account or zone IDs.")

    def dns_record():
        return only_match(cf("dns", "records", "list", "--zone", zone_id, "--name", HOSTNAME), HOSTNAME)

    tunnel = only_match(cf("tunnels", "list", "--name", NAME, "--tun-types", "cfd_tunnel",
                           "--is-deleted", "false", account=account), NAME)
    record = dns_record()
    if tunnel is None:
        if record:
            raise ValueError(f"Existing DNS for {HOSTNAME} has no matching {NAME} tunnel.")
        tunnel = cf("tunnels", "create", "--name", NAME, "--config-source", "cloudflare", account=account)
    tunnel_id = str(uuid.UUID(tunnel["id"]))
    if tunnel.get("config_src") != "cloudflare":
        raise ValueError(f"The {NAME} tunnel must be remotely managed.")

    expected = {"type": "CNAME", "name": HOSTNAME, "content": f"{tunnel_id}.cfargotunnel.com", "proxied": True}
    verify_dns(record, expected)
    config = cf("tunnels", "config", "get", tunnel_id, account=account).get("config") or {}
    rules = config.get("ingress") or []
    normalized = [{k: v for k, v in rule.items() if v not in (None, "", {})} for rule in rules]
    if normalized and normalized not in (INGRESS, [INGRESS[-1]]):
        raise ValueError(f"The {NAME} tunnel already has different ingress rules.")
    token = cf("tunnels", "token", "get", tunnel_id, account=account)
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_+/=-]{20,4096}", token):
        raise ValueError("Cloudflare returned an invalid connector token.")
    install(token)

    record = dns_record()
    verify_dns(record, expected)
    if normalized != INGRESS:
        cf("tunnels", "config", "update", tunnel_id, "--tunnel-config-ingress", json.dumps(INGRESS), account=account)
    if record is None:
        cf("dns", "records", "create", "--zone", zone_id, "--body", json.dumps(expected))


class RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def verify_endpoint():
    opener = build_opener(RejectRedirects())
    request = Request(f"https://{HOSTNAME}/v1/requests", method="POST", data=b"{}",
                      headers={"Content-Type": "application/json"})
    for attempt in range(6):
        try:
            with opener.open(request, timeout=5):
                raise ValueError("The public broker returned success without an identity token.")
        except HTTPError as response:
            with response:
                if response.code == 401:
                    try:
                        if json.loads(response.read(4096)) == {"error": "Bearer token required"}:
                            return
                    except ValueError:
                        pass
        except (URLError, TimeoutError):
            pass
        if attempt < 5:
            time.sleep(5)
    raise ValueError(f"Tunnel and DNS are configured, but https://{HOSTNAME} did not return the expected broker response.")


@contextmanager
def management_ssh_environment(key):
    if key is None:
        yield os.environ
        return
    if not key.is_file():
        raise ValueError(f"Management VM SSH private key missing: {key}")
    probe = subprocess.run(["ssh-keygen", "-y", "-P", "", "-f", str(key)],
                           capture_output=True, text=True)
    if probe.returncode == 0:
        yield os.environ
        return
    if "incorrect passphrase" not in probe.stderr.lower():
        raise ValueError(f"Cannot read the management VM SSH key: {key}")
    with tempfile.TemporaryDirectory(prefix="mc-ssh-") as directory:
        socket = Path(directory) / "agent"
        env = {**os.environ, "SSH_AUTH_SOCK": str(socket), "SSH_ASKPASS_REQUIRE": "never"}
        with subprocess.Popen(["ssh-agent", "-D", "-a", str(socket)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as agent:
            try:
                deadline = time.monotonic() + 5
                while not socket.is_socket():
                    if agent.poll() is not None or time.monotonic() >= deadline:
                        raise ValueError("Could not start the temporary management VM SSH agent.")
                    time.sleep(0.05)
                print("Unlock the management VM SSH key in this terminal before setup continues.", flush=True)
                if subprocess.run(["ssh-add", str(key)], env=env).returncode:
                    raise ValueError("Could not unlock the management VM SSH key. Setup stopped before Cloudflare changes.")
                yield env
            finally:
                if agent.poll() is None:
                    agent.terminate()
                    try:
                        agent.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        agent.kill()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory", type=Path, default=HERE / "inventory.ini")
    parser.add_argument("--private-key", type=Path)
    parser.add_argument("--setup-broker", action="store_true",
                        help="Install the broker first using a reviewed policy and the staging Doppler credentials")
    parser.add_argument("--register-runner-only", action="store_true",
                        help="Register the management runner without changing the broker or Cloudflare")
    args = parser.parse_args()
    if not args.register_runner_only and not shutil.which("cf"):
        parser.error("Cloudflare CLI (cf) must already be installed on the host.")
    if not args.inventory.is_file():
        parser.error("Management VM inventory is missing.")

    key = args.private_key
    if key is None and args.inventory.resolve() == (HERE / "inventory.ini").resolve():
        key = Path.home() / ".ssh" / "microcloud-management"
    if key:
        key = key.expanduser().resolve()
    command = ["ansible-playbook", "-i", str(args.inventory), str(HERE / "broker-tunnel.yml")]
    ssh_variables = {
        "ansible_ssh_args": "-C -o ControlMaster=no -o ControlPath=none",
        "ansible_ssh_extra_args": "-o BatchMode=yes -o ConnectTimeout=5 -o ConnectionAttempts=1",
    }
    if key:
        ssh_variables["ansible_ssh_private_key_file"] = str(key)

    def install(token):
        with tempfile.NamedTemporaryFile(mode="w", prefix="mc-tunnel-", suffix=".json") as variables:
            json.dump({**ssh_variables, "broker_tunnel_token": token}, variables)
            variables.flush()
            subprocess.run([*command, "--skip-tags", "preflight", "-e", f"@{variables.name}"],
                           env=ssh_env, check=True)

    try:
        if args.register_runner_only:
            if not shutil.which("gh"):
                raise ValueError("The host needs an authenticated GitHub CLI to register the management runner.")
            runner_variables = {
                **ssh_variables,
                "microcloud_bootstrap_repository": "https://github.com/arslan-qamar/microcloud-wf",
                "microcloud_bootstrap_repository_id": 1484146204,
            }
            with management_ssh_environment(key) as ssh_env:
                subprocess.run(["ansible-playbook", "-i", str(args.inventory),
                                str(HERE / "bootstrap-runner.yml"), "-e", json.dumps(runner_variables)],
                               env=ssh_env, check=True)
            return
        with broker_setup_inputs(args.setup_broker) as broker_inputs, management_ssh_environment(key) as ssh_env:
            if broker_inputs:
                subprocess.run(["ansible-playbook", "-i", str(args.inventory),
                                str(HERE / "broker-service.yml"), "-e",
                                json.dumps({**ssh_variables, **broker_inputs})],
                               env=ssh_env, check=True)
            subprocess.run([*command, "--tags", "preflight", "-e", json.dumps(ssh_variables)],
                           env=ssh_env, check=True, timeout=25)
            configure(install)
        verify_endpoint()
    except (ValueError, KeyError, TypeError, AttributeError, OSError, subprocess.SubprocessError) as exc:
        message = str(exc) if isinstance(exc, ValueError) else "Tunnel setup failed. Check the preceding setup output."
        parser.exit(1, f"{message}\n")
    print(f"https://{HOSTNAME} is reachable and requires a broker identity token.")


def doppler_secret(name):
    result = subprocess.run(
        ["doppler", "secrets", "get", name, "--plain",
         "--project", DOPPLER_PROJECT, "--config", DOPPLER_CONFIG],
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode or not result.stdout.strip():
        raise ValueError(f"Could not read {name} from Doppler {DOPPLER_PROJECT}/{DOPPLER_CONFIG}. "
                         "Check the host login and secret access.")
    return result.stdout.strip()


def doppler_app(role, filename):
    prefix = f"MICROCLOUD_{role}"
    app_id = doppler_secret(f"{prefix}_APP_ID")
    installation_id = doppler_secret(f"{prefix}_INSTALLATION_ID")
    private_key = doppler_secret(f"{prefix}_PRIVATE_KEY")
    if not all(re.fullmatch(r"[1-9][0-9]*", value) for value in (app_id, installation_id)):
        raise ValueError(f"Doppler App and installation IDs must be numeric for {role}.")
    if not private_key.startswith(("-----BEGIN RSA PRIVATE KEY-----", "-----BEGIN PRIVATE KEY-----")):
        raise ValueError(f"Doppler private key must be a PEM for {role}.")
    return {
        "app_id": app_id,
        "installation_id": int(installation_id),
        "key_path": f"/run/credentials/microcloud-bootstrap.service/{filename}",
    }, private_key + "\n"


def reviewed_broker_config(path):
    try:
        config = json.loads(path.read_text())
        sources = config.get("sources", [])
        enrollment = config.get("enrollment")
        if (not isinstance(sources, list) or bool(sources) == bool(enrollment) or
                config["database"] != "/var/lib/microcloud-bootstrap/requests.sqlite3" or
                not config["audience"] or config["audience"].endswith(".invalid")):
            raise ValueError()
        if enrollment and (
            not re.fullmatch(r"[1-9][0-9]*", enrollment["owner_id"]) or
            not re.fullmatch(r"[0-9a-f]{40}", enrollment["reusable_sha"])
        ):
            raise ValueError()
        for entry in [config["platform"], *sources]:
            workflow = entry["workflow"]
            revisions = workflow["workflow_shas"]
            if (not isinstance(revisions, list) or not revisions or
                    any(not re.fullmatch(r"[0-9a-f]{40}", sha) for sha in revisions) or
                    any(not re.fullmatch(r"[1-9][0-9]*", workflow[field])
                        for field in ("repository_id", "repository_owner_id"))):
                raise ValueError()
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ValueError("Provide a reviewed broker config with repository IDs, approved workflow "
                         "revisions and the example database path.") from None
    return config


@contextmanager
def broker_setup_inputs(enabled):
    if not enabled:
        yield {}
        return
    if not shutil.which("doppler"):
        raise ValueError("The host needs the Doppler CLI and access to mc-creds/stg.")
    default = Path.home() / ".config" / "microcloud-bootstrap" / "config.json"
    path = Path(input(f"Reviewed broker JSON configuration [{default}]: ").strip() or default).expanduser().resolve()
    if not path.is_file():
        raise ValueError(f"Reviewed broker JSON configuration is missing: {path}")
    config = reviewed_broker_config(path)
    dispatch, dispatch_key = doppler_app("PLATFORM_DISPATCH", "dispatch-app.pem")
    source, source_key = doppler_app("SOURCE_READ", "source-read-app.pem")
    config["platform"]["installation"] = dispatch
    if "enrollment" in config:
        config["source_installation"] = source
    else:
        for entry in config["sources"]:
            entry["installation"] = source

    with tempfile.TemporaryDirectory(prefix="mc-broker-") as directory:
        inputs = {}
        for variable, filename, content in (
            ("broker_config_source", "config.json", json.dumps(config)),
            ("broker_dispatch_key_source", "dispatch-app.pem", dispatch_key),
            ("broker_source_read_key_source", "source-read-app.pem", source_key),
        ):
            destination = Path(directory) / filename
            fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                file.write(content)
            inputs[variable] = str(destination)
        yield inputs


if __name__ == "__main__":
    main()
