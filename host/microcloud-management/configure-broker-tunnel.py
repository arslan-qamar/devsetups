#!/usr/bin/env python3
"""Publish the broker through Cloudflare using the provisioning user's cf login."""

import argparse
import base64
from contextlib import contextmanager
import json
from ipaddress import IPv4Address
import os
from pathlib import Path
import re
import shutil
import ssl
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


def connector_token(tunnel_id, account):
    token = cf("tunnels", "token", "get", tunnel_id, account=account)
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_+/=-]{20,4096}", token):
        raise ValueError("Cloudflare returned an invalid connector token.")
    return token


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
        tunnel = cf("tunnels", "create", "--name", NAME, "--config-src", "cloudflare", account=account)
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
    install(connector_token(tunnel_id, account))

    record = dns_record()
    verify_dns(record, expected)
    if normalized != INGRESS:
        cf("tunnels", "config", "update", tunnel_id,
           "--body", json.dumps({"config": {"ingress": INGRESS}}), account=account)
    if record is None:
        cf("dns", "records", "create", "--zone", zone_id, "--body", json.dumps(expected))


class RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def verify_endpoint():
    opener = build_opener(RejectRedirects())
    request = Request(f"https://{HOSTNAME}/v1/lxd/enroll", method="POST", data=b"{}",
                      headers={"Content-Type": "application/json",
                               "User-Agent": "MicroCloud-Bootstrap/1.0"})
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


def configure_lxd_gateway(config, install):
    hostname = f"mc-lxd.{ZONE}"
    path = "/v1/lxd"
    if config["gateway"] != f"wss://{hostname}{path}":
        raise ValueError(f"Direct LXD setup expects wss://{hostname}{path}.")
    zone = only_match(cf("zones", "list", "--name", ZONE), ZONE)
    if not zone or zone["status"] != "active":
        raise ValueError(f"The signed-in account needs an active {ZONE} zone.")
    account = zone["account"]["id"]
    tunnel = only_match(cf("tunnels", "list", "--name", "mc-lxd", "--is-deleted", "false",
                           account=account), "mc-lxd")
    record = only_match(cf("dns", "records", "list", "--zone", zone["id"], "--name", hostname), hostname)
    if not tunnel or tunnel["config_src"] != "cloudflare" or not record:
        raise ValueError("The dedicated mc-lxd tunnel and DNS record must exist.")
    tunnel_id = str(uuid.UUID(tunnel["id"]))
    verify_dns(record, {"type": "CNAME", "content": f"{tunnel_id}.cfargotunnel.com", "proxied": True})
    ingress = [{"hostname": hostname, "path": "^/v1/lxd$", "service": "http://127.0.0.1:8081"},
               {"service": "http_status:404"}]
    legacy = [{"hostname": hostname, "service": f"tcp://{config['address']}:8443"}, ingress[-1]]
    previous = cf("tunnels", "config", "get", tunnel_id, account=account)["config"]
    current = [{k: v for k, v in rule.items() if v not in (None, "", {})}
               for rule in previous.get("ingress", [])]
    if current not in (legacy, ingress):
        raise ValueError("The shared LXD tunnel has unexpected ingress. Review it before cutover.")
    domain = hostname + path
    application_name = "MicroCloud LXD broker sessions"
    applications = cf("zero-trust", "access", "applications", "list", "--domain", domain, "--exact",
                      account=account)
    existing = [app for app in applications if app.get("domain") == domain]
    if existing and (len(existing) != 1 or existing[0].get("name") != application_name):
        raise ValueError("Unexpected Cloudflare Access application on the LXD gateway path.")

    def update(configuration):
        cf("tunnels", "config", "update", tunnel_id,
           "--body", json.dumps({"config": configuration}), account=account)

    install(connector_token(tunnel_id, account))
    restore_ingress = current != ingress
    created_application = None
    try:
        if restore_ingress:
            # Restrict ingress before enabling bypass on the exact WebSocket path.
            update({**previous, "ingress": ingress})
        if not existing:
            created_application = cf("zero-trust", "access", "applications", "create", "--body", json.dumps({
                "type": "self_hosted", "name": application_name, "domain": domain, "app_launcher_visible": False,
                "policies": [{"name": "Authenticate at the MicroCloud gateway", "decision": "bypass",
                              "include": [{"everyone": {}}]}],
            }), account=account)["id"]
        verify_lxd_gateway(domain)
    except (Exception, KeyboardInterrupt) as exc:
        rollback_errors = []
        if created_application:
            try:
                cf("zero-trust", "access", "applications", "delete", created_application, "--force", account=account)
            except Exception as rollback_error:
                rollback_errors.append(f"Access application {created_application}: {rollback_error}")
        if restore_ingress:
            try:
                update(previous)
            except Exception as rollback_error:
                rollback_errors.append(f"tunnel {tunnel_id}: {rollback_error}")
        if rollback_errors:
            raise ValueError(f"LXD gateway cutover failed ({exc}). Rollback failed for "
                             + ", ".join(rollback_errors)) from exc
        raise


