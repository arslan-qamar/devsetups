import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / "microcloud-bootstrap"
sys.path.insert(0, str(ROOT))
SPEC = importlib.util.spec_from_file_location("reconcile_child", ROOT / "reconcile-child.py")
child = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(child)


class ChildRunnerTests(unittest.TestCase):
    def test_secure_boot_is_configured_on_the_vm(self):
        settings = {"runner_profile": "staging-runner", "runner_network": "mc-ci-runners",
                    "runner_image_fingerprint": "a" * 64}
        profile = {"config": {"limits.cpu": "2", "limits.memory": "4GiB"}, "devices": {
            "root": {"type": "disk", "path": "/", "pool": "local"},
            "eth0": {"type": "nic", "network": "mc-ci-runners", "security.port_isolation": "true"},
        }}
        with patch.object(child, "query", side_effect=[[], profile]), \
                patch.object(child, "lxc") as lxc, patch.object(child, "guest"):
            child.ensure_vm("microcloud-example-staging", settings, "42")
        self.assertIn("boot.mode=uefi-secureboot", lxc.call_args_list[0].args)

    def test_private_deployment_repo_has_separate_repository_registration(self):
        claim = {"repository_id": "42", "source_repository": "owner/app"}
        settings = {
            "enrollment_app": {"app_id": "11", "installation_id": 12, "key_path": "/unused.pem"},
            "deployment_repository": {
                "repository": "owner/deploy", "repository_id": "43", "owner_id": "10",
                "source_repository": "owner/app", "source_repository_id": "42",
            },
        }
        metadata = {"id": 43, "owner": {"id": 10}, "full_name": "owner/deploy",
                    "visibility": "private", "fork": False, "archived": False}
        with patch.object(child.Installation, "token", return_value="fixture") as token, \
                patch.object(child, "api_request", return_value=metadata):
            result = child.github_access(claim, settings)
            self.assertEqual(result[1:], ("/repos/owner/deploy/actions", "/repos/owner/deploy/actions/runners",
                                         "owner/deploy", ""))
            token.assert_called_once_with("43", {"administration": "write"})
        for mismatch in ({"repository_id": "44"}, {"source_repository": "owner/other"}):
            with patch.object(child.Installation, "token") as token:
                with self.assertRaisesRegex(RuntimeError, "No dedicated deployment repository"):
                    child.github_access(claim | mismatch, settings)
                token.assert_not_called()
        with patch.object(child.Installation, "token", return_value="fixture"), \
                patch.object(child, "api_request", return_value=metadata | {"visibility": "public"}):
            with self.assertRaisesRegex(RuntimeError, "private standalone repository"):
                child.github_access(claim, settings)

    def test_source_repository_requires_explicit_private_enrollment_policy(self):
        claim = {"repository_id": "42", "source_repository": "owner/app"}
        target = {
            "repository": "owner/app", "repository_id": "42", "owner_id": "10",
            "source_repository": "owner/app", "source_repository_id": "42",
        }
        app = {"app_id": "11", "installation_id": 12, "key_path": "/unused.pem"}
        with patch.object(child.Installation, "token") as token:
            for approval in ({}, {"allow_source_repository": "true"},
                             {"allow_source_repository": True, "repository_id": "43"}):
                with self.subTest(approval=approval), self.assertRaises(RuntimeError):
                    child.github_access(claim, {"deployment_repository": target | approval,
                                               "enrollment_app": app})
            token.assert_not_called()
        settings = {"deployment_repository": target | {"allow_source_repository": True},
                    "enrollment_app": app}
        metadata = {"id": 42, "owner": {"id": 10}, "full_name": "owner/app",
                    "visibility": "private", "fork": False, "archived": False}
        with patch.object(child.Installation, "token", return_value="fixture") as token, \
                patch.object(child, "api_request", return_value=metadata):
            self.assertEqual(child.github_access(claim, settings)[3:], ("owner/app", ""))
            token.assert_called_once_with("42", {"administration": "write"})
        for mismatch in ({"visibility": "public"}, {"owner": {"id": 11}}, {"fork": True}, {"archived": True}):
            with self.subTest(mismatch=mismatch), \
                    patch.object(child.Installation, "token", return_value="fixture"), \
                    patch.object(child, "api_request", return_value=metadata | mismatch), \
                    self.assertRaisesRegex(RuntimeError, "private standalone repository"):
                child.github_access(claim, settings)

    def test_personal_repo_cannot_allocate_resources_without_org_group(self):
        import base64
        policy = json.loads((ROOT / "project-policy.example.json").read_text())
        definition = {key: value for key, value in policy.items() if key != "cluster_target"}
        definition["schema_version"] = 1
        raw = json.dumps(definition).encode()
        claim = {
            "environment": "microcloud-staging",
            "definition_base64": base64.b64encode(raw).decode(),
            "project_policy": policy,
            "definition_digest": hashlib.sha256(raw).hexdigest(),
            "runner_label": "microcloud-example-staging",
            "source_repository": "personal/app",
        }
        with patch.object(child, "query") as query:
            with self.assertRaisesRegex(RuntimeError, "workflow-restricted organization group"):
                child.reconcile(claim, {"runner_organization": "trusted-org", "runner_group_id": 20})
        query.assert_not_called()

    def test_project_drift_prevents_updates(self):
        project = {
            "name": "example-staging", "pool": "local", "network": "mc-workloads",
            "config": {"restricted": "true"}, "root_size": "20GiB",
        }
        with patch.object(child, "query", return_value=[{"name": "example-staging", "config": {}}]) as query:
            with self.assertRaisesRegex(RuntimeError, "review drift"):
                child.ensure_project(project)
        query.assert_called_once()


if __name__ == "__main__":
    unittest.main()
