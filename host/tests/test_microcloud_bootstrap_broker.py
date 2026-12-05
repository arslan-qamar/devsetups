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

from broker import ISSUER, Broker, EnrollmentPolicy, GitHubOIDC, DispatchUncertain, Journal, Rejected, Target, WorkflowPolicy
from broker_github import GitHub

SOURCE_SHA = "a" * 40
PLATFORM_SHA = "b" * 40
DEFINITION = json.dumps({
    "schema_version": 1, "project": "example-staging", "pool": "local", "network": "mc-workloads",
    "root_size_gib": 20, "limits": {"virtual_machines": 2, "cpu": 4, "memory_gib": 6, "disk_gib": 60},
}).encode()


def workflow(repository, repository_id, file, environment, sha):
    return WorkflowPolicy(
        repository_id=repository_id, repository_owner_id="10", repository=repository,
        workflow_ref=f"{repository}/.github/workflows/{file}@refs/heads/main",
        ref="refs/heads/main", environment=environment, event_names=("workflow_dispatch",),
        workflow_shas=(sha,),
    )


def claims(policy, run_id):
    return {
        "repository": policy.repository, "repository_id": policy.repository_id,
        "repository_owner_id": policy.repository_owner_id, "workflow_ref": policy.workflow_ref,
        "ref": policy.ref, "environment": policy.environment, "workflow_sha": policy.workflow_shas[0],
        "sha": policy.workflow_shas[0], "runner_environment": "github-hosted", "event_name": "workflow_dispatch",
        "run_id": run_id, "run_attempt": "1",
    }


class FakeGitHub:
    def __init__(self):
        self.dispatches = []
        self.definition = DEFINITION
        self.outcome = None
        self.stale = False
        self.uncertain = False
        self.installed = True

    def verify_source_installation(self, target):
        if not self.installed:
            raise Rejected("403 Forbidden", "Repository is outside the Source Read installation")

    def read_source(self, target, source_claims, sha):
        return self.definition

    def dispatch(self, request_id):
        self.dispatches.append(request_id)
        if self.uncertain:
            raise DispatchUncertain()
        return str(100 + len(self.dispatches))

    def verify_current(self, target, sha):
        if self.stale:
            raise Rejected("409 Conflict", "Source revision is no longer current")

    def platform_outcome(self, request):
        return self.outcome


class BrokerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        source = workflow("example/gaspeep", "20", "staging.yml", "bootstrap", SOURCE_SHA)
        platform = workflow("example/devsetups", "21", "bootstrap.yml", "broker", PLATFORM_SHA)
        target = Target(
            source, "staging", "deploy/microcloud/projects/staging.yml", "microcloud-gaspeep-staging",
            json.loads((BOOTSTRAP_DIR / "project-policy.example.json").read_text()),
        )
        self.github = FakeGitHub()
        self.source = claims(source, "50")
        self.platform = claims(platform, "101")
        self.broker = Broker(
            lambda token: {"source": self.source, "platform": self.platform}[token],
            Journal(Path(temporary.name) / "requests.db"), [target], platform, self.github,
        )

    def submit(self, source=None):
        return self.broker.submit(source or self.source, {"environment": "staging", "sha": SOURCE_SHA})

    def test_automatic_enrollment_requires_pinned_workflow_and_live_installation(self):
        policy = EnrollmentPolicy(
            "10", ".github/workflows/staging.yml", "refs/heads/main", "bootstrap",
            ("workflow_dispatch",), "example/platform/.github/workflows/request.yml@refs/tags/v1",
            PLATFORM_SHA, "microcloud-staging", "deploy/microcloud/projects/staging.yml",
            json.loads((BOOTSTRAP_DIR / "project-policy.example.json").read_text()), {},
        )
        self.broker.enrollment = policy
        self.broker.targets = {}
        self.github.definition = DEFINITION.replace(b"example-staging", b"repo-20-staging")
        source = {**self.source, "job_workflow_ref": policy.reusable_workflow, "job_workflow_sha": PLATFORM_SHA}
        body = {"environment": policy.environment, "sha": SOURCE_SHA}
        for invalid in (self.source, {**source, "job_workflow_sha": SOURCE_SHA},
                        {**source, "repository_owner_id": "11"}):
            with self.assertRaises(Rejected):
                self.broker.submit(invalid, body)
        self.github.installed = False
        with self.assertRaises(Rejected):
            self.broker.submit(source, body)
        self.assertEqual(self.github.dispatches, [])
        self.github.installed = True
        request = self.broker.submit(source, body)
        self.assertEqual(request["runner_label"], "microcloud-repo-20-staging")
        self.assertEqual(self.broker.submit(source, body)["request_id"], request["request_id"])
        self.github.installed = False
        for operation in (
            lambda: self.broker.submit(source, body),
            lambda: self.broker.status(source, request["request_id"]),
            lambda: self.broker.platform_request(self.platform, request["request_id"], "claim", {}),
        ):
            with self.assertRaisesRegex(Rejected, "Source Read installation"):
                operation()

    def test_duplicate_request_never_dispatches_twice(self):
        request = self.submit()
        self.assertEqual(request, self.submit())
        self.assertEqual([request["request_id"]], self.github.dispatches)
        self.assertEqual(hashlib.sha256(DEFINITION).hexdigest(), request["definition_digest"])
        self.assertNotIn("definition_base64", request)

    def test_wrong_repo_ref_revision_or_environment_is_denied(self):
        for name, value in [
            ("repository_id", "5"), ("repository_owner_id", "9"), ("ref", "refs/pull/1/merge"),
            ("workflow_sha", PLATFORM_SHA), ("environment", "production"), ("runner_environment", "self-hosted"),
        ]:
            with self.subTest(name=name), self.assertRaises(Rejected):
                self.submit({**self.source, name: value})
        self.assertEqual([], self.github.dispatches)

    def test_wrong_definition_is_rejected_before_dispatch(self):
        self.github.definition = DEFINITION.replace(b'"local"', b'"other"')
        with self.assertRaisesRegex(Rejected, "platform policy"):
            self.submit()
        self.assertEqual([], self.github.dispatches)

    def test_only_exact_run_can_claim_and_only_completed_run_succeeds(self):
        request_id = self.submit()["request_id"]
        with self.assertRaises(Rejected):
            self.broker.platform_request({**self.platform, "run_id": "102"}, request_id, "claim", {})
        claimed = self.broker.platform_request(self.platform, request_id, "claim", {})
        self.assertEqual("running", claimed["status"])
        self.assertIn("definition_base64", claimed)
        self.broker.platform_request(self.platform, request_id, "finish", {"status": "succeeded", "stage": "ready"})
        self.assertEqual("running", self.broker.status(self.source, request_id)["status"])
        self.github.outcome = "success"
        self.assertEqual("succeeded", self.broker.status(self.source, request_id)["status"])

    def test_cancelled_run_without_finalizer_releases_target(self):
        request_id = self.submit()["request_id"]
        self.broker.platform_request(self.platform, request_id, "claim", {})
        self.github.outcome = "cancelled"
        self.assertEqual("failed", self.broker.status(self.source, request_id)["status"])
        self.assertEqual("platform_conclusion", self.broker.journal.get(request_id)["stage"])
        second = self.submit({**self.source, "run_id": "51"})["request_id"]
        self.broker.platform_request({**self.platform, "run_id": "102"}, second, "claim", {})

    def test_superseded_request_fails_closed(self):
        request_id = self.submit()["request_id"]
        self.github.stale = True
        with self.assertRaisesRegex(Rejected, "no longer current"):
            self.broker.platform_request(self.platform, request_id, "claim", {})

    def test_claim_serializes_requests_for_same_target(self):
        first = self.submit()["request_id"]
        second = self.submit({**self.source, "run_id": "51"})["request_id"]
        self.broker.platform_request(self.platform, first, "claim", {})
        with self.assertRaisesRegex(Rejected, "target busy"):
            self.broker.platform_request({**self.platform, "run_id": "102"}, second, "claim", {})

    def test_uncertain_dispatch_does_not_auto_retry(self):
        self.github.uncertain = True
        first = self.submit()
        self.assertEqual("dispatch_uncertain", first["stage"])
        self.assertIsNone(first["platform_run_id"])
        self.assertEqual(first, self.submit())
        self.assertEqual(1, len(self.github.dispatches))

    def test_wsgi_rejects_duplicate_fields_and_cross_run_status(self):
        raw = b'{"environment":"dev","environment":"staging","sha": "' + SOURCE_SHA.encode() + b'"}'
        request = {
            "HTTP_AUTHORIZATION": "Bearer source", "REQUEST_METHOD": "POST", "PATH_INFO": "/v1/requests",
            "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(raw)), "wsgi.input": io.BytesIO(raw),
        }
        statuses = []
        self.broker(request, lambda status, headers: statuses.append(status))
        self.assertEqual(["400 Bad Request"], statuses)
        request_id = self.submit()["request_id"]
        with self.assertRaisesRegex(Rejected, "Request not found"):
            self.broker.status({**self.source, "run_attempt": "2"}, request_id)


