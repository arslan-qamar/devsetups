import hashlib
import importlib.util
import json
from pathlib import Path
import unittest


BOOTSTRAP = Path(__file__).resolve().parents[1] / "microcloud-bootstrap"
SPEC = importlib.util.spec_from_file_location("project_definition", BOOTSTRAP / "project_definition.py")
project_definition = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(project_definition)


class ProjectDefinitionTests(unittest.TestCase):
    def setUp(self):
        self.policy = json.loads((BOOTSTRAP / "project-policy.example.json").read_text())
        self.definition = {
            key: value for key, value in self.policy.items() if key != "cluster_target"
        }
        self.definition["limits"] = dict(self.policy["limits"])
        self.definition["schema_version"] = 1

    def render(self):
        raw = json.dumps(self.definition).encode()
        return project_definition.render_definition(raw, self.policy, hashlib.sha256(raw).hexdigest())

    def test_policy_builds_restricted_ansible_input(self):
        project, = self.render()["microcloud_projects"]
        self.assertEqual(project["name"], "example-staging")
        self.assertEqual(project["config"]["restricted"], "true")
        self.assertEqual(project["config"]["restricted.containers.nesting"], "block")
        self.assertEqual(project["config"]["limits.instances"], "2")
        self.assertEqual(project["config"]["limits.memory"], "6GiB")

    def test_rejects_policy_change_and_reserved_project(self):
        for value in ("unapproved", "ci-runners"):
            with self.subTest(value=value):
                self.definition["project"] = value
                with self.assertRaises(ValueError):
                    self.render()
        self.policy["project"] = "ci-runners"
        with self.assertRaises(ValueError):
            self.render()

    def test_rejects_limits_exceeding_policy_and_booleans(self):
        for value in (True, 5):
            with self.subTest(value=value):
                self.definition["limits"]["cpu"] = value
                with self.assertRaises(ValueError):
                    self.render()

    def test_rejects_executable_fields(self):
        self.definition["script"] = "unexpected"
        with self.assertRaises(ValueError):
            self.render()

    def test_rejects_duplicate_fields_and_wrong_digest(self):
        raw = b'{"schema_version":1,"schema_version":1}'
        with self.assertRaises(ValueError):
            project_definition.render_definition(raw, self.policy, hashlib.sha256(raw).hexdigest())
        with self.assertRaises(ValueError):
            project_definition.render_definition(raw, self.policy, "0" * 64)

    def test_reports_live_policy_drift_without_writes(self):
        project, = self.render()["microcloud_projects"]
        project_config = {
            **project["config"],
            "features.networks": "false",
            "features.images": "true",
            "features.profiles": "true",
            "features.storage.volumes": "true",
            "restricted": "false",
        }
        calls = []

        def query(path, params):
            calls.append((path, params))
            if path == "/1.0/projects":
                return [{"name": project["name"], "config": project_config}]
            return {"config": {}, "devices": {}}

        self.assertEqual(
            project_definition.inspect_drift(project, query),
            ["project setting differs: restricted", "default profile devices differ"],
        )
        self.assertEqual(calls, [
            ("/1.0/projects", {"recursion": "1"}),
            ("/1.0/profiles/default", {"project": "example-staging"}),
        ])


if __name__ == "__main__":
    unittest.main()