def verify_lxd_gateway(domain):
    opener = build_opener(RejectRedirects())
    request = Request(f"https://{domain}", headers={"User-Agent": "MicroCloud-Bootstrap/1.0"})
    observed = "no response"
    for attempt in range(6):
        try:
            with opener.open(request, timeout=5):
                raise ValueError("LXD gateway accepted a request without a session.")
        except HTTPError as response:
            with response:
                observed = f"HTTP {response.code}"
                if response.code == 401 and response.read(256) == b"LXD session required\n":
                    return
        except (URLError, TimeoutError):
            observed = "connection failed or timed out"
        if attempt < 5:
            time.sleep(5)
    raise ValueError(f"The LXD gateway did not return the expected unauthenticated HTTP 401 (last probe: {observed}).")


@contextmanager
def management_ssh_environment(key):
    # The bootstrap wrapper may select classic sudo for local playbooks.
    # Remote playbooks must use the guest's sudo or its inventory override.
    env = os.environ.copy()
    for name in ("ANSIBLE_SUDO_EXE", "ANSIBLE_BECOME_EXE"):
        if env.get(name) == "/usr/bin/sudo.ws":
            del env[name]
    if key is None:
        yield env
        return
    if not key.is_file():
        raise ValueError(f"Management VM SSH private key missing: {key}")
    probe = subprocess.run(["ssh-keygen", "-y", "-P", "", "-f", str(key)],
                           capture_output=True, text=True)
    if probe.returncode == 0:
        yield env
        return
    if "incorrect passphrase" not in probe.stderr.lower():
        raise ValueError(f"Cannot read the management VM SSH key: {key}")
    with tempfile.TemporaryDirectory(prefix="mc-ssh-") as directory:
        socket = Path(directory) / "agent"
        env.update(SSH_AUTH_SOCK=str(socket), SSH_ASKPASS_REQUIRE="never")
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
    parser.add_argument("--lxd-address", type=IPv4Address, help="Use the LXD address already saved during bootstrap")
    parser.add_argument("--setup-broker", action="store_true",
                        help="Install the broker first using a reviewed policy and the staging Doppler credentials")
    parser.add_argument("--broker-only", action="store_true", help="Install and verify the broker without changing tunnels")
    parser.add_argument("--reusable-workflow-tag", help="Switch the reviewed policy to this published workflow tag")
    parser.add_argument("--reusable-workflow-revision", help="Approved GitHub revision for the selected tag")
    args = parser.parse_args()
    if bool(args.reusable_workflow_tag) != bool(args.reusable_workflow_revision):
        parser.error("Supply the reusable workflow tag and its approved revision together.")
    if args.reusable_workflow_tag and not (args.setup_broker or args.broker_only):
        parser.error("A reusable workflow update requires broker installation.")
    if not args.broker_only and not shutil.which("cf"):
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

    def install(token, *, gateway=False):
        with tempfile.NamedTemporaryFile(mode="w", prefix="mc-tunnel-", suffix=".json") as variables:
            json.dump({**ssh_variables, "broker_tunnel_token": token, "lxd_gateway_connector": gateway}, variables)
            variables.flush()
            subprocess.run([*command, "--skip-tags", "preflight", "-e", f"@{variables.name}"],
                           env=ssh_env, check=True)

    try:
        workflow_pin = (args.reusable_workflow_tag, args.reusable_workflow_revision) if args.reusable_workflow_tag else None
        with (broker_setup_inputs(args.setup_broker or args.broker_only, args.lxd_address, workflow_pin) as broker_inputs,
              management_ssh_environment(key) as ssh_env):
            direct_lxd = None
            if broker_inputs:
                subprocess.run(["ansible-playbook", "-i", str(args.inventory),
                                str(HERE / "broker-service.yml"), "-e",
                                json.dumps({**ssh_variables, **broker_inputs})],
                               env=ssh_env, check=True)
                direct_lxd = json.loads(Path(broker_inputs["broker_config_source"]).read_text())["direct_lxd"]
            subprocess.run([*command, "--tags", "preflight", "-e", json.dumps(ssh_variables)],
                           env=ssh_env, check=True, timeout=25)
            if direct_lxd:
                subprocess.run([*command, "--tags", "gateway-preflight", "-e", json.dumps(ssh_variables)],
                               env=ssh_env, check=True, timeout=25)
            if args.broker_only:
                verify_endpoint()
                print(f"Broker updated and verified at https://{HOSTNAME}.")
                return
            configure(install)
            verify_endpoint()
            if direct_lxd:
                configure_lxd_gateway(direct_lxd, lambda token: install(token, gateway=True))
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


