"""GitHub App operations used by the bootstrap broker."""

import base64
import binascii
import json
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.error import URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

import jwt

from broker import MAIN_REF, DispatchUncertain, Rejected

API = "https://api.github.com"
API_VERSION = "2026-03-10"
MAX_DEFINITION = 16384
MAX_RESPONSE = 1048576


class GitHubError(Exception):
    pass


class RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def api_request(path, token, body=None):
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": "devsetups-microcloud-bootstrap",
    }
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    try:
        with build_opener(RejectRedirects()).open(Request(API + path, data=data, headers=headers), timeout=10) as response:
            raw = response.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                raise GitHubError("GitHub response exceeds size limit")
            result = json.loads(raw) if raw else {}
            if not isinstance(result, dict):
                raise GitHubError("Unexpected GitHub response")
            return result
    except (URLError, OSError, ValueError) as exc:
        raise GitHubError("GitHub API request failed") from exc


@dataclass(frozen=True)
class Installation:
    app_id: str
    installation_id: int
    key_path: str

    def app_token(self):
        now = int(time.time())
        try:
            key = Path(self.key_path).read_bytes()
            return jwt.encode(
                {"iat": now - 30, "exp": now + 240, "iss": self.app_id},
                key,
                algorithm="RS256",
            )
        except (OSError, jwt.PyJWTError, ValueError) as exc:
            raise GitHubError("Unable to mint App JWT") from exc

    def token(self, repository_id, permissions):
        response = api_request(
            f"/app/installations/{self.installation_id:d}/access_tokens",
            self.app_token(),
            {"repository_ids": [int(repository_id)], "permissions": permissions},
        )
        token = response.get("token")
        if not isinstance(token, str) or not token:
            raise GitHubError("GitHub supplied no installation token")
        return token


