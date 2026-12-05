import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock

SCRIPT = Path(__file__).resolve().parents[1] / "microcloud-management" / "configure-broker-tunnel.py"
SPEC = importlib.util.spec_from_file_location("broker_tunnel", SCRIPT)
tunnel = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tunnel)

ACCOUNT = "a" * 32
ZONE_ID = "b" * 32
TUNNEL_ID = "12345678-1234-1234-1234-123456789abc"
TOKEN = "x" * 30


class BrokerTunnelTests(unittest.TestCase):
    def test_setup_builds_private_temporary_files_from_doppler(self):
        sample = SCRIPT.parents[1] / "microcloud-bootstrap" / "broker-config.example.json"
        config = json.loads(sample.read_text())
        config["audience"] = "https://broker.example.com"
        config["platform"]["workflow"]["workflow_shas"] = ["a" * 40]
        config["enrollment"]["reusable_sha"] = "b" * 40
        with tempfile.TemporaryDirectory() as directory:
            policy = Path(directory) / "policy.json"
            policy.write_text(json.dumps(config))
            with unittest.mock.patch.object(tunnel.shutil, "which", return_value="/usr/bin/doppler"), \
                    unittest.mock.patch("builtins.input", return_value=str(policy)), \
                    unittest.mock.patch.object(tunnel, "doppler_secret", side_effect=[
                        "11", "12", "-----BEGIN PRIVATE KEY-----\ndispatch",
                        "21", "22", "-----BEGIN PRIVATE KEY-----\nsource",
                    ]):
                with tunnel.broker_setup_inputs(True) as inputs:
                    files = [Path(path) for path in inputs.values()]
                    rendered = json.loads(Path(inputs["broker_config_source"]).read_text())
                    self.assertEqual(rendered["platform"]["installation"]["installation_id"], 12)
                    self.assertEqual(rendered["source_installation"]["installation_id"], 22)
                    for file in files:
                        self.assertEqual(file.stat().st_mode & 0o777, 0o600)
                self.assertFalse(any(file.exists() for file in files))
            self.assertEqual(json.loads(policy.read_text()), config)

    def test_encrypted_key_is_unlocked_in_the_terminal(self):
        key = Mock()
        key.is_file.return_value = True
        with unittest.mock.patch.dict(tunnel.os.environ, {}, clear=True), \
                unittest.mock.patch.object(tunnel.subprocess, "run", side_effect=[
                    subprocess.CompletedProcess([], 1, stderr="incorrect passphrase"),
                    subprocess.CompletedProcess([], 0),
                ]) as run:
            with tunnel.management_ssh_environment(key) as env:
                agent_socket = Path(env["SSH_AUTH_SOCK"])
                self.assertTrue(agent_socket.is_socket())
            self.assertFalse(agent_socket.exists())
        self.assertEqual(run.call_args.args[0], ["ssh-add", str(key)])
        self.assertEqual(run.call_args.kwargs["env"]["SSH_ASKPASS_REQUIRE"], "never")
        self.assertEqual(run.call_args.kwargs["env"]["SSH_AUTH_SOCK"], str(agent_socket))

    def configure(self, *, existing, conflict=False, installer=None):
        resource = {"name": tunnel.NAME, "id": TUNNEL_ID, "config_src": "cloudflare"}
        records = [{
            "type": "A" if conflict else "CNAME",
            "name": tunnel.HOSTNAME,
            "content": f"{TUNNEL_ID}.cfargotunnel.com",
            "proxied": True,
        }] if existing or conflict else []
        replies = {
            ("auth", "whoami"): None,
            ("zones", "list"): [{"name": tunnel.ZONE, "id": ZONE_ID, "account": {"id": ACCOUNT}, "status": "active"}],
            ("dns", "records", "list"): records,
            ("tunnels", "list"): [resource] if existing else [],
            ("tunnels", "create"): resource,
            ("tunnels", "config", "get"): {"config": {"ingress": tunnel.INGRESS if existing else []}},
            ("tunnels", "token", "get"): TOKEN,
            ("tunnels", "config", "update"): {},
            ("dns", "records", "create"): {},
        }
        events = []

        def fake_cf(*args, account=None):
            if args[0] == "tunnels":
                self.assertEqual(account, ACCOUNT)
            key = args[:3] if args[:2] in {("dns", "records"), ("tunnels", "config"), ("tunnels", "token")} else args[:2]
            events.append(key)
            return replies[key]

        def install(token):
            self.assertEqual(token, TOKEN)
            events.append(("install",))
            if installer:
                installer()

        with unittest.mock.patch.object(tunnel, "cf", side_effect=fake_cf) as cf:
            if conflict or installer:
                with self.assertRaises(ValueError):
                    tunnel.configure(install)
            else:
                tunnel.configure(install)
        self.assertTrue(cf.called)
        return events

    def test_create_publishes_only_after_guest_install(self):
        events = self.configure(existing=False)
        self.assertLess(events.index(("install",)), events.index(("tunnels", "config", "update")))
        self.assertLess(events.index(("install",)), events.index(("dns", "records", "create")))

    def test_rebuild_reuses_tunnel_and_dns(self):
        events = self.configure(existing=True)
        self.assertIn(("install",), events)
        self.assertNotIn(("tunnels", "create"), events)
        self.assertNotIn(("tunnels", "config", "update"), events)
        self.assertNotIn(("dns", "records", "create"), events)

    def test_refuses_conflicting_dns(self):
        events = self.configure(existing=True, conflict=True)
        self.assertNotIn(("install",), events)

    def test_failed_guest_setup_does_not_publish(self):
        events = self.configure(existing=False, installer=Mock(side_effect=ValueError("guest failed")))
        self.assertNotIn(("dns", "records", "create"), events)
        self.assertNotIn(("tunnels", "config", "update"), events)


if __name__ == "__main__":
    unittest.main()