def local_lxd_request(path, payload=None):
    command = ["curl", "--fail-with-body", "--silent", "--show-error", "--max-time", "10",
               "--unix-socket", "/var/snap/lxd/common/lxd/unix.socket", f"http://localhost{path}"]
    if payload is not None:
        command += ["--header", "Content-Type: application/json", "--data-binary", "@-"]
    response = subprocess.run(command, input=json.dumps(payload) if payload is not None else None,
                              capture_output=True, text=True)
    if response.returncode:
        error = json.loads(response.stdout).get("error") if response.stdout else response.stderr.strip()
        raise ValueError(f"Local LXD request failed for {path}: {error}")
    return json.loads(response.stdout)["metadata"]


def prepare_local_broker_credentials(credentials):
    environment = local_lxd_request("/1.0")["environment"]
    if not environment["server_clustered"]:
        raise ValueError("Initialize local MicroCloud before creating broker credentials.")
    certificate = environment["certificate"]
    if not certificate.startswith("-----BEGIN CERTIFICATE-----"):
        raise ValueError("The local LXD API did not provide its server certificate.")
    credentials.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if credentials.exists() or credentials.is_symlink():
        raise ValueError(f"Review the existing credential directory at {credentials}.")
    with tempfile.TemporaryDirectory(dir=credentials.parent) as temporary:
        staging = Path(temporary) / "lxd"
        staging.mkdir(mode=0o700)
        subprocess.run(["openssl", "req", "-new", "-x509", "-newkey", "ec",
                        "-pkeyopt", "ec_paramgen_curve:P-256", "-noenc", "-days", "365",
                        "-subj", "/CN=microcloud-bootstrap-broker",
                        "-addext", "extendedKeyUsage=clientAuth",
                        "-keyout", str(staging / "lxd-admin.key"),
                        "-out", str(staging / "lxd-admin.crt")], check=True, capture_output=True)
        (staging / "lxd-server.crt").write_text(certificate + "\n")
        (staging / "lxd-session.key").write_bytes(os.urandom(32))
        for path in staging.iterdir():
            path.chmod(0o600)
        client_certificate = ssl.PEM_cert_to_DER_cert((staging / "lxd-admin.crt").read_text())
        local_lxd_request("/1.0/certificates", {
            "name": "microcloud-bootstrap-broker", "type": "client", "restricted": False,
            "certificate": base64.b64encode(client_certificate).decode("ascii"),
        })
        staging.rename(credentials)
    print(f"Created LXD broker credentials in {credentials}.")


