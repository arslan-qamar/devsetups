import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

BOOTSTRAP = Path(__file__).resolve().parents[1] / "microcloud-bootstrap"
sys.path.insert(0, str(BOOTSTRAP))
from broker import Rejected
from direct_lxd import DirectLXD, LXDError, SESSION_AUDIENCE, parse_session, validate_certificate


def certificate(expiry, ca=False):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "test")])
    now = datetime.now(timezone.utc)
    return (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + expiry).add_extension(x509.BasicConstraints(ca=ca, path_length=None), True)
            .sign(key, hashes.SHA256()))


class EnrollmentTests(unittest.TestCase):
    def test_accepts_current_short_lived_end_entity_certificates(self):
        cert = certificate(timedelta(minutes=20))
        self.assertEqual(validate_certificate(cert.public_bytes(serialization.Encoding.PEM).decode(),
                                             datetime.now(timezone.utc)), cert)
        for other in (certificate(timedelta(hours=4)), certificate(timedelta(minutes=-1)),
                      certificate(timedelta(minutes=10), ca=True)):
            with self.assertRaises(Rejected):
                validate_certificate(other.public_bytes(serialization.Encoding.PEM).decode(), datetime.now(timezone.utc))

    def test_existing_certificate_for_different_project_is_never_rebound(self):
        cert = certificate(timedelta(minutes=20))
        trusted = {"name": "direct:repo-21-staging", "type": "client", "restricted": True,
                   "projects": ["repo-21-staging"], "fingerprint": cert.fingerprint(hashes.SHA256()).hex(),
                   "certificate": cert.public_bytes(serialization.Encoding.PEM).decode()}
        direct = DirectLXD.__new__(DirectLXD)
        direct.lxd = Mock()
        direct.lxd.query.return_value = [trusted]
        with self.assertRaises(LXDError):
            direct.ensure_certificate("repo-20-staging", cert, datetime.now(timezone.utc))
        direct.lxd.query.assert_called_once_with("/1.0/certificates?recursion=1")
        direct.ensure_certificate("repo-21-staging", cert, datetime.now(timezone.utc))
        self.assertEqual(direct.lxd.query.call_count, 2)

    def test_distinct_job_certificates_receive_distinct_project_scoped_names(self):
        direct = DirectLXD.__new__(DirectLXD)
        direct.lxd = Mock()
        direct.lxd.query.return_value = []
        now = datetime.now(timezone.utc)
        for _ in range(2):
            cert = certificate(timedelta(minutes=20))
            direct.ensure_certificate("repo-20-staging", cert, now)
        records = [call.args[2] for call in direct.lxd.query.call_args_list if len(call.args) == 3]
        self.assertEqual(len({record["name"] for record in records}), 2)
        self.assertTrue(all(record["restricted"] and record["projects"] == ["repo-20-staging"] for record in records))

    def test_enrollment_derives_project_and_issues_an_expiring_gateway_session(self):
        sample = json.loads((BOOTSTRAP / "broker-config.example.json").read_text())["enrollment"]
        policy = {**sample["project_policy"], "project": "repo-20-staging"}
        target = SimpleNamespace(project_policy=policy, workflow=SimpleNamespace(repository="owner/app"))
        broker = Mock()
        broker.enrollment.authorize.return_value = target
        broker.github.read_source.return_value = json.dumps({
            "schema_version": 1, "project": policy["project"], "pool": policy["pool"],
            "network": policy["network"], "root_size_gib": 10, "limits": policy["limits"],
        }).encode()
        direct = DirectLXD.__new__(DirectLXD)
        direct.locked = threading.Lock
        direct.lxd = Mock()
        direct.lxd.query.return_value = [{"server_name": "arslan-host", "status": "Online"}]
        direct.ensure_project = Mock()
        direct.ensure_certificate = Mock()
        direct.gateway = "wss://example.com/v1/lxd"
        direct.key = b"x" * 32
        direct.server_cert = "pinned certificate"
        direct.enrollment = None
        direct.repository_id = None
        sha = hashlib.sha1(b"test revision").hexdigest()
        pem = certificate(timedelta(minutes=20)).public_bytes(serialization.Encoding.PEM).decode()
        claims = {"sha": sha}
        body = {"sha": sha, "environment": "microcloud-staging", "certificate": pem}
        result = direct.enroll(broker, claims, body)
        self.assertEqual(result["project"], "repo-20-staging")
        self.assertEqual(result["member"], "arslan-host")
        direct.lxd.query.assert_called_once_with("/1.0/cluster/members?recursion=1")
        self.assertEqual(parse_session(result["session"], direct.key)["sub"], "repo-20-staging")
        self.assertLessEqual(result["expires_at"], time.time() + 1200)
        broker.github.verify_source_installation.assert_called_once_with(target, read_actions=True)
        direct.ensure_certificate.assert_called_once()
        with self.assertRaises(Rejected):
            direct.enroll(broker, claims, {**body, "project": "default"})
        direct.repository_id = "20"
        with self.assertRaisesRegex(Rejected, "outside direct LXD policy"):
            direct.enroll(broker, {**claims, "repository_id": "21"}, body)

    def test_placement_requires_one_online_member_without_failing_over(self):
        direct = DirectLXD.__new__(DirectLXD)
        direct.lxd = Mock()
        online = {"server_name": "arslan-host", "status": "Online"}
        offline = {"server_name": "other", "status": "Offline"}
        for members in ([], [offline], [online, offline], [online, {**offline, "status": "Online"}]):
            with self.subTest(members=members), self.assertRaises(Rejected) as rejected:
                direct.lxd.query.return_value = members
                direct.online_member()
            self.assertEqual(rejected.exception.status, "503 Service Unavailable")


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_gateway_rejects_unauthorized_sessions_and_relays_binary(self):
        from websockets.asyncio.client import connect
        from websockets.exceptions import InvalidStatus
        from lxd_transport import gateway
        import socket

        async def upstream(reader, writer):
            try:
                writer.write(await reader.read(128))
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        upstream_server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        with socket.socket() as spare:
            spare.bind(("127.0.0.1", 0))
            port = spare.getsockname()[1]
        key = b"x" * 32
        async with upstream_server:
            server = asyncio.create_task(gateway("127.0.0.1", key, port,
                                                 upstream_server.sockets[0].getsockname()[1]))
            try:
                url = f"ws://127.0.0.1:{port}/v1/lxd"
                for _ in range(100):
                    try:
                        async with connect(url):
                            self.fail("Unauthenticated request upgraded")
                    except ConnectionRefusedError:
                        await asyncio.sleep(.01)
                    except InvalidStatus as exc:
                        self.assertEqual(exc.response.status_code, 401)
                        break
                else:
                    self.fail("Gateway did not start")
                now = int(time.time())
                claims = {"iss": "microcloud-bootstrap", "aud": SESSION_AUDIENCE,
                          "exp": now + 30, "iat": now, "sub": "repo-20-staging"}
                expired = jwt.encode(claims | {"exp": now - 1}, key, algorithm="HS256")
                with self.assertRaises(InvalidStatus) as rejected:
                    async with connect(url, additional_headers={"Authorization": f"Bearer {expired}"}):
                        self.fail("Expired session upgraded")
                self.assertEqual(rejected.exception.response.status_code, 401)
                session = jwt.encode(claims, key, algorithm="HS256")
                async with connect(url, additional_headers={"Authorization": f"Bearer {session}"}) as ws:
                    packet = b"\x16\x03\x03\x00\xff"
                    await ws.send(packet)
                    self.assertEqual(await asyncio.wait_for(ws.recv(), 3), packet)
            finally:
                server.cancel()
                await asyncio.gather(server, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
