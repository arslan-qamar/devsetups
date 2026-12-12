"""Broker for GitHub-hosted project bootstrap requests."""

import json
import logging
import re
from dataclasses import dataclass, replace

import jwt

from project_definition import unique_fields

ISSUER = "https://token.actions.githubusercontent.com"
MAIN_REF = "refs/heads/main"
SHA = re.compile(r"[0-9a-f]{40}")
RUN_ID = re.compile(r"[1-9][0-9]{0,19}")
MAX_BODY = 4096
LOG = logging.getLogger(__name__)
REPOSITORY = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+")


class Rejected(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


@dataclass(frozen=True)
class WorkflowPolicy:
    repository_id: str
    repository_owner_id: str
    repository: str
    workflow_ref: str
    ref: str
    environment: str
    event_names: tuple[str, ...]
    workflow_shas: tuple[str, ...]

    def authorize(self, claims):
        expected = {
            "repository_id": self.repository_id,
            "repository_owner_id": self.repository_owner_id,
            "repository": self.repository,
            "workflow_ref": self.workflow_ref,
            "ref": self.ref,
            "environment": self.environment,
            "runner_environment": "github-hosted",
        }
        if any(claims.get(key) != value for key, value in expected.items()):
            return False
        if claims.get("event_name") not in self.event_names:
            return False
        if claims.get("workflow_sha") not in self.workflow_shas:
            return False
        return all(
            isinstance(claims.get(key), str) and RUN_ID.fullmatch(claims[key])
            for key in ("run_id", "run_attempt")
        )


@dataclass(frozen=True)
class Target:
    workflow: WorkflowPolicy
    environment: str
    definition_path: str
    project_policy: dict


@dataclass(frozen=True)
class EnrollmentPolicy:
    owner_id: str
    caller_workflow: str
    ref: str
    job_environment: str
    event_names: tuple[str, ...]
    reusable_workflow: str
    reusable_sha: str
    environment: str
    definition_path: str
    project_policy: dict

    def __post_init__(self):
        if (not RUN_ID.fullmatch(self.owner_id) or not SHA.fullmatch(self.reusable_sha) or
                self.environment != "microcloud-staging" or self.ref != MAIN_REF):
            raise ValueError("Invalid automatic source enrollment policy")

    def target(self, repository_id, repository, environment):
        if (environment != self.environment or not isinstance(repository_id, str) or
                not RUN_ID.fullmatch(repository_id) or not isinstance(repository, str) or
                not REPOSITORY.fullmatch(repository)):
            raise Rejected("403 Forbidden", "Repository is outside enrollment policy")
        project = f"repo-{repository_id}-staging"
        workflow = WorkflowPolicy(
            repository_id, self.owner_id, repository, f"{repository}/{self.caller_workflow}@{self.ref}",
            self.ref, self.job_environment, self.event_names, (),
        )
        return Target(workflow, environment, self.definition_path,
                      {**self.project_policy, "project": project})

    def authorize(self, claims, environment):
        target = self.target(claims.get("repository_id"), claims.get("repository"), environment)
        workflow_sha = claims.get("workflow_sha")
        if (claims.get("job_workflow_sha") != self.reusable_sha or
                claims.get("job_workflow_ref") != self.reusable_workflow or
                not isinstance(workflow_sha, str) or not SHA.fullmatch(workflow_sha)):
            LOG.warning("Rejected reusable workflow ref=%r revision=%r",
                        str(claims.get("job_workflow_ref"))[:300], str(claims.get("job_workflow_sha"))[:80])
            raise Rejected("403 Forbidden", "Reusable request workflow is outside enrollment policy")
        if not replace(target.workflow, workflow_shas=(workflow_sha,)).authorize(claims):
            raise Rejected("403 Forbidden", "Caller is outside reusable workflow policy")
        return target


class GitHubOIDC:
    def __init__(self, audience):
        if not audience:
            raise ValueError("OIDC audience is required")
        self.audience = audience
        self.jwks = jwt.PyJWKClient(ISSUER + "/.well-known/jwks", timeout=5)

    def __call__(self, token):
        try:
            if jwt.get_unverified_header(token).get("alg") != "RS256":
                raise jwt.InvalidAlgorithmError()
            key = self.jwks.get_signing_key_from_jwt(token)
            return jwt.decode(
                token,
                key.key,
                algorithms=["RS256"],
                issuer=ISSUER,
                audience=self.audience,
                options={"require": ["exp", "iat", "nbf", "sub"], "strict_aud": True},
            )
        except jwt.PyJWKClientConnectionError as exc:
            raise Rejected("503 Service Unavailable", "OIDC keys unavailable") from exc
        except jwt.PyJWTError as exc:
            raise Rejected("401 Unauthorized", "Invalid OIDC token") from exc


class Broker:
    def __init__(self, oidc, github, enrollment, direct_lxd):
        self.oidc = oidc
        self.github = github
        self.enrollment = enrollment
        self.direct_lxd = direct_lxd

    def route(self, environ):
        if environ["REQUEST_METHOD"] != "POST" or environ["PATH_INFO"] != "/v1/lxd/enroll":
            raise Rejected("404 Not Found", "Unknown endpoint")
        auth = environ.get("HTTP_AUTHORIZATION", "")
        if not auth.startswith("Bearer ") or len(auth) > 16384:
            raise Rejected("401 Unauthorized", "Bearer token required")
        return self.direct_lxd.enroll(self, self.oidc(auth[7:]), read_body(environ))

    def __call__(self, environ, start_response):
        try:
            result = self.route(environ)
            status = "200 OK"
        except Rejected as exc:
            if exc.status == "403 Forbidden":
                LOG.warning("Bootstrap policy denied request: %s", exc)
            result = {"error": str(exc)}
            status = exc.status
        payload = json.dumps(result).encode()
        start_response(status, [
            ("Content-Type", "application/json"),
            ("Cache-Control", "no-store"),
            ("Content-Length", str(len(payload))),
        ])
        return [payload]


def read_body(environ):
    if environ.get("CONTENT_TYPE", "").split(";")[0] != "application/json":
        raise Rejected("415 Unsupported Media Type", "Expected JSON")
    try:
        length = int(environ.get("CONTENT_LENGTH", ""))
        if not 0 < length <= MAX_BODY:
            raise ValueError()
        body = json.loads(environ["wsgi.input"].read(length), object_pairs_hook=unique_fields)
        if not isinstance(body, dict):
            raise ValueError()
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise Rejected("400 Bad Request", "Invalid request body") from exc
    return body