def github_api(endpoint):
    result = subprocess.run(["gh", "api", "--hostname", "github.com", endpoint],
                            capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise ValueError(f"GitHub lookup failed for {endpoint}. Check gh auth status and repository access.")
    return json.loads(result.stdout)


def lxd_certificate_name(certificate, address):
    names = subprocess.check_output(
        ["openssl", "x509", "-in", str(certificate), "-noout", "-ext", "subjectAltName"], text=True,
    )
    dns_names = set(re.findall(r"DNS:([^,\s*]+)(?=,|\s|$)", names))
    if len(dns_names) == 1:
        return dns_names.pop()
    ip_addresses = re.findall(r"IP Address:([^,\s]+)", names)
    if address in ip_addresses:
        return address
    raise ValueError(f"Cannot choose a unique TLS name from {certificate}. "
                     "Use a reviewed broker policy with a name from the certificate.")


def generate_broker_config(path, source, lxd_address=None):
    if not shutil.which("gh"):
        raise ValueError("The host needs an authenticated GitHub CLI to generate the broker policy.")
    sample = HERE.parent / "microcloud-bootstrap" / "broker-config.example.json"
    config = json.loads(sample.read_text())
    enrollment = config["enrollment"]
    repo, reusable_path, tag_name = reusable_workflow_parts(enrollment["reusable_workflow"])
    endpoint = f"repos/{repo}"
    identity = github_api(endpoint)
    if (str(identity["id"]) != "1484146204" or str(identity["owner"]["id"]) != enrollment["owner_id"] or
            identity["visibility"] != "private"):
        raise ValueError("GitHub repository identity or visibility differs from the sample policy.")
    tag_revision = github_api(f"{endpoint}/git/ref/tags/{tag_name}")["object"]["sha"]
    tag_commit = github_api(f"{endpoint}/commits/{tag_name}")["sha"]
    if github_api(f"{endpoint}/contents/{reusable_path}?ref={tag_commit}").get("type") != "file":
        raise ValueError("The tagged LXD workflow is missing.")
    # Actions reports the annotated tag object as the revision for this tagged call.
    enrollment["reusable_sha"] = tag_revision
    config["source_installation"] = source
    config["direct_lxd"]["address"] = (
        str(lxd_address) if lxd_address is not None else input("LXD address reachable from the management VM: ").strip()
    )
    config["direct_lxd"]["server_name"] = lxd_certificate_name(
        path.parent / "lxd" / "lxd-server.crt", config["direct_lxd"]["address"],
    )
    validate_broker_config(config)
    print(f"Verified private platform repository {repo} ({identity['id']}).")
    print(f"Reusable tag {tag_name} resolves to commit {tag_commit}.")
    rendered = json.dumps(config, indent=2) + "\n"
    print(rendered)
    if input(f"Approve this broker policy and save it to {path}? [y/N]: ").strip().lower() not in {"y", "yes"}:
        raise ValueError("Broker policy approval cancelled.")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as file:
        file.write(rendered)


def reusable_workflow_parts(ref):
    match = re.fullmatch(r"(arslan-qamar/microcloud-wf)/([.]github/workflows/deploy-lxd[.]yml)@refs/tags/([A-Za-z0-9_.-]+)", ref)
    if not match:
        raise ValueError("Broker enrollment must pin a tagged deploy-lxd.yml workflow in microcloud-wf.")
    return match.groups()


def validate_broker_config(config):
    enrollment = config["enrollment"]
    direct = config["direct_lxd"]
    if "project_aliases" in enrollment:
        raise ValueError("Remove project_aliases before reinstalling. Projects now use repo-<repository-id>-staging.")
    reusable_workflow_parts(enrollment["reusable_workflow"])
    sample = HERE.parent / "microcloud-bootstrap" / "broker-config.example.json"
    expected_fields = json.loads(sample.read_text())["enrollment"].keys()
    if (enrollment.keys() - {"caller_workflow"} != expected_fields or
            not re.fullmatch(r"[1-9][0-9]*", enrollment["owner_id"]) or
            not re.fullmatch(r"[0-9a-f]{40}", enrollment["reusable_sha"]) or
            enrollment["environment"] != "microcloud-staging" or enrollment["ref"] != "refs/heads/main" or
            not enrollment["job_environment"] or not config["audience"] or config["audience"].endswith(".invalid") or
            direct["gateway"] != f"wss://mc-lxd.{ZONE}/v1/lxd" or
            not direct["address"] or not direct["server_name"] or
            ("repository_id" in direct and not re.fullmatch(r"[1-9][0-9]{0,19}", direct["repository_id"]))):
        raise ValueError("Provide a reviewed direct LXD broker policy with a workflow pin and LXD endpoint.")


def reviewed_broker_config(path):
    try:
        config = json.loads(path.read_text())
        direct = config["direct_lxd"]
        enrollment = config["enrollment"]
        # The previous installer stored the active direct workflow separately
        # from the retired dispatch workflow. Preserve only the active pin.
        if "workflow" in direct and "enrollment" in direct:
            raise ValueError("Conflicting direct LXD workflow overrides.")
        if "workflow" in direct:
            workflow = direct.pop("workflow")
            if set(workflow) != {"reusable_workflow", "reusable_sha", "job_environment"}:
                raise ValueError("Unexpected direct LXD workflow override fields.")
            enrollment.update(workflow)
        if "enrollment" in direct:
            if "repository_id" not in direct:
                raise ValueError("The alternate enrollment must pin a repository ID.")
            config["enrollment"] = direct.pop("enrollment")
        validate_broker_config(config)
        config["enrollment"].pop("caller_workflow", None)
        return {key: config[key] for key in ("audience", "enrollment", "direct_lxd", "source_installation")}
    except (KeyError, TypeError, AttributeError, OSError) as exc:
        raise ValueError("Provide a reviewed direct LXD broker policy with a workflow pin and LXD endpoint.") from exc


def repair_reusable_pin(path, config):
    enrollment = config["enrollment"]
    ref = "arslan-qamar/microcloud-wf/.github/workflows/deploy-lxd.yml@refs/tags/microcloud-lxd-v1"
    commit = "89c190ce574747ea9671caf28d54db56bfe36fe3"
    revision = "1883ad44b2b15a5e32c20e9b742e7ab059c5ce4e"
    if (enrollment["reusable_workflow"], enrollment["reusable_sha"]) != (ref, commit):
        return
    saved = json.loads(path.read_text())
    direct = saved["direct_lxd"]
    saved_pin = direct.get("enrollment", direct.get("workflow", saved["enrollment"]))
    print(f"GitHub Actions reports reusable workflow revision {revision} for {ref}.")
    if input(f"Replace the resolved commit pin in {path} with this revision? [y/N]: ").strip().lower() not in {"y", "yes"}:
        raise ValueError("Broker policy revision update cancelled.")
    saved_pin["reusable_sha"] = revision
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(json.dumps(saved, indent=2) + "\n")
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    enrollment["reusable_sha"] = revision


def update_reusable_workflow(config, tag, revision):
    enrollment = config["enrollment"]
    repository, workflow, _ = reusable_workflow_parts(enrollment["reusable_workflow"])
    ref = f"{repository}/{workflow}@refs/tags/{tag}"
    reusable_workflow_parts(ref)
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Expected a full approved reusable workflow revision.")
    endpoint = f"repos/{repository}"
    if github_api(f"{endpoint}/git/ref/tags/{tag}")["object"]["sha"] != revision:
        raise ValueError("The published reusable tag does not match the approved revision.")
    commit = github_api(f"{endpoint}/commits/{tag}")["sha"]
    if github_api(f"{endpoint}/contents/{workflow}?ref={commit}").get("type") != "file":
        raise ValueError("The approved revision does not contain the reusable workflow.")
    enrollment.update(reusable_workflow=ref, reusable_sha=revision)


@contextmanager
def broker_setup_inputs(enabled, lxd_address=None, workflow_pin=None):
    if not enabled:
        yield {}
        return
    if not shutil.which("doppler"):
        raise ValueError("The host needs the Doppler CLI and access to mc-creds/stg.")
    default = Path.home() / ".config" / "microcloud-bootstrap" / "config.json"
    path = Path(input(f"Reviewed broker JSON configuration [{default}]: ").strip() or default).expanduser().resolve()
    credentials = path.parent / "lxd"
    required = ("lxd-admin.crt", "lxd-admin.key", "lxd-server.crt", "lxd-session.key")
    if not credentials.exists():
        answer = input("Create broker credentials and grant the broker admin access to local LXD? [y/N]: ")
        if answer.strip().lower() in {"y", "yes"}:
            prepare_local_broker_credentials(credentials)
    if any(not (credentials / name).is_file() for name in required):
        raise ValueError(f"Direct LXD requires the platform credentials in {credentials}.")
    if (credentials / "lxd-session.key").stat().st_size != 32:
        raise ValueError("The LXD session signing key must be 32 bytes.")
    app_id = doppler_secret("MICROCLOUD_SOURCE_READ_APP_ID")
    if not re.fullmatch(r"[1-9][0-9]*", app_id):
        raise ValueError("The Source Read App ID in Doppler must be numeric.")
    source = {"app_id": app_id, "key_path": "/run/credentials/microcloud-bootstrap.service/source-read-app.pem"}
    if not path.is_file():
        generate_broker_config(path, source, lxd_address)
    config = reviewed_broker_config(path)
    if lxd_address is not None and config["direct_lxd"]["address"] != str(lxd_address):
        raise ValueError(f"Reviewed broker policy {path} uses a different LXD address. "
                         f"Review the policy against the saved platform address {lxd_address}.")
    if workflow_pin:
        update_reusable_workflow(config, *workflow_pin)
    else:
        repair_reusable_pin(path, config)
    config["source_installation"] = source

    with tempfile.TemporaryDirectory(prefix="mc-broker-") as directory:
        destination = Path(directory) / "config.json"
        fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(config, file)
        yield {"broker_config_source": str(destination), "broker_direct_lxd_credentials": str(credentials)}
        if workflow_pin:
            with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(json.dumps(config, indent=2) + "\n")
            try:
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