class GitHub:
    def __init__(self, source_installations, dispatch_installation, platform, workflow_id,
                 enrollment_installation=None):
        self.source_installations = source_installations
        self.dispatch_installation = dispatch_installation
        self.platform = platform
        self.workflow_id = workflow_id
        self.enrollment_installation = enrollment_installation

    def source_installation(self, repository_id):
        return self.enrollment_installation or self.source_installations[repository_id]

    def verify_source_installation(self, target):
        policy = target.workflow
        try:
            installation = self.source_installation(policy.repository_id)
            repository = quote(policy.repository, safe="/")
            selected = api_request(f"/repos/{repository}/installation", installation.app_token())
            if (selected.get("id") != installation.installation_id or
                    selected.get("repository_selection") != "selected" or selected.get("suspended_at") or
                    str((selected.get("account") or {}).get("id")) != policy.repository_owner_id):
                raise Rejected("403 Forbidden", "Expected the trusted selected-repositories installation")
            token = installation.token(
                policy.repository_id, {"contents": "read"}
            )
            repositories = api_request("/installation/repositories?per_page=2", token)
        except GitHubError as exc:
            raise Rejected("403 Forbidden", "Repository could not be verified in the Source Read installation") from exc
        entries = repositories.get("repositories", [])
        if (repositories.get("total_count") != 1 or len(entries) != 1 or
                str(entries[0].get("id")) != policy.repository_id or
                str((entries[0].get("owner") or {}).get("id")) != policy.repository_owner_id or
                entries[0].get("full_name") != policy.repository):
            raise Rejected("403 Forbidden", "Repository is outside the Source Read installation")

    def read_source(self, target, claims, sha):
        policy = target.workflow
        installation = self.source_installation(policy.repository_id)
        repository = quote(policy.repository, safe="/")
        path = quote(target.definition_path, safe="/")
        run_id = claims["run_id"]
        attempt = claims["run_attempt"]
        try:
            token = installation.token(policy.repository_id, {"contents": "read", "actions": "read"})
            run = api_request(f"/repos/{repository}/actions/runs/{run_id}/attempts/{attempt}", token)
            if (
                str((run.get("repository") or {}).get("id")) != policy.repository_id
                or str((run.get("head_repository") or {}).get("id")) != policy.repository_id
                or str(run.get("id")) != run_id
                or str(run.get("run_attempt")) != attempt
                or run.get("event") != claims["event_name"]
                or run.get("head_sha") != sha
            ):
                raise Rejected("403 Forbidden", "Source run metadata does not match policy")
            self.compare_ref(policy, token, sha)
            params = urlencode({"ref": sha})
            result = api_request(f"/repos/{repository}/contents/{path}?{params}", token)
            if (
                result.get("type") != "file" or result.get("path") != target.definition_path
                or result.get("encoding") != "base64" or not isinstance(result.get("content"), str)
                or type(result.get("size")) is not int or not 0 < result["size"] <= MAX_DEFINITION
            ):
                raise Rejected("422 Unprocessable Content", "Project definition is not a supported file")
            definition = base64.b64decode("".join(result["content"].splitlines()), validate=True)
            if len(definition) != result["size"]:
                raise Rejected("422 Unprocessable Content", "Project definition size mismatch")
            return definition
        except binascii.Error as exc:
            raise Rejected("422 Unprocessable Content", "Invalid project definition encoding") from exc
        except GitHubError as exc:
            raise Rejected("503 Service Unavailable", "Unable to verify source revision") from exc

    @staticmethod
    def compare_ref(policy, token, sha):
        repository = quote(policy.repository, safe="/")
        if policy.ref != MAIN_REF:
            raise Rejected("403 Forbidden", "Source branch must be main")
        current = api_request(f"/repos/{repository}/branches/main", token)
        if (current.get("commit") or {}).get("sha") != sha:
            raise Rejected("409 Conflict", "Source revision is no longer current")

    def verify_current(self, target, sha):
        policy = target.workflow
        try:
            token = self.source_installation(policy.repository_id).token(
                policy.repository_id, {"contents": "read"}
            )
            self.compare_ref(policy, token, sha)
        except GitHubError as exc:
            raise Rejected("503 Service Unavailable", "Unable to verify source revision") from exc

    def verify_platform_repository(self, repo, token):
        metadata = api_request(f"/repos/{repo}", token)
        if (
            str(metadata.get("id")) != self.platform.repository_id
            or str((metadata.get("owner") or {}).get("id")) != self.platform.repository_owner_id
            or metadata.get("visibility") != "private"
        ):
            raise Rejected("403 Forbidden", "Platform repository must be private and match policy")

    def dispatch(self, request_id):
        repo = quote(self.platform.repository, safe="/")
        workflow_id = quote(self.workflow_id, safe="")
        if self.platform.ref != MAIN_REF:
            raise Rejected("403 Forbidden", "Platform branch must be main")
        try:
            token = self.dispatch_installation.token(
                self.platform.repository_id, {"actions": "write", "contents": "read"}
            )
            self.verify_platform_repository(repo, token)
            current = api_request(f"/repos/{repo}/branches/main", token)
            if (current.get("commit") or {}).get("sha") not in self.platform.workflow_shas:
                raise Rejected("403 Forbidden", "Platform workflow revision is not approved")
            run = api_request(
                f"/repos/{repo}/actions/workflows/{workflow_id}/dispatches", token,
                {"ref": "main", "inputs": {"request_id": request_id}},
            )
            return str(run.get("workflow_run_id", ""))
        except GitHubError as exc:
            raise DispatchUncertain() from exc

    def platform_outcome(self, request):
        repo = quote(self.platform.repository, safe="/")
        run_id = request["platform_run_id"]
        attempt = request["platform_run_attempt"] or "1"
        try:
            token = self.dispatch_installation.token(self.platform.repository_id, {"actions": "read"})
            self.verify_platform_repository(repo, token)
            run = api_request(f"/repos/{repo}/actions/runs/{run_id}/attempts/{attempt}", token)
            if (
                str((run.get("repository") or {}).get("id")) != self.platform.repository_id
                or str(run.get("id")) != run_id
                or str(run.get("run_attempt")) != attempt
                or run.get("head_sha") not in self.platform.workflow_shas
                or run.get("event") != "workflow_dispatch"
            ):
                return "invalid"
            if run.get("status") != "completed":
                return None
            return run.get("conclusion") or "invalid"
        except GitHubError as exc:
            raise Rejected("503 Service Unavailable", "Unable to read platform outcome") from exc
