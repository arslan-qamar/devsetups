# MicroCloud request broker

The broker is a WSGI service. Run `broker_wsgi:application` with this directory on the module path, install `requirements.txt`, and set `MICROCLOUD_BROKER_CONFIG` to a reviewed copy of `broker-config.example.json`. Host it behind HTTPS with request limits and rate limiting. Restrict the SQLite database and App key files to the service account. Store and back up the journal on the service's durable local storage. Store the App keys outside the checkout.

## Add repositories through GitHub

Use distinct GitHub Apps for source read and platform dispatch. Install Source
Read with Contents and Actions read on **selected repositories** in the trusted
owner account. Adding a repository to that installation approves it to request
staging under the shared policy. The broker verifies the exact repository and
installation IDs on each request and again when the platform workflow claims
the request. Removing the repository blocks new requests and pending claims.
The Dispatch App has Actions write and Contents read on the private
`arslan-qamar/microcloud-wf` repository only.

The shared policy fixes the caller workflow path, the `main` branch, job
environment, allowed events, definition path, resource names and quota limits.
Each application commits its definition to
`deploy/microcloud/projects/staging.yml`. New projects use
`repo-<repository-id>-staging`, which survives repository renames and prevents a
new repository from inheriting an old name. The sample reserves
`gaspeep-staging` for GasPeep's existing numeric repository ID. This exception
preserves the existing Terraform target and runner label. No per-project
`sources` entries are needed in enrollment mode.

Publish the reusable `request-bootstrap.yml` from the private
`microcloud-wf` checkout under the `microcloud-request-v2` tag. Enable GitHub
Actions sharing with private repositories under the same owner. Record the
SHA of the published ref in `enrollment.reusable_sha`. For an annotated tag,
this is the tag object SHA returned by GitHub's refs API. Verify that the tag
object resolves to the reviewed workflow commit before approving it. The broker requires both
the expected reusable workflow ref and its exact signed SHA. Protect the
release tag from updates. Apps call that reusable workflow from
`.github/workflows/staging-microcloud.yml` on `main`. The reusable
job obtains OIDC using `microcloud-staging-bootstrap` and treats the
application checkout as data. Configure approval and branch rules for the
environment. Source commits can advance without editing the broker policy.
Approval of the platform dispatch workflow still uses its own reviewed SHA.

The reusable job sends its GitHub OIDC bearer token to `POST /v1/requests`
with `{"environment":"microcloud-staging","sha":"<full commit SHA>"}`.
The broker checks GitHub run metadata, the current `main` commit, and the
definition at that commit. It records the resolved mapping and request in
SQLite. The same run attempt can retrieve `GET /v1/requests/<request_id>`.
Duplicates reuse the journal entry.

The platform workflow accepts the opaque `request_id` dispatch input. Its hosted gate uses a separately authorized OIDC identity to inspect `GET /v1/platform/requests/<request_id>` and atomically claim `POST /v1/platform/requests/<request_id>/claim` with `{}`. Claim rechecks revision and project policy. The platform response includes the immutable definition bytes as `definition_base64` and the hex `definition_digest`, plus the resolved `project_policy` on the claim response. A hosted reporting job sends `{"status":"succeeded","stage":"ready"}` only after runner readiness, or sends `{"status":"failed","stage":"<short failure stage>"}` to `POST /v1/platform/requests/<request_id>/finish`. Source polling observes success only once the bound GitHub workflow attempt finishes successfully.

For a queued claim whose dispatch has not been bound, or a busy target, use bounded retry. An ambiguous dispatch is recorded as pending with `dispatch_uncertain`, with no automatic redispatch. Polling releases the target lock when GitHub confirms the bound run failed or was cancelled. If polling stops or GitHub cannot confirm the conclusion, an interrupted platform run can retain its claim. Investigate the exact journal entry and GitHub run before an operator recovery. Automated recovery, expired-run reconciliation, runner readiness and live broker deployment remain rollout work.

Run the broker unit tests with `python3 -m unittest discover -s host/tests -p test_microcloud_bootstrap_broker.py`.

## Publish the HTTPS endpoint

Install and sign in to Cloudflare's `cf` CLI on the provisioning host before
selecting the tunnel option in the MicroCloud setup wizard. Verify the login
with `cf auth whoami`. For a named session, set `CLOUDFLARE_AUTH_PROFILE` to the
profile name. The host script uses the saved login and discovers the account
from the active `lannylabs.com` zone. It uses a clean working directory to
avoid loading project API tokens.

