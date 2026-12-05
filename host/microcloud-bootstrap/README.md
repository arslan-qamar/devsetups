# MicroCloud project bootstrap

The platform accepts a versioned, declarative project definition from an approved
application repository. The existing host playbook remains the owner of live
project reconciliation during adoption.

## Review an application project

Application definitions use strict JSON syntax, including when stored at a
`.yml` path. A platform operator maintains the independent project policy.
`project-policy.example.json` shows the allowed resource names, quota ceilings
and cluster targeting setting. The application cannot configure LXD
restrictions directly.

After obtaining the definition from an approved full commit SHA, use its
recorded SHA-256 digest to render the matching Ansible inputs:

```sh
python3 host/microcloud-bootstrap/project_definition.py "$definition" \
  --policy "$platform_policy" --sha256 "$approved_digest"
```

Add `--inspect-lxd` from the verified platform administration context to
compare the existing project and default profile via read-only LXD requests.
It exits with status 2 if it detects drift or the project is missing. Use the
existing platform inventory until the application project has been adopted and
the generated result matches the intended live configuration.

## Prepare runner separation

`host/microcloud-management/bootstrap-runner.yml` installs a repository-scoped
runner service on the management guest using the existing checksummed runner
role. Run it on the freshly provisioned management VM after verifying platform
recovery and selecting a private, trusted repository.
Set `microcloud_bootstrap_repository` to the approved GitHub repository URL
and `microcloud_bootstrap_repository_id` to its immutable numeric ID. The
playbook uses the provisioning controller's authenticated GitHub CLI to verify
both the ID and private visibility.
Use a short-lived operator-issued registration token. Supply provisioning
secrets through a protected store. This playbook installs the runner service.
Its LXD management access and approved workflow should be configured separately
after the execution boundary is verified.
The bootstrap runner disables `NoNewPrivileges` because the snap-confined `lxc`
client relies on `snap-confine`'s setuid transition; ordinary job runners keep
the default hardening.

Before activating GasPeep bootstrap, provision the dedicated VM in
`ci-runners`, complete its network and restricted client identity checks, and
verify GitHub runner group access and readiness from the approved workflow. The
existing management network rules allow LXD API access from the management
guest. Apply and test the separate runner network policy before opening access
from an application runner.

On the pinned LXD 6 release, a restricted client can read the certificate
identities it is entitled to view. The child probe therefore requires its own
certificate to be the only visible entry, rather than expecting
`/1.0/certificates` itself to return 403. Other projects, other identities and
identity creation remain denied.

The 2026-12-05 read-only check found that `arslan-qamar/devsetups` is public,
GitHub reports both current `main` branches as unprotected,
the old GasPeep runner is offline, and the local LXD 6.10.3 member
`arslan-main` has only the `default` project. The `local` pool exists, but
`mc-workloads` was absent from the network list. Verify the intended member
and reconcile platform recovery and network state before scheduling bootstrap.
The existing public repository cannot host the privileged management runner.

The [broker setup](broker.md) describes configuring the private target,
GitHub App installations and request policies.

See the [platform plan](../../docs/plans/2026-12-05-microcloud-project-bootstrap-implementation-plan.md)
and the [host recovery notes](../microcloud-management/README.md).
