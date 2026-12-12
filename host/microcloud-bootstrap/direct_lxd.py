"""Broker enrollment for restricted LXD projects and short-lived TCP sessions."""

import base64
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import http.client
import ipaddress
import json
from pathlib import Path
import re
import socket
import ssl
import time
from urllib.parse import quote, urlsplit

from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
import jwt

from broker import Rejected, RUN_ID, SHA
from project_definition import render_definition

SESSION_SECONDS = 3600
SESSION_AUDIENCE = "microcloud-lxd-tcp"
PROJECT = re.compile(r"repo-[1-9][0-9]{0,19}-staging")
BLOCKED_IPV4 = ("0.0.0.0/8,10.0.0.0/8,100.64.0.0/10,127.0.0.0/8,"
                "169.254.0.0/16,172.16.0.0/12,192.168.0.0/16,224.0.0.0/3")
PRIVATE_NETWORKS = tuple(map(ipaddress.IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def session_key(path):
    key = Path(path).read_bytes()
    if len(key) != 32:
        raise ValueError("Expected a 32-byte LXD session signing key")
    return key


def parse_session(token, key):
    return jwt.decode(token, key, algorithms=["HS256"], audience=SESSION_AUDIENCE,
                      issuer="microcloud-bootstrap",
                      options={"require": ["exp", "iat", "sub"], "strict_aud": True})


class LXDError(RuntimeError):
    pass


class LXDClient:
    def __init__(self, address, server_name, credentials):
        self.address = address
        self.server_name = server_name
        self.context = ssl.create_default_context(cafile=str(credentials / "lxd-server.crt"))
        self.context.load_cert_chain(credentials / "lxd-admin.crt", credentials / "lxd-admin.key")

    def query(self, path, method="GET", payload=None, *, missing=False):
        connection = http.client.HTTPSConnection(self.server_name, 8443, context=self.context, timeout=10)
        try:
            with socket.create_connection((self.address, 8443), timeout=10) as sock:
                connection.sock = self.context.wrap_socket(sock, server_hostname=self.server_name)
                body = json.dumps(payload) if payload is not None else None
                connection.request(method, path, body, {"Content-Type": "application/json"})
                reply = connection.getresponse()
                if missing and reply.status == 404:
                    return None
                if not 200 <= reply.status < 300:
                    raise LXDError(f"LXD returned HTTP {reply.status} for {method} {path}")
                document = json.loads(reply.read(2_000_000))
        finally:
            connection.close()
        if document.get("type") == "async":
            operation = document.get("operation", "")
            if not re.fullmatch(r"/1\.0/operations/[0-9a-f-]+", operation):
                raise LXDError("Unexpected LXD operation path")
            result = self.query(operation + "/wait?timeout=8")
            if result.get("status_code") != 200:
                raise LXDError(f"LXD operation failed for {method} {path}")
            return result.get("metadata")
        return document.get("metadata")


def validate_certificate(pem, now):
    try:
        if not isinstance(pem, str) or not re.fullmatch(
                r"-----BEGIN CERTIFICATE-----\n[A-Za-z0-9+/=\n]+\n-----END CERTIFICATE-----\n?", pem):
            raise ValueError()
        cert = x509.load_pem_x509_certificate(pem.encode("ascii"))
        key = cert.public_key()
        if not ((isinstance(key, ec.EllipticCurvePublicKey) and isinstance(key.curve, ec.SECP256R1)) or
                (isinstance(key, rsa.RSAPublicKey) and key.key_size >= 2048)):
            raise ValueError()
        # Require an end-entity certificate created by the client. LXD checks
        # proof of possession of the private key during the TLS handshake.
        cert.verify_directly_issued_by(cert)
        try:
            if cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
                raise ValueError()
        except x509.ExtensionNotFound:
            pass
        if not cert.not_valid_before_utc <= now < cert.not_valid_after_utc <= now + timedelta(hours=2):
            raise ValueError()
        return cert
    except (ValueError, TypeError, x509.InvalidVersion, InvalidSignature, UnsupportedAlgorithm) as exc:
        raise Rejected("400 Bad Request", "Expected a self-signed client certificate valid for at most two hours") from exc


class DirectLXD:
    def __init__(self, settings, credentials, state):
        self.gateway = settings["gateway"]
        endpoint = urlsplit(self.gateway)
        if endpoint.scheme != "wss" or not endpoint.hostname or endpoint.path != "/v1/lxd" or (
                endpoint.username or endpoint.password or endpoint.query or endpoint.fragment):
            raise ValueError("Expected a wss gateway URL ending in /v1/lxd")
        self.lxd = LXDClient(settings["address"], settings["server_name"], credentials)
        self.key = session_key(credentials / "lxd-session.key")
        self.server_cert = (credentials / "lxd-server.crt").read_text()
        self.state = state
        self.repository_id = settings.get("repository_id")
        if self.repository_id is not None and (
                not isinstance(self.repository_id, str) or not RUN_ID.fullmatch(self.repository_id)):
            raise ValueError("Expected a numeric repository ID for restricted enrollment")

    @contextmanager
    def locked(self):
        with (self.state / "direct-lxd.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def enroll(self, broker, claims, body):
        if set(body) != {"environment", "sha", "certificate"} or not isinstance(body["environment"], str):
            raise Rejected("400 Bad Request", "Expected environment, sha and certificate")
        sha = body["sha"]
        if not isinstance(sha, str) or not SHA.fullmatch(sha) or claims.get("sha") != sha:
            raise Rejected("400 Bad Request", "Expected authenticated full commit SHA")
        if self.repository_id is not None and claims.get("repository_id") != self.repository_id:
            raise Rejected("403 Forbidden", "Repository is outside direct LXD policy")
        target = broker.enrollment.authorize(claims, body["environment"])
        now = datetime.now(timezone.utc)
        cert = validate_certificate(body["certificate"], now)
        token = broker.github.verify_source_installation(target, read_actions=True)
        definition = broker.github.read_source(target, claims, sha, token=token)
        try:
            project, = render_definition(definition, target.project_policy,
                                         hashlib.sha256(definition).hexdigest())["microcloud_projects"]
        except (ValueError, KeyError, TypeError, RecursionError) as exc:
            raise Rejected("422 Unprocessable Content", "Project definition violates platform policy") from exc
        name = project["name"]
        if not PROJECT.fullmatch(name):
            raise Rejected("403 Forbidden", "Invalid derived LXD project")
        try:
            with self.locked():
                member = self.online_member()
                self.ensure_project(project, target.workflow.repository)
                self.ensure_certificate(name, cert, now)
        except (OSError, LXDError, http.client.HTTPException, ValueError) as exc:
            raise Rejected("503 Service Unavailable", "Could not reconcile the restricted LXD project") from exc
        issued = int(time.time())
        expiry = min(issued + SESSION_SECONDS, int(cert.not_valid_after_utc.timestamp()))
        session = jwt.encode({"iss": "microcloud-bootstrap", "aud": SESSION_AUDIENCE, "iat": issued,
                              "exp": expiry, "sub": name}, self.key, algorithm="HS256")
        return {"project": name, "network": project["network"], "member": member, "gateway": self.gateway,
                "server_certificate": self.server_cert, "session": session, "expires_at": expiry}

    def online_member(self):
        members = self.lxd.query("/1.0/cluster/members?recursion=1")
        # The volume is member-local. An offline peer must not trigger
        # placement on a different node when the cluster grows.
        if not isinstance(members, list) or len(members) != 1:
            raise Rejected("503 Service Unavailable", "Direct LXD placement requires a single cluster member")
        member = members[0]
        name = member.get("server_name") if isinstance(member, dict) else None
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", name)
                or member.get("status") != "Online"):
            raise Rejected("503 Service Unavailable", "The LXD cluster member is not available for placement")
        return name

    def ensure_project(self, project, repository):
        name = project["name"]
        network = "mcp" + hashlib.sha256(name.encode()).hexdigest()[:12]
        project["network"] = network
        self.ensure_network(network, name)
        config = {
            **project["config"], "restricted.networks.access": network,
            "features.networks": "false", "features.images": "true",
            "features.profiles": "true", "features.storage.volumes": "true",
        }
        metadata = {"user.github.repository": repository}
        description = f"{repository} (staging)"
        path = f"/1.0/projects/{name}"
        current = self.lxd.query(path, missing=True)
        if current is None:
            self.lxd.query("/1.0/projects", "POST", {"name": name, "config": config | metadata,
                                                    "description": description})
        elif any(current["config"].get(key) != value for key, value in config.items()):
            raise LXDError("Project policy drift")
        elif current.get("description") != description or current["config"].get("user.github.repository") != repository:
            self.lxd.query(path, "PATCH", {"description": description, "config": metadata})
        profile_path = f"/1.0/profiles/default?project={name}"
        profile = self.lxd.query(profile_path)
        devices = {
            "root": {"type": "disk", "path": "/", "pool": project["pool"], "size": project["root_size"]},
            "eth0": {"type": "nic", "network": network, "name": "eth0",
                     "security.mac_filtering": "true", "security.ipv4_filtering": "true"},
        }
        if not profile["devices"] and not profile["config"]:
            self.lxd.query(profile_path, "PUT", {"config": {}, "devices": devices})
        elif profile["devices"] != devices or profile["config"]:
            raise LXDError("Default profile drift")

    def ensure_network(self, network, project):
        acl_path = f"/1.0/network-acls/{network}?project=default"
        acl = self.lxd.query(acl_path, missing=True)
        rules = [{"action": "reject", "destination": addresses, "state": "enabled"}
                 for addresses in (BLOCKED_IPV4, "::/0")]
        description = f"Managed for {project}"
        if acl is None:
            self.lxd.query("/1.0/network-acls?project=default", "POST",
                           {"name": network, "description": description, "egress": rules})
        elif (acl.get("description") != description or acl.get("ingress") or acl.get("config") or
              [{k: v for k, v in rule.items() if v} for rule in acl.get("egress", [])] != rules):
            raise LXDError("Workload ACL drift")
        config = {"ipv4.nat": "true", "ipv6.address": "none", "security.acls": network,
                  "security.acls.default.egress.action": "allow",
                  "security.acls.default.ingress.action": "reject"}
        current = self.lxd.query(f"/1.0/networks/{network}?project=default", missing=True)
        if current is None:
            self.lxd.query("/1.0/networks?project=default", "POST",
                           {"name": network, "type": "bridge", "description": description,
                            "config": config | {"ipv4.address": "auto"}})
        elif (current.get("description") != description or current.get("type") != "bridge" or
              any(current["config"].get(key) != value for key, value in config.items()) or
              not any(ipaddress.IPv4Interface(current["config"].get("ipv4.address", "0.0.0.0")).network.subnet_of(
                  cidr) for cidr in PRIVATE_NETWORKS)):
            raise LXDError("Workload network drift")

    def ensure_certificate(self, project, cert, now):
        fingerprint = cert.fingerprint(hashes.SHA256()).hex()
        prefix = f"direct:{project}"
        name = f"{prefix}:{fingerprint[:16]}"
        records = self.lxd.query("/1.0/certificates?recursion=1")
        matches = [record for record in records if record.get("name") == prefix or
                   str(record.get("name")).startswith(prefix + ":")]
        for record in matches:
            if record["type"] != "client" or not record["restricted"] or record["projects"] != [project]:
                raise LXDError("Existing LXD client trust differs from policy")
            existing = x509.load_pem_x509_certificate(record["certificate"].encode())
            if existing.not_valid_after_utc <= now:
                self.lxd.query("/1.0/certificates/" + quote(record["fingerprint"], safe=""), "DELETE")
        if any(record["fingerprint"] == fingerprint for record in records):
            if any(record["fingerprint"] == fingerprint for record in matches):
                return
            raise LXDError("Client certificate already belongs to another identity")
        active = sum(x509.load_pem_x509_certificate(record["certificate"].encode()).not_valid_after_utc > now
                     for record in matches)
        if active >= 4:
            raise Rejected("429 Too Many Requests", "Too many active LXD certificates for this project")
        self.lxd.query("/1.0/certificates", "POST", {
            "name": name, "type": "client", "restricted": True, "projects": [project],
            "certificate": base64.b64encode(cert.public_bytes(serialization.Encoding.DER)).decode(),
        })