After provisioning the VM, the wizard offers to configure
`https://mc-bootstrap.lannylabs.com`. It prompts for a reviewed broker
configuration, defaulting to `~/.config/microcloud-bootstrap/config.json`.
Prepare it from `broker-config.example.json` with the approved reusable and
platform workflow revisions and a reviewed shared project policy. Preserve the example database path.
The wizard uses the host's Doppler login to read both Apps from `mc-creds/stg`.
It supplies the App installation blocks in a temporary copy of the JSON and
installs the broker on `127.0.0.1:8080` before starting tunnel setup. Doppler
credentials stay on the provisioning host.
To retry after the broker is ready, run
`python3 host/microcloud-management/configure-broker-tunnel.py --private-key ~/.ssh/microcloud-management`
on the provisioning host. Add `--setup-broker` to install or update the broker
first. The script reuses the remotely managed `mc-bootstrap`
tunnel and matching DNS record. It refuses conflicting DNS or ingress and
publishes only after the loopback broker rejects unauthenticated requests and
the connector is ready. It then checks that the same rejection reaches the
caller over HTTPS.

The guest receives only the connector token, via a root-only file read by
the Cloudflare system service. The host firewall permits management guest
TCP 7844 egress to Cloudflare's tunnel edge ranges. For an existing VM,
rerun management provisioning to refresh that firewall rule before setting up
the tunnel. Recreating the VM can reuse the tunnel after signing in on the host.

## Management and child runners

The management VM wizard offers to register the bootstrap runner with the
private platform repository independently of the broker and Cloudflare. It
uses the provisioning host's GitHub CLI login to mint a short-lived token,
installs the trusted local reconciliation code, and checks that GitHub reports
the expected runner online. To register an existing management VM, run:

```sh
python3 host/microcloud-management/configure-broker-tunnel.py --register-runner-only
```

The platform repository's `microcloud-bootstrap.yml` claims the request in a
GitHub-hosted job, then sends the validated claim to the locally installed
reconciler on the management runner. The management job does not check out
application code. A hosted reporting job sends success only after reconciliation
and readiness pass. The broker checks the final GitHub workflow conclusion
before releasing the GasPeep compute job.

For child reconciliation, prepare a named LXD client remote `platform` for the
`microcloud-bootstrap` service user on the management VM, with platform admin
access and verified server trust. On the LXD host, provision the `ci-runners`
project and the isolated runner network and profile. The profile needs one
managed root disk and one isolated NIC with `security.port_isolation=true`.
The reconciler requires `boot.mode=uefi-secureboot` on the VM. Import the reviewed Ubuntu 24.04 VM
image into the storage visible to `ci-runners`, and set the fingerprint.
Verify the host firewall isolation and workloads bridge before enabling
reconciliation. Configure the outbound GitHub, package and LXD HTTPS paths.

Install a reviewed copy of `runner-settings.example.json` on the VM as
`/etc/microcloud-runner-bootstrap/settings.json`. Store it and the dedicated
runner enrollment App key under root ownership, readable by the management
runner group only. The third App needs organization **Self-hosted runners
write** and is independent of the source and dispatch Apps. The child runner
group must allow exactly the private application repository and only its
`staging-microcloud.yml` on `main`. The reconciler checks that policy before
allocating LXD resources. Personal GitHub repositories need the alternate
private deployment repository handoff before using this flow.

The reconciler compares existing resources before using them, creates the child
VM in `ci-runners`, and establishes an LXD identity restricted to the
application project. It checks scoped API access and rejection for default and
runner projects before registering the child and waiting for its expected
GitHub labels and online status. Resolve drift, stale registrations or
certificate mismatches explicitly before retrying.

## GasPeep staging under a personal GitHub account

The dedicated child runner registers directly with the private
`arslan-qamar/gaspeep` repository. The platform settings explicitly approve
the source repository and its immutable GitHub repository and owner IDs.
Keep GasPeep workflow authors trusted with staging infrastructure access.
GitHub repository runner labels route jobs and do not restrict which workflows
in the repository can request the runner.

Use `runner-settings.gaspeep-staging.example.json` for the approved mapping.
Install the separate `deployment-runner` GitHub App on GasPeep using **Only
select repositories**. The management runner uses the App's Administration
write permission on the selected repository to mint a short-lived registration
token. Store the App inputs in `mc-creds/stg` under
`MICROCLOUD_DEPLOYMENT_RUNNER_*` and install the reviewed settings on the
management VM. The new route creates a separate `microcloud-gaspeep-staging-app`
guest and LXD client identity during migration.

