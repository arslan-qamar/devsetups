"""WSGI entry point. Set MICROCLOUD_BROKER_CONFIG to a trusted JSON config file."""

import json
import os
from pathlib import Path

from broker import Broker, EnrollmentPolicy, GitHubOIDC, unique_fields
from broker_github import App, GitHub
from direct_lxd import DirectLXD


def create_application(config):
    source = config["source_installation"]
    github = GitHub(App(app_id=source["app_id"], key_path=source["key_path"]))
    enrollment_options = dict(config["enrollment"])
    enrollment_options.pop("caller_workflow", None)
    enrollment = EnrollmentPolicy(**enrollment_options)
    direct = DirectLXD(config["direct_lxd"], Path(os.environ["CREDENTIALS_DIRECTORY"]),
                       Path("/var/lib/microcloud-bootstrap"))
    return Broker(GitHubOIDC(config["audience"]), github, enrollment, direct)


def application(environ, start_response):
    return _application(environ, start_response)


def _load_config():
    file = Path(os.environ["MICROCLOUD_BROKER_CONFIG"])
    return json.loads(file.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)


_application = create_application(_load_config())
