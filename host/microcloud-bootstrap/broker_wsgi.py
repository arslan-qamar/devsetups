"""WSGI entry point. Set MICROCLOUD_BROKER_CONFIG to a trusted JSON config file."""

import json
import os
from pathlib import Path

from broker import Broker, EnrollmentPolicy, GitHubOIDC, Journal, Target, WorkflowPolicy, unique_fields
from broker_github import GitHub, Installation


def create_application(config):
    platform = WorkflowPolicy(**config["platform"]["workflow"])
    installations = {}
    targets = []
    enrollment = None
    source_installation = None
    if "enrollment" in config:
        if config.get("sources"):
            raise ValueError("Automatic enrollment and explicit source policies cannot be combined")
        source_installation = Installation(**config["source_installation"])
        enrollment = EnrollmentPolicy(**config["enrollment"])
    for source in config.get("sources", []):
        workflow = WorkflowPolicy(**source["workflow"])
        installation = Installation(**source["installation"])
        existing = installations.setdefault(workflow.repository_id, installation)
        if existing != installation:
            raise ValueError("Conflicting source installations")
        targets.append(Target(workflow=workflow, **source["target"]))
    dispatch = Installation(**config["platform"]["installation"])
    github = GitHub(installations, dispatch, platform, config["platform"]["workflow_id"], source_installation)
    return Broker(GitHubOIDC(config["audience"]), Journal(config["database"]), targets, platform, github, enrollment)


def application(environ, start_response):
    return _application(environ, start_response)


def _load_config():
    file = Path(os.environ["MICROCLOUD_BROKER_CONFIG"])
    return json.loads(file.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)


_application = create_application(_load_config())
