import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, call, patch

SCRIPT = Path(__file__).resolve().parents[1] / "microcloud-management" / "configure-broker-tunnel.py"
SPEC = importlib.util.spec_from_file_location("broker_tunnel", SCRIPT)
tunnel = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tunnel)

ACCOUNT = "a" * 32
ZONE_ID = "b" * 32
TUNNEL_ID = "12345678-1234-1234-1234-123456789abc"
TOKEN = "x" * 30


class BrokerTunnelTests(unittest.TestCase):
    def test_known_commit_pin_is_repaired_only_after_approval(self):
        sample = SCRIPT.parents[1] / "microcloud-bootstrap" / "broker-config.example.json"
        config = json.loads(sample.read_text())
        expected = config["enrollment"]["reusable_sha"]
        config["enrollment"]["reusable_sha"] = "89c190ce574747ea9671caf28d54db56bfe36fe3"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "policy.json"
            path.write_text(json.dumps(config))
            with patch("builtins.input", return_value="n"), patch("builtins.print"):
                with self.assertRaisesRegex(ValueError, "cancelled"):
                    tunnel.repair_reusable_pin(path, config)
            self.assertEqual(json.loads(path.read_text()), config)
            with patch("builtins.input", return_value="y"), patch("builtins.print"):
                tunnel.repair_reusable_pin(path, config)
            self.assertEqual(config["enrollment"]["reusable_sha"], expected)
            self.assertEqual(json.loads(path.read_text()), config)

    def test_setup_rejects_obsolete_project_aliases_before_installing(self):
        sample = SCRIPT.parents[1] / "microcloud-bootstrap" / "broker-config.example.json"
        config = json.loads(sample.read_text())
        config["enrollment"]["reusable_sha"] = "b" * 40
        config["enrollment"]["project_aliases"] = {"1150462102": "gaspeep-staging"}
        with tempfile.TemporaryDirectory() as directory:
            policy = Path(directory) / "policy.json"
            policy.write_text(json.dumps(config))
            with self.assertRaisesRegex(ValueError, "Remove project_aliases"):
                tunnel.reviewed_broker_config(policy)

    def test_failed_gateway_probe_restores_config_and_removes_new_access_app(self):
        host = f"mc-lxd.{tunnel.ZONE}"
        address = "192.0.2.12"
        previous = {"ingress": [{"hostname": host, "service": f"tcp://{address}:8443"},
                                {"service": "http_status:404"}],
                    "originRequest": {"connectTimeout": 20}}
        updated = {**previous, "ingress": [
            {"hostname": host, "path": "^/v1/lxd$", "service": "http://127.0.0.1:8081"},
            {"service": "http_status:404"},
        ]}
        with patch.object(tunnel, "cf", side_effect=[
            [{"name": tunnel.ZONE, "id": ZONE_ID, "account": {"id": ACCOUNT}, "status": "active"}],
            [{"name": "mc-lxd", "id": TUNNEL_ID, "config_src": "cloudflare"}],
            [{"name": host, "type": "CNAME", "content": f"{TUNNEL_ID}.cfargotunnel.com", "proxied": True}],
            {"config": previous}, [], TOKEN, {}, {"id": "new-app"}, {}, {},
        ]) as cf, patch.object(tunnel, "verify_lxd_gateway", side_effect=ValueError("probe failed")):
            install = Mock()
            with self.assertRaisesRegex(ValueError, "probe failed"):
                tunnel.configure_lxd_gateway({"gateway": f"wss://{host}/v1/lxd", "address": address}, install)
        install.assert_called_once_with(TOKEN)
        self.assertEqual(cf.call_args_list[4].args[:4], ("zero-trust", "access", "applications", "list"))
        self.assertEqual(cf.call_args_list[5], call("tunnels", "token", "get", TUNNEL_ID, account=ACCOUNT))
        self.assertEqual(cf.call_args_list[6], call("tunnels", "config", "update", TUNNEL_ID, "--body",
                                                  json.dumps({"config": updated}), account=ACCOUNT))
        self.assertEqual(cf.call_args_list[8], call("zero-trust", "access", "applications", "delete",
                                                  "new-app", "--force", account=ACCOUNT))
        self.assertEqual(cf.call_args_list[9], call("tunnels", "config", "update", TUNNEL_ID, "--body",
                                                  json.dumps({"config": previous}), account=ACCOUNT))

    def test_setup_builds_private_temporary_config_with_doppler_app_ids(self):
        sample = SCRIPT.parents[1] / "microcloud-bootstrap" / "broker-config.example.json"
        config = json.loads(sample.read_text())
        config["audience"] = "https://broker.example.com"
        config["enrollment"]["reusable_sha"] = "b" * 40
        config["enrollment"]["caller_workflow"] = ".github/workflows/staging-microcloud.yml"
        with tempfile.TemporaryDirectory() as directory:
            policy = Path(directory) / "policy.json"
            policy.write_text(json.dumps(config))
            credentials = Path(directory) / "lxd"
            credentials.mkdir()
            for name in ("lxd-admin.crt", "lxd-admin.key", "lxd-server.crt", "lxd-session.key"):
                (credentials / name).write_bytes(b"x" * 32)
            with unittest.mock.patch.object(tunnel.shutil, "which", return_value="/usr/bin/doppler"), \
                    unittest.mock.patch("builtins.input", return_value=str(policy)), \
                    unittest.mock.patch.object(tunnel, "doppler_secret", side_effect=[
                        "21",
                    ]):
                with tunnel.broker_setup_inputs(True) as inputs:
                    files = [Path(inputs["broker_config_source"])]
                    rendered = json.loads(Path(inputs["broker_config_source"]).read_text())
                    self.assertNotIn("platform", rendered)
                    self.assertNotIn("caller_workflow", rendered["enrollment"])
                    self.assertEqual(rendered["source_installation"]["app_id"], "21")
                    self.assertNotIn("installation_id", rendered["source_installation"])
                    for file in files:
                        self.assertEqual(file.stat().st_mode & 0o777, 0o600)
                self.assertFalse(any(file.exists() for file in files))
            self.assertEqual(json.loads(policy.read_text()), config)

    def test_generation_pins_tag_revision_reported_by_actions(self):
        tag_sha, tag_commit = "b" * 40, "c" * 40
        with tempfile.TemporaryDirectory() as directory:
            policy = Path(directory) / "config.json"
            with unittest.mock.patch.object(tunnel, "github_api", side_effect=[
                {"id": 1484146204, "owner": {"id": 1772908}, "visibility": "private"},
                {"object": {"sha": tag_sha}}, {"sha": tag_commit},
                {"type": "file"},
            ]) as github, unittest.mock.patch("builtins.input", side_effect=["y"]), \
                    unittest.mock.patch.object(tunnel.subprocess, "check_output", return_value=(
                        "X509v3 Subject Alternative Name:\n    DNS:arslan-host, IP Address:127.0.0.1\n"
                    )) as openssl, \
                    unittest.mock.patch("builtins.print"):
                tunnel.generate_broker_config(
                    policy, {"app_id": "21"}, lxd_address="192.0.2.10",
                )
            config = json.loads(policy.read_text())
            self.assertNotIn("platform", config)
            self.assertEqual(config["enrollment"]["reusable_sha"], tag_sha)
            self.assertEqual(config["direct_lxd"]["address"], "192.0.2.10")
            self.assertEqual(config["direct_lxd"]["server_name"], "arslan-host")
            self.assertIn(str(policy.parent / "lxd" / "lxd-server.crt"), openssl.call_args.args[0])

            self.assertEqual(config["source_installation"], {"app_id": "21"})
            self.assertTrue(github.call_args.args[0].endswith(f"?ref={tag_commit}"))

    def test_encrypted_key_is_unlocked_in_the_terminal(self):
        key = Mock()
        key.is_file.return_value = True
        with unittest.mock.patch.dict(tunnel.os.environ, {
                    "ANSIBLE_SUDO_EXE": "/usr/bin/sudo.ws",
                    "ANSIBLE_BECOME_EXE": "/usr/bin/sudo.ws",
                }, clear=True), \
                unittest.mock.patch.object(tunnel.subprocess, "run", side_effect=[
                    subprocess.CompletedProcess([], 1, stderr="incorrect passphrase"),
                    subprocess.CompletedProcess([], 0),
                ]) as run:
            with tunnel.management_ssh_environment(key) as env:
                agent_socket = Path(env["SSH_AUTH_SOCK"])
                self.assertTrue(agent_socket.is_socket())
                self.assertNotIn("ANSIBLE_SUDO_EXE", env)
                self.assertNotIn("ANSIBLE_BECOME_EXE", env)
                self.assertEqual(tunnel.os.environ["ANSIBLE_SUDO_EXE"], "/usr/bin/sudo.ws")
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
