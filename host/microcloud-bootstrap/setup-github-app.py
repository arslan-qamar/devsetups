#!/usr/bin/env python3
"""Register or verify a private GitHub App used by the MicroCloud broker."""

import argparse
import base64
from http.server import BaseHTTPRequestHandler, HTTPServer
import html
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import time
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROLES = {
    "source-read": ("MicroCloud Source Read", {"contents": "read", "actions": "read"}),
    "platform-dispatch": ("MicroCloud Platform Dispatch", {"contents": "read", "actions": "write"}),
    "deployment-runner": ("MicroCloud Deployment Runner", {"administration": "write"}),
}
HOMEPAGE = "https://github.com/arslan-qamar/devsetups"
LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")
SLUG = re.compile(r"[A-Za-z0-9-]+")
DOPPLER_PROJECT = "mc-creds"
ENVIRONMENTS = ("stg", "prd")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def github(path, *, token=None, post=False, body=None):
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2026-03-10"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        headers["Content-Type"] = "application/json"
    data = json.dumps(body).encode() if body is not None else None
    request = Request("https://api.github.com" + path, data=data, headers=headers, method="POST" if post else "GET")
    with build_opener(NoRedirect()).open(request, timeout=20) as response:
        return json.load(response)


def save_app(output, app, owner, name):
    slug, pem = app["slug"], app["pem"]
    if (app["owner"]["login"].casefold() != owner.casefold() or app["name"] != name or
            not SLUG.fullmatch(slug) or
            not pem.startswith(("-----BEGIN RSA PRIVATE KEY-----", "-----BEGIN PRIVATE KEY-----"))):
        raise ValueError("GitHub returned an unexpected App owner, name, slug or key.")
    metadata = {key: app[key] for key in ("id", "client_id", "slug")}
    metadata["owner"] = app["owner"]["login"]
    for filename, content in (("private-key.pem", pem.rstrip() + "\n"),
                              ("app.json", json.dumps(metadata, indent=2) + "\n")):
        fd = os.open(output / filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(content)
    return metadata


def register(args, output):
    state = secrets.token_urlsafe(32)
    start = f"/register/{state}"
    result = None
    name, permissions = ROLES[args.role]
    if args.environment:
        name = f"{name} {args.environment.upper()}"
    name = args.name or name

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, *_):
            pass

        def page(self, status, body="", location=None):
            content = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'none'; form-action https://github.com; frame-ancestors 'none'")
            if location:
                self.send_header("Location", location)
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self):
            nonlocal result
            if self.headers.get("Host") != host:
                self.page(400, "Open the loopback URL printed in the terminal.")
                return
            url = urlsplit(self.path)
            if url.path == start:
                self.page(200, form)
                return
            query = parse_qs(url.query)
            codes, states = query.get("code", []), query.get("state", [])
            if (url.path != "/callback" or result is not None or len(codes) != 1 or len(states) != 1 or
                    not secrets.compare_digest(states[0].encode(), state.encode()) or
                    not re.fullmatch(r"[A-Za-z0-9_-]{8,256}", codes[0])):
                self.page(400, "Invalid registration callback.")
                return
            try:
                app = github(f"/app-manifests/{codes[0]}/conversions", post=True)
                result = save_app(output, app, args.owner, name)
            except (OSError, KeyError, TypeError, ValueError) as exc:
                self.page(502, "Could not save registration. Check the terminal and GitHub App settings.")
                print(f"Registration failed ({type(exc).__name__}). Check the App owner and output directory.", flush=True)
                return
            self.page(303, location=f"https://github.com/apps/{result['slug']}/installations/new")

    with HTTPServer(("127.0.0.1", args.port), Handler) as server:
        host = f"127.0.0.1:{server.server_port}"
        manifest = {
            "name": name, "url": HOMEPAGE, "public": False,
            "description": f"{name} for the MicroCloud bootstrap broker.",
            "redirect_url": f"http://{host}/callback",
            "hook_attributes": {"url": HOMEPAGE, "active": False},
            "default_permissions": permissions, "request_oauth_on_install": False,
        }
        register_path = f"/organizations/{args.owner}/settings/apps/new" if args.organization else "/settings/apps/new"
        action = html.escape(f"https://github.com{register_path}?{urlencode({'state': state})}")
        form = (f'<!doctype html><meta charset="utf-8"><title>{html.escape(name)}</title>'
                f'<h1>{html.escape(name)}</h1><form action="{action}" method="post">'
                f'<input type="hidden" name="manifest" value="{html.escape(json.dumps(manifest))}">'
                '<button type="submit">Continue to GitHub</button></form>')
        print(f"Open http://{host}{start} in a browser on this host.", flush=True)
        print("Approve registration, then choose Only select repositories on the installation page.", flush=True)
        server.timeout = 1
        deadline = time.monotonic() + 600
        while result is None and time.monotonic() < deadline:
            server.handle_request()
    if result is None:
        raise ValueError("GitHub App registration did not finish within 10 minutes.")
    return result


