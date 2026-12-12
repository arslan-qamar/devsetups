#!/usr/bin/env python3
"""Enroll a hosted job's ephemeral LXD certificate and write its client config."""

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec


class RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_json(url, token, payload=None):
    endpoint = urlsplit(url)
    if endpoint.scheme != "https" or not endpoint.hostname or endpoint.username or endpoint.password or endpoint.fragment:
        raise ValueError("Expected an HTTPS identity or enrollment endpoint")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
               "User-Agent": "MicroCloud-Bootstrap/1.0"}
    data = json.dumps(payload).encode() if payload else None
    with build_opener(RejectRedirects()).open(Request(url, data, headers), timeout=45) as response:
        body = response.read(65537)
        if len(body) > 65536:
            raise ValueError("Enrollment response exceeds the size limit")
        return json.loads(body)


def enroll(directory, origin, audience, port):
    os.umask(0o077)
    directory.mkdir(mode=0o700)
    server_certs = directory / "servercerts"
    server_certs.mkdir()
    key = ec.generate_private_key(ec.SECP256R1())
    identity = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "MicroCloud hosted job")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(identity).issuer_name(identity)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    (directory / "client.key").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    pem = cert.public_bytes(serialization.Encoding.PEM)
    (directory / "client.crt").write_bytes(pem)
    url = urlsplit(os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"])
    query = "&".join(filter(None, (url.query, urlencode({"audience": audience}))))
    token = request_json(url._replace(query=query).geturl(), os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"])["value"]
    result = request_json(origin.rstrip("/") + "/v1/lxd/enroll", token, {
        "environment": "microcloud-staging", "sha": os.environ["GITHUB_SHA"],
        "certificate": pem.decode("ascii"),
    })
    if result["project"] != f"repo-{os.environ['GITHUB_REPOSITORY_ID']}-staging":
        raise ValueError("Broker returned an unexpected LXD project")
    if not re.fullmatch(r"mcp[0-9a-f]{12}", result["network"]):
        raise ValueError("Broker returned an unexpected LXD network")
    (server_certs / "staging.crt").write_text(result["server_certificate"])
    (directory / "config.yml").write_text(
        f"default-remote: staging\nremotes:\n  staging:\n    addr: https://127.0.0.1:{port}\n"
        "    protocol: lxd\n    auth_type: tls\n"
    )
    (directory / "enrollment.json").write_text(json.dumps(result))
    print(f"Enrolled {result['project']} on network {result['network']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="New private directory for the LXD client")
    parser.add_argument("--broker", required=True)
    parser.add_argument("--audience", required=True)
    parser.add_argument("--port", type=int, default=18443)
    args = parser.parse_args()
    try:
        enroll(args.directory, args.broker, args.audience, args.port)
    except HTTPError as exc:
        parser.exit(1, f"Enrollment endpoint returned HTTP {exc.code}.\n")
    except (URLError, ValueError, KeyError, OSError):
        parser.exit(1, "Could not prepare the LXD client or enroll the hosted job.\n")


if __name__ == "__main__":
    main()