class DispatchTests(unittest.TestCase):
    def test_dispatch_accepts_unprotected_main_only_at_an_approved_revision(self):
        policy = workflow("example/devsetups", "21", "bootstrap.yml", "broker", PLATFORM_SHA)
        installation = SimpleNamespace(token=lambda repo_id, permissions: "token")
        github = GitHub({}, installation, policy, "bootstrap.yml")
        metadata = {"id": 21, "owner": {"id": 10}, "visibility": "private"}
        with patch("broker_github.api_request", side_effect=[
            metadata, {"protected": False, "commit": {"sha": PLATFORM_SHA}}, {"workflow_run_id": 101},
        ]) as api:
            self.assertEqual(github.dispatch("a" * 32), "101")
            self.assertEqual(api.call_args.args[2]["ref"], "main")
        with patch("broker_github.api_request", side_effect=[
            metadata, {"protected": False, "commit": {"sha": SOURCE_SHA}},
        ]):
            with self.assertRaisesRegex(Rejected, "revision is not approved"):
                github.dispatch("a" * 32)

    def test_source_requires_the_current_main_commit(self):
        policy = workflow("example/gaspeep", "20", "staging.yml", "bootstrap", SOURCE_SHA)
        with patch("broker_github.api_request", return_value={
            "protected": False, "commit": {"sha": SOURCE_SHA},
        }) as api:
            GitHub.compare_ref(policy, "token", SOURCE_SHA)
            with self.assertRaisesRegex(Rejected, "no longer current"):
                GitHub.compare_ref(policy, "token", PLATFORM_SHA)
            with self.assertRaisesRegex(Rejected, "must be main"):
                GitHub.compare_ref(replace(policy, ref="refs/heads/demo"), "token", SOURCE_SHA)
            self.assertEqual(api.call_count, 2)

    def test_public_platform_repo_cannot_dispatch(self):
        policy = workflow("example/devsetups", "21", "bootstrap.yml", "broker", PLATFORM_SHA)
        installation = SimpleNamespace(token=lambda repo_id, permissions: "token")
        github = GitHub({}, installation, policy, "bootstrap.yml")
        metadata = {"id": 21, "owner": {"id": 10}, "visibility": "public"}
        with patch("broker_github.api_request", return_value=metadata) as api:
            with self.assertRaisesRegex(Rejected, "must be private"):
                github.dispatch("a" * 32)
        api.assert_called_once_with("/repos/example/devsetups", "token")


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