def read_private(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError(f"Expected a user-owned 0600 file at {path}.")
    return path.read_text(encoding="utf-8")


def app_jwt(client_id, key):
    def encode(value):
        return base64.urlsafe_b64encode(value).rstrip(b"=")

    now = int(time.time())
    claims = json.dumps({"iss": client_id, "iat": now - 60, "exp": now + 480}).encode()
    message = b".".join((encode(b'{"alg":"RS256","typ":"JWT"}'), encode(claims)))
    result = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(key)],
                            input=message, capture_output=True, check=True, timeout=10)
    return b".".join((message, encode(result.stdout))).decode()


def verify(args, output):
    metadata = json.loads(read_private(output / "app.json"))
    private_key = output / "private-key.pem"
    read_private(private_key)
    token = app_jwt(metadata["client_id"], private_key)
    app = github("/app", token=token)
    permissions = ROLES[args.role][1]
    if (app["id"] != metadata["id"] or app["owner"]["login"].casefold() != args.owner.casefold() or
            any(app["permissions"].get(key) != value for key, value in permissions.items()) or
            any(value != "read" for key, value in app["permissions"].items() if key not in permissions)):
        raise ValueError("The registered App owner, ID or permissions do not match this role.")
    slug = app["slug"]
    if not SLUG.fullmatch(slug):
        raise ValueError("GitHub returned an invalid App slug.")
    try:
        github(f"/apps/{slug}")
    except HTTPError as exc:
        if exc.code != 404:
            raise
    else:
        raise ValueError("Set the GitHub App visibility to private before using it.")

    installs = github("/app/installations?per_page=2", token=token)
    if len(installs) != 1:
        raise ValueError("Install the private App on its owning account before verification.")
    installation = installs[0]
    if (installation["account"]["login"].casefold() != args.owner.casefold() or
            installation["repository_selection"] != "selected" or installation.get("suspended_at") or
            any(installation["permissions"].get(key) != value for key, value in permissions.items())):
        raise ValueError("Expected an active installation on the owner account with selected repositories.")

    install_id = installation["id"]
    install_token = github(f"/app/installations/{install_id}/access_tokens", token=token, post=True)["token"]
    target = github(f"/repos/{args.repository}", token=install_token)
    if target["full_name"].casefold() != args.repository.casefold():
        raise ValueError("The installation resolved a different repository.")
    github(f"/app/installations/{install_id}/access_tokens", token=token, post=True,
           body={"repository_ids": [target["id"]], "permissions": permissions})
    if args.role in {"platform-dispatch", "deployment-runner"}:
        if target["visibility"] != "private":
            raise ValueError(f"{target['full_name']} is {target['visibility']}. "
                             "Choose the private repository intended for this App.")
        repos = github("/installation/repositories?per_page=2", token=install_token)
        if repos["total_count"] != 1 or repos["repositories"][0]["id"] != target["id"]:
            raise ValueError("The installation must cover only the designated private repository.")
    print(f"App ID: {metadata['id']}\nInstallation ID: {install_id}\nPrivate key file: {private_key}")
    return metadata["id"], install_id, private_key


