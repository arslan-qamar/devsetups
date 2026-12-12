import hashlib
from dataclasses import replace
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

BOOTSTRAP_DIR = Path(__file__).resolve().parents[1] / "microcloud-bootstrap"
sys.path.insert(0, str(BOOTSTRAP_DIR))

from broker import ISSUER, Broker, EnrollmentPolicy, GitHubOIDC, Rejected, Target, WorkflowPolicy
from broker_github import App, GitHub, Installation

SOURCE_SHA = "a" * 40
PLATFORM_SHA = "b" * 40
DEFINITION = json.dumps({
    "schema_version": 1, "project": "example-staging", "pool": "local", "network": "mc-workloads",
    "root_size_gib": 20, "limits": {"virtual_machines": 2, "cpu": 4, "memory_gib": 6, "disk_gib": 60},
}).encode()


def workflow(repository, repository_id, environment):
    return WorkflowPolicy(
        repository_id=repository_id, repository_owner_id="10", repository=repository,
        ref="refs/heads/main", environment=environment, event_names=("workflow_dispatch",),
    )


class EnrollmentTests(unittest.TestCase):
    def setUp(self):
        sample = BOOTSTRAP_DIR / "broker-config.example.json"
        self.policy = EnrollmentPolicy(**json.loads(sample.read_text())["enrollment"])
        self.claims = {
            "repository": "example/gaspeep", "repository_id": "20",
            "repository_owner_id": self.policy.owner_id, "ref": "refs/heads/main",
            "environment": self.policy.job_environment, "runner_environment": "github-hosted",
            "event_name": "workflow_dispatch", "run_id": "123", "run_attempt": "1",
            "job_workflow_ref": self.policy.reusable_workflow, "job_workflow_sha": self.policy.reusable_sha,
        }

    def test_caller_filename_and_revision_do_not_affect_enrollment(self):
        for extra in ({}, {"workflow_ref": "example/gaspeep/.github/workflows/microcloud.yaml@refs/heads/main",
                            "workflow_sha": SOURCE_SHA}):
            target = self.policy.authorize(self.claims | extra, self.policy.environment)
            self.assertEqual(target.project_policy["project"], "repo-20-staging")

    def test_rejects_unapproved_branch_environment_and_reusable_revision(self):
        for change in ({"ref": "refs/heads/demo"}, {"environment": "production"},
                       {"job_workflow_sha": PLATFORM_SHA}, {"job_workflow_ref": "example/other"}):
            with self.subTest(change=change), self.assertRaises(Rejected):
                self.policy.authorize(self.claims | change, self.policy.environment)


class DispatchTests(unittest.TestCase):
    def test_source_token_uses_current_repository_installation(self):
        policy = workflow("example/gaspeep", "20", "bootstrap")
        github = GitHub(App("30", "/app.pem"))
        target = SimpleNamespace(workflow=policy)
        installation = {
            "id": 41, "app_id": 30, "account": {"id": 10}, "repository_selection": "selected",
            "suspended_at": None,
        }
        repositories = {
            "total_count": 1,
            "repositories": [{"id": 20, "owner": {"id": 10}, "full_name": "example/gaspeep"}],
        }
        with patch.object(App, "app_token", return_value="app-jwt"), patch("broker_github.api_request", side_effect=[
            installation, {"token": "first"}, repositories,
            {**installation, "id": 42}, {"token": "second"}, repositories,
        ]) as api:
            self.assertEqual(github.verify_source_installation(target, read_actions=True), "first")
            self.assertEqual(github.verify_source_installation(target), "second")
            self.assertEqual(api.call_args_list[0].args, ("/repos/example/gaspeep/installation", "app-jwt"))
            self.assertEqual(api.call_args_list[1].args, (
                "/app/installations/41/access_tokens", "app-jwt",
                {"repository_ids": [20], "permissions": {"contents": "read", "actions": "read"}},
            ))
            self.assertEqual(api.call_args_list[4].args, (
                "/app/installations/42/access_tokens", "app-jwt",
                {"repository_ids": [20], "permissions": {"contents": "read"}},
            ))
        for change in ({"suspended_at": "date"}, {"repository_selection": "all"}, {"app_id": 31}):
            with patch.object(App, "app_token", return_value="app-jwt"), \
                    patch.object(Installation, "token") as token, \
                    patch("broker_github.api_request", return_value=installation | change):
                with self.assertRaisesRegex(Rejected, "selected-repositories installation"):
                    github.verify_source_installation(target)
                token.assert_not_called()

    def test_source_requires_the_current_main_commit(self):
        policy = workflow("example/gaspeep", "20", "bootstrap")
        with patch("broker_github.api_request", return_value={
            "protected": False, "commit": {"sha": SOURCE_SHA},
        }) as api:
            GitHub.compare_ref(policy, "token", SOURCE_SHA)
            with self.assertRaisesRegex(Rejected, "no longer current"):
                GitHub.compare_ref(policy, "token", PLATFORM_SHA)
            with self.assertRaisesRegex(Rejected, "must be main"):
                GitHub.compare_ref(replace(policy, ref="refs/heads/demo"), "token", SOURCE_SHA)
            self.assertEqual(api.call_count, 2)

class OIDCTests(unittest.TestCase):
    def test_signature_audience_and_expiry(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        verifier = GitHubOIDC("broker")
        verifier.jwks = SimpleNamespace(
            get_signing_key_from_jwt=lambda token: SimpleNamespace(key=key.public_key())
        )
        now = int(time.time())
        token_claims = {
            "sub": "job", "iss": ISSUER, "aud": "broker", "iat": now - 5,
            "nbf": now - 5, "exp": now + 60,
        }

        def signed(claims, signer=key):
            return jwt.encode(claims, signer, algorithm="RS256", headers={"kid": "test"})

        self.assertEqual("job", verifier(signed(token_claims))["sub"])
        wrong_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        for invalid in [
            signed({**token_claims, "aud": "other"}),
            signed({**token_claims, "exp": now - 1}),
            signed(token_claims, wrong_key),
        ]:
            with self.assertRaises(Rejected):
                verifier(invalid)


if __name__ == "__main__":
    unittest.main()
