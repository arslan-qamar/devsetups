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