def doppler(config, *arguments, value=None):
    result = subprocess.run(
        ["doppler", *arguments, "--project", DOPPLER_PROJECT, "--config", config],
        input=value, capture_output=True, text=True, timeout=30,
    )
    if result.returncode:
        target = f"{DOPPLER_PROJECT}/{config}"
        if "Could not find requested project" in result.stderr:
            raise ValueError(f"Doppler cannot find project {DOPPLER_PROJECT}. "
                             "Check that it exists in the workspace used by your CLI login.")
        if "Could not find requested config" in result.stderr:
            raise ValueError(f"Doppler cannot find config {target}.")
        operation = {"get": "read the secret", "set": "save the secret"}.get(arguments[1], "list secret names")
        raise ValueError(f"Doppler could not {operation} in {target}. "
                         "Check the CLI login and config permissions.")
    return result.stdout


def save_to_doppler(role, config, app_id, installation_id, private_key):
    prefix = f"MICROCLOUD_{role.upper().replace('-', '_')}"
    values = {
        f"{prefix}_APP_ID": (str(app_id), "unmasked"),
        f"{prefix}_INSTALLATION_ID": (str(installation_id), "unmasked"),
        f"{prefix}_PRIVATE_KEY": (read_private(private_key), "masked"),
    }
    existing = json.loads(doppler(config, "secrets", "--only-names", "--json"))
    if not isinstance(existing, (dict, list)):
        raise ValueError("Unexpected Doppler secret-name response.")
    for name, (value, _) in values.items():
        if name in existing:
            stored = doppler(config, "secrets", "get", name, "--plain")
            if stored.rstrip("\r\n") != value.rstrip("\r\n"):
                raise ValueError(f"{DOPPLER_PROJECT}/{config} already contains a different {name}.")
    for name, (value, visibility) in values.items():
        if name not in existing:
            doppler(config, "secrets", "set", name, "--visibility", visibility,
                    "--no-interactive", "--silent", value=value)
    print(f"Credentials available in {DOPPLER_PROJECT}/{config}.")


def offer_doppler(args, credentials):
    if not sys.stdin.isatty():
        return
    if input(f"Save verified credentials to Doppler project {DOPPLER_PROJECT}? [y/N]: ").strip().lower() not in {"y", "yes"}:
        return
    config = args.environment or input("Doppler environment [stg/prd]: ").strip().lower()
    if config not in ENVIRONMENTS:
        raise ValueError("Choose stg or prd.")
    if config == "prd" and input("Type prd to confirm the production upload: ").strip() != "prd":
        print("Doppler upload skipped.")
        return
    save_to_doppler(args.role, config, *credentials)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["register", "verify"])
    parser.add_argument("role", choices=ROLES)
    parser.add_argument("--owner", required=True, help="GitHub user or organization login")
    parser.add_argument("--organization", action="store_true", help="Register under an organization")
    parser.add_argument("--repository", help="Expected OWNER/REPO for installation verification")
    parser.add_argument("--name", help="Override the GitHub App display name")
    parser.add_argument("--environment", choices=ENVIRONMENTS,
                        help="Use the environment-specific App name, local directory and Doppler config")
    parser.add_argument("--port", type=int, default=0, help="Loopback callback port, default: automatically selected")
    parser.add_argument("--output", type=Path, help="Credential directory outside the checkout")
    args = parser.parse_args()
    if not LOGIN.fullmatch(args.owner):
        parser.error("Invalid GitHub owner.")
    if args.operation == "verify" and not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", args.repository or ""):
        parser.error("Verification requires --repository OWNER/REPO.")
    default_output = Path.home() / ".config" / "microcloud-bootstrap" / "apps"
    if args.environment:
        default_output /= args.environment
    output = (args.output or default_output / args.role).expanduser().resolve()
    if output.is_relative_to(Path(__file__).resolve().parents[2]):
        parser.error("Save credentials outside the Dev Setups checkout.")
    try:
        if args.operation == "register":
            output.mkdir(parents=True, mode=0o700, exist_ok=True)
            info = output.stat()
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700 or any(output.iterdir()):
                raise ValueError(f"Use an empty, user-owned 0700 output directory: {output}")
            metadata = register(args, output)
            print(f"App ID: {metadata['id']}\nCredentials saved in {output}. Run verify after installation.")
        else:
            offer_doppler(args, verify(args, output))
    except ValueError as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"GitHub App setup failed ({type(exc).__name__}). Check the App installation and local files.\n")


if __name__ == "__main__":
    main()
