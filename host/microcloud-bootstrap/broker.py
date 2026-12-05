"""Broker for GitHub-hosted project bootstrap requests."""

import base64
import hashlib
import json
import logging
import re
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass, replace

import jwt

from project_definition import render_definition, unique_fields

ISSUER = "https://token.actions.githubusercontent.com"
MAIN_REF = "refs/heads/main"
SHA = re.compile(r"[0-9a-f]{40}")
REQUEST_ID = re.compile(r"[0-9a-f]{32}")
RUN_ID = re.compile(r"[1-9][0-9]{0,19}")
FAILURE_STAGE = re.compile(r"[a-z][a-z0-9_-]{0,39}")
MAX_BODY = 4096
LOG = logging.getLogger(__name__)
REPOSITORY = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+")


class Rejected(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


class DispatchUncertain(Exception):
    """The request may have reached GitHub; allow an operator to recover it."""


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
    runner_label: str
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
    project_aliases: dict

    def __post_init__(self):
        if (not RUN_ID.fullmatch(self.owner_id) or not SHA.fullmatch(self.reusable_sha) or
                self.environment != "microcloud-staging" or self.ref != MAIN_REF or
                len(set(self.project_aliases.values())) != len(self.project_aliases) or
                any(not RUN_ID.fullmatch(key) or not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", value)
                    or value.startswith("repo-") or value in {"default", "ci-runners"}
                    for key, value in self.project_aliases.items())):
            raise ValueError("Invalid automatic source enrollment policy")

    def target(self, repository_id, repository, environment):
        if (environment != self.environment or not isinstance(repository_id, str) or
                not RUN_ID.fullmatch(repository_id) or not isinstance(repository, str) or
                not REPOSITORY.fullmatch(repository)):
            raise Rejected("403 Forbidden", "Repository is outside enrollment policy")
        project = self.project_aliases.get(repository_id, f"repo-{repository_id}-staging")
        workflow = WorkflowPolicy(
            repository_id, self.owner_id, repository, f"{repository}/{self.caller_workflow}@{self.ref}",
            self.ref, self.job_environment, self.event_names, (),
        )
        return Target(workflow, environment, self.definition_path, f"microcloud-{project}",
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


class Journal:
    def __init__(self, path):
        self.path = path
        with closing(self.connect()) as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS requests (
                    request_id TEXT PRIMARY KEY,
                    repository_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    run_attempt TEXT NOT NULL,
                    environment TEXT NOT NULL,
                    sha TEXT NOT NULL,
                    definition_digest TEXT NOT NULL,
                    definition_base64 TEXT NOT NULL,
                    source_repository TEXT NOT NULL,
                    definition_path TEXT NOT NULL,
                    runner_label TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    platform_run_id TEXT,
                    platform_run_attempt TEXT,
                    stage TEXT,
                    UNIQUE (repository_id, run_id, run_attempt, environment)
                )
            """)
            connection.commit()

    def connect(self):
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        return connection

    def existing(self, identity, environment):
        with closing(self.connect()) as connection:
            row = connection.execute(
                """
                SELECT * FROM requests WHERE repository_id = ? AND run_id = ?
                AND run_attempt = ? AND environment = ?
                """,
                (*identity, environment),
            ).fetchone()
        return None if row is None else dict(row)

    def reserve(self, identity, record):
        with closing(self.connect()) as connection, connection:
            columns = (
                "request_id", "repository_id", "run_id", "run_attempt", "environment",
                "sha", "definition_digest", "definition_base64", "source_repository", "definition_path", "runner_label",
            )
            cursor = connection.execute(
                """
                INSERT INTO requests (
                    request_id, repository_id, run_id, run_attempt, environment, sha,
                    definition_digest, definition_base64, source_repository, definition_path, runner_label
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repository_id, run_id, run_attempt, environment) DO NOTHING
                """,
                tuple(record[column] for column in columns),
            )
            stored = connection.execute(
                """
                SELECT * FROM requests WHERE repository_id = ? AND run_id = ?
                AND run_attempt = ? AND environment = ?
                """,
                (*identity, record["environment"]),
            ).fetchone()
            if stored["sha"] != record["sha"] or stored["definition_digest"] != record["definition_digest"]:
                raise Rejected("409 Conflict", "Run already requested a different revision")
            return dict(stored), cursor.rowcount == 1

    def get(self, request_id):
        with closing(self.connect()) as connection:
            row = connection.execute("SELECT * FROM requests WHERE request_id = ?", (request_id,)).fetchone()
        if row is None:
            raise Rejected("404 Not Found", "Request not found")
        return dict(row)

    def bind(self, request_id, run_id):
        with closing(self.connect()) as connection, connection:
            connection.execute(
                "UPDATE requests SET platform_run_id = ? WHERE request_id = ? AND platform_run_id IS NULL",
                (run_id, request_id),
            )

    def record_dispatch_failure(self, request_id, status, stage):
        with closing(self.connect()) as connection, connection:
            connection.execute(
                "UPDATE requests SET status = ?, stage = ? WHERE request_id = ?",
                (status, stage, request_id),
            )

    def reconcile_conclusion(self, request_id, run_id, run_attempt):
        with closing(self.connect()) as connection, connection:
            connection.execute(
                """
                UPDATE requests SET status = 'failed', stage = 'platform_conclusion'
                WHERE request_id = ? AND platform_run_id = ?
                AND COALESCE(platform_run_attempt, '1') = ? AND status != 'failed'
                """,
                (request_id, run_id, run_attempt),
            )

    def claim(self, request, run_attempt):
        with closing(self.connect()) as connection, connection:
            cursor = connection.execute(
                """
                UPDATE requests SET status = 'running', platform_run_attempt = ?, stage = NULL
                WHERE request_id = ? AND status = 'pending'
                AND NOT EXISTS (
                    SELECT 1 FROM requests AS active WHERE active.status = 'running'
                    AND active.repository_id = requests.repository_id AND active.environment = requests.environment
                )
                """,
                (run_attempt, request["request_id"]),
            )
            if cursor.rowcount != 1:
                raise Rejected("409 Conflict", "Request already claimed or target busy")

    def finish(self, request, run_attempt, status, stage):
        with closing(self.connect()) as connection, connection:
            cursor = connection.execute(
                """
                UPDATE requests SET status = ?, stage = ? WHERE request_id = ?
                AND status = 'running' AND platform_run_attempt = ?
                """,
                (status, stage, request["request_id"], run_attempt),
            )
            if cursor.rowcount != 1:
                raise Rejected("409 Conflict", "Request has no active claim for this attempt")


class Broker:
    def __init__(self, oidc, journal, targets, platform, github, enrollment=None):
        self.oidc = oidc
        self.journal = journal
        self.targets = {(target.workflow.repository_id, target.environment): target for target in targets}
        if len(self.targets) != len(targets):
            raise ValueError("Duplicate repository/environment policy")
        self.platform = platform
        self.github = github
        self.enrollment = enrollment

    def target(self, claims, environment):
        if self.enrollment is not None:
            target = self.enrollment.authorize(claims, environment)
            self.github.verify_source_installation(target)
            return target
        target = self.targets.get((claims.get("repository_id"), environment))
        if target is None or not target.workflow.authorize(claims):
            raise Rejected("403 Forbidden", "Workflow is outside target policy")
        return target

    def submit(self, claims, body):
        if set(body) != {"environment", "sha"} or not isinstance(body["environment"], str):
            raise Rejected("400 Bad Request", "Expected environment and sha")
        sha = body["sha"]
        if not isinstance(sha, str) or not SHA.fullmatch(sha) or claims.get("sha") != sha:
            raise Rejected("400 Bad Request", "Expected authenticated full commit SHA")
        target = self.target(claims, body["environment"])
        identity = (target.workflow.repository_id, claims["run_id"], claims["run_attempt"])
        existing = self.journal.existing(identity, target.environment)
        if existing is not None:
            if existing["sha"] != sha:
                raise Rejected("409 Conflict", "Run already requested a different revision")
            return self.public(existing)
        definition = self.github.read_source(target, claims, sha)
        digest = hashlib.sha256(definition).hexdigest()
        try:
            render_definition(definition, target.project_policy, digest)
        except (ValueError, KeyError, TypeError, RecursionError) as exc:
            raise Rejected("422 Unprocessable Content", "Project definition violates platform policy") from exc
        request, created = self.journal.reserve(identity, {
            "request_id": uuid.uuid4().hex,
            "repository_id": identity[0],
            "run_id": identity[1],
            "run_attempt": identity[2],
            "environment": target.environment,
            "sha": sha,
            "definition_digest": digest,
            "definition_base64": base64.b64encode(definition).decode("ascii"),
            "source_repository": target.workflow.repository,
            "definition_path": target.definition_path,
            "runner_label": target.runner_label,
        })
        if created:
            request_id = request["request_id"]
            try:
                run_id = self.github.dispatch(request_id)
                if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
                    raise DispatchUncertain()
                self.journal.bind(request_id, run_id)
            except DispatchUncertain:
                self.journal.record_dispatch_failure(request_id, "pending", "dispatch_uncertain")
            except Rejected:
                self.journal.record_dispatch_failure(request_id, "failed", "dispatch_policy")
            request = self.journal.get(request_id)
        return self.public(request)

    def status(self, claims, request_id):
        request = self.journal.get(request_id)
        self.target(claims, request["environment"])
        keys = ("repository_id", "run_id", "run_attempt")
        if any(claims.get(key) != request[key] for key in keys):
            raise Rejected("404 Not Found", "Request not found")
        if request["platform_run_id"] and request["status"] != "failed":
            outcome = self.github.platform_outcome(request)
            if outcome is not None and (outcome != "success" or request["status"] != "succeeded"):
                latest = self.journal.get(request_id)
                if outcome != "success" or latest["status"] != "succeeded":
                    self.journal.reconcile_conclusion(
                        request_id, request["platform_run_id"], request["platform_run_attempt"] or "1"
                    )
                request = self.journal.get(request_id)
            elif outcome is None and request["status"] == "succeeded":
                return self.public({**request, "status": "running", "stage": "awaiting_conclusion"})
        return self.public(request)

    @staticmethod
    def public(request):
        return {key: value for key, value in request.items() if key not in {"source_repository", "definition_path", "definition_base64"}}

    def platform_request(self, claims, request_id, operation, body):
        if not self.platform.authorize(claims):
            raise Rejected("403 Forbidden", "Workflow is outside platform policy")
        request = self.journal.get(request_id)
        if request["platform_run_id"] is None:
            raise Rejected("409 Conflict", "Dispatch has not been correlated")
        if claims["run_id"] != request["platform_run_id"]:
            raise Rejected("404 Not Found", "Request not found")
        if operation == "claim":
            if body:
                raise Rejected("400 Bad Request", "Expected an empty object")
            target = (self.enrollment.target(request["repository_id"], request["source_repository"], request["environment"])
                      if self.enrollment else self.targets.get((request["repository_id"], request["environment"])))
            if target is None:
                raise Rejected("403 Forbidden", "Target policy has been removed")
            if (target.definition_path, target.runner_label) != (request["definition_path"], request["runner_label"]):
                raise Rejected("403 Forbidden", "Target mapping has changed")
            if self.enrollment:
                self.github.verify_source_installation(target)
            try:
                render_definition(
                    base64.b64decode(request["definition_base64"], validate=True),
                    target.project_policy,
                    request["definition_digest"],
                )
            except (ValueError, KeyError, TypeError, RecursionError) as exc:
                raise Rejected("422 Unprocessable Content", "Stored definition violates current policy") from exc
            self.github.verify_current(target, request["sha"])
            self.journal.claim(request, claims["run_attempt"])
            return {**self.journal.get(request_id), "project_policy": target.project_policy}
        elif operation == "finish":
            if set(body) != {"status", "stage"} or body["status"] not in ("succeeded", "failed"):
                raise Rejected("400 Bad Request", "Expected terminal status and stage")
            if not isinstance(body["stage"], str) or not FAILURE_STAGE.fullmatch(body["stage"]):
                raise Rejected("400 Bad Request", "Invalid stage")
            self.journal.finish(request, claims["run_attempt"], body["status"], body["stage"])
        return self.journal.get(request_id)

    def route(self, environ):
        auth = environ.get("HTTP_AUTHORIZATION", "")
        if not auth.startswith("Bearer ") or len(auth) > 16384:
            raise Rejected("401 Unauthorized", "Bearer token required")
        claims = self.oidc(auth[7:])
        method = environ["REQUEST_METHOD"]
        path = environ["PATH_INFO"]
        if method == "POST" and path == "/v1/requests":
            return self.submit(claims, read_body(environ))
        parts = path.split("/")
        if method == "GET" and parts[:3] == ["", "v1", "requests"] and len(parts) == 4:
            if REQUEST_ID.fullmatch(parts[3]):
                return self.status(claims, parts[3])
        if parts[:4] == ["", "v1", "platform", "requests"] and len(parts) in (5, 6):
            if REQUEST_ID.fullmatch(parts[4]):
                if method == "GET" and len(parts) == 5:
                    return self.platform_request(claims, parts[4], None, None)
                if method == "POST" and len(parts) == 6 and parts[5] in {"claim", "finish"}:
                    return self.platform_request(claims, parts[4], parts[5], read_body(environ))
        raise Rejected("404 Not Found", "Unknown endpoint")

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