Require the staging workflow to run from `main`, restrict the GitHub
`staging` environment to that branch, and keep pull request jobs on
GitHub-hosted runners. Set `MICROCLOUD_BOOTSTRAP_ENABLED=true` as a GasPeep
repository variable. After the new runner is online and a release passes its
smoke checks, archive the old private deployment repository, stop its runner
VM and revoke the old LXD client certificate.

### Prepare the runner networks on an existing host

From the physical MicroCloud host, review the management vars and set
`management_ci_runner_network: true`. Then run:

```sh
sudo /usr/bin/ansible-playbook -i localhost, host/microcloud-management/child-network.yml \
  --extra-vars '{"ansible_become":false}'
```

Running it from `sudo` in a terminal lets sudo handle its own password prompt
before Ansible starts. This playbook prepares the missing workload bridge, dedicated runner bridge
and `ci-runners` project on the existing local storage pool. It does not run
MicroCloud initialization. Keep the opt-in in the management vars for future
VM provisioning. It refuses overlapping host routes and incompatible existing
networks or runner profiles. It installs host isolation before creating the
runner bridge.

Before setting `isolation_verified: true` in the management runner settings,
test from a disposable runner guest that GitHub, package HTTPS and the LXD
API are reachable, and that the management VM, LAN, workload network and peer
runner guests are inaccessible. This plan-only route blocks runner access to
the workload network. Add a separate scoped K3s API rule when a deployment
workflow needs it.

### Configure the management runner after host networking

From the Dev Setups checkout on the physical LXD host, with the deployment
runner App saved in `mc-creds/stg` and the private management runner registered,
run:

```sh
python3 host/microcloud-management/configure-child-runner.py \
  --lan-address 192.168.0.1
```

The script uses the reviewed staging settings example by default. For another
host, pass `--settings /path/to/reviewed-settings.json` with its HTTPS
certificate hostname, corresponding LXD IPv4 address, and the approved image
fingerprint. Pass `--use-agent` if the management SSH key is already loaded.
The operator requires access to the local LXD socket, the management VM and
the staging Doppler config.

The script imports the pinned image if needed and runs the checked-in
`probe-child-network.py` against two disposable VMs. It creates the management
client key inside the management VM, registers only its public certificate,
pins the physical host's TLS certificate, and checks the runner project's API
over the resulting connection. It loads the dedicated enrollment App from
Doppler and marks isolation verified only after the guest checks and cleanup
pass. It reuses matching existing credentials and refuses a conflicting trust
entry. App keys, private client keys, and rendered runtime settings remain
outside the repository.

### Release GasPeep staging

GasPeep's existing Doppler integration syncs `gaspeep/stg` to the GitHub
`staging` environment. Keep the staging R2 key, LXD endpoint and fingerprint,
member, and uploads initialization setting there as variables. Keep the
connector token in the masked `STAGING_TUNNEL_TOKEN` value alongside the
existing ACME, Pages, database, registry and state credentials. Keep the
uploads initialization setting stable after the first apply.

Run GasPeep's `release-build.yml` manually on `main`, then dispatch
`staging-microcloud.yml` on the same commit with operation `release` and
the successful build run ID. The workflow verifies the build and requests the
dedicated runner from the broker. Terraform prepares K3s, cert-manager, the
namespace and the retained uploads claim. The runner mints a short-lived
staging kubeconfig, deploys the verified backend and reconciles the edge.
The hosted publish job checks the public API and publishes the corresponding
frontend artifact before running public smoke checks.

Use `deploy` for an already prepared cluster or `plan` for a read-only
Terraform review. If a wiped host lost the uploads disk, restore the uploads
before releasing.

A K3s rebuild reattaches the connector to the existing Cloudflare tunnel. If
the Cloudflare tunnel itself is deleted, restore the tunnel, its TLS-verified
Traefik origin and canonical DNS through the existing Cloudflare Terraform
owner. Update `STAGING_TUNNEL_TOKEN` in Doppler with the recreated tunnel's
token, then run `deploy`.

Staging PostgreSQL traffic uses TCP 5432 from the K3s node. The physical host
inventory sets `management_workload_postgres_source` to that node's IPv4
address. If a rebuild changes the address, update the inventory and sync the
deployment inputs for the new address. Reapply the host policy on the physical
host from the Dev Setups checkout:

```bash
ansible-playbook -i localhost, host/microcloud-management/child-network.yml \
  --ask-become-pass -e '{"management_ci_runner_network":true}'
```
