# Direct LXD deployment from GitHub Actions

## Outcome

GasPeep's GitHub-hosted staging workflow enrolls its own LXD project, provisions the K3s VM with Terraform, and deploys by running Kubernetes commands inside the VM through LXD exec. K3s port 6443 stays private. The platform administers project boundaries and shared services. GasPeep administers its workload and application tunnel.

## 1. Prove the hosted transport

- Give hosted CI a controlled route to the authenticated LXD HTTPS endpoint. Preserve server verification, the project client's TLS identity, and the WebSocket transport used by LXD exec.
- From a hosted workflow, use a disposable project credential to launch an Ubuntu VM with the LXD agent, provision a test K3s installation, and run [the transport check](../../host/microcloud-bootstrap/check-hosted-lxd-transport.sh).
- The current GasPeep workflow points to the private address `192.168.1.254:8443`. The hosted transport needs to be selected and proven before changing the staging workflow.
- Host check on 12 December 2026. After MicroCloud initialization, a project-restricted TLS client connected to LXD over local HTTPS, was denied access to the default project, and launched a disposable Ubuntu VM. K3s returned `ok` over LXD exec while port 6443 was unreachable at the guest IP. The temporary resources were removed.
- Two-project check on 12 December 2026. Each TLS client could use its own VM and was denied access to the peer project, VM metadata, files, and exec. Separate IPv4 bridges alone permitted a cross-project request before the ACL was installed. With the bridge ACLs in place, both guests could reach their own HTTP listener and the Internet, and neither could reach the peer listener or the tested management endpoints. IPv6 addressing was disabled on both bridges. K3s was bound to guest loopback and its readiness probe passed over LXD exec. Both projects, VMs, bridges, ACLs, and temporary TLS credentials were removed.
- Hosted connectivity passed in [GitHub Actions run 48889918819](https://github.com/arslan-qamar/microcloud-wf/actions/runs/48889918819). The hosted job observed an unauthenticated HTTP 403, authenticated with a short-lived Access service token, verified the pinned LXD server certificate, and used its restricted client certificate. LXD denied access to the default project. K3s port 6443 was unreachable from the job and the readiness endpoint returned `ok` through LXD exec.
- The dedicated `mc-lxd.lannylabs.com` TCP tunnel runs as `microcloud-lxd-tunnel.service` on the management VM. It forwards to `192.168.2.12:8443` and has a hostname-specific exclusion from the website Worker route. The separate broker tunnel still serves the broker API. The hosted probe branch, environment secret, VM, network, project, and LXD trust entry were removed, and its Access token was disabled. Before onboarding GasPeep, provision a separate CI service credential for the LXD Access policy.

## 2. Enroll projects directly

- Keep the existing GitHub OIDC caller and reusable workflow checks, including the approved `reusable_sha`. Recheck live Source Read App access before granting or rotating access.
- Derive the project from the verified numeric repository ID and authorized environment. The first target is `repo-1150462102-staging`.
- Use an internal provisioner with a privileged LXD identity to enforce the project policy, network, quotas, and restricted TLS trust. Accept only the client's public certificate and bind it to exactly one project. Return the project, network, endpoint, server trust information, and fingerprint.
- Reuse the same certificate on retries. Make replacement explicit and support revocation. Keep staging and production credentials separate. GasPeep's private LXD key stays with CI and its staging Doppler configuration.
- Implementation adds short-lived per-job certificates and broker-signed gateway sessions. The runner needs no Cloudflare Access service token. The separate Cloudflare connector credential remains on the management VM. See [direct LXD setup](../../host/microcloud-bootstrap/broker.md#direct-lxd-enrollment).
- Live enrollment and gateway cutover passed in [hosted Actions run 48909787514](https://github.com/arslan-qamar/microcloud-oidc-probe-d30b8ebb/actions/runs/48909787514). The broker accepted the verified OIDC request, created the disposable project and bridge, and issued a project-restricted certificate binding and gateway session. The job denied access to the default project, created a VM, and verified K3s readiness through LXD exec while direct access to port 6443 failed. No Cloudflare Access credential was provided to the job. The temporary broker policy, VM, project, bridge, ACL, and LXD trust entry were removed. The private test repository was archived to retain the run. GasPeep still uses the existing pinned dispatch workflow.

## 3. Isolate workload networks

- Allocate a platform-managed network and subnet per project. Allow only that project network in its LXD policy and provide the network name as a Terraform input.
- Deny cross-project connections and workload access to management endpoints. Allow required shared services, including DNS, registry access, staging PostgreSQL, the Doppler API, and Cloudflare Tunnel egress. Enforce the policy for IPv4 and IPv6, or disable unused IPv6.
- Test API authorization and network reachability independently using two disposable projects. Verify that each identity can provision and deploy, while cross-project API calls, VM traffic, and credential changes fail.

## 4. Deploy GasPeep through LXD exec

- Keep Terraform and cloud-init for K3s installation, node readiness, namespace setup, deployer RBAC, and uploads storage.
- Run the deployment inside the VM via LXD exec with the namespace-scoped Kubernetes identity. Deploy the verified backend image digest, wait for rollouts and the application tunnel, and return the result to GitHub before publishing the matching Pages artifact.
- Install a pinned Doppler Secrets Operator during cluster bootstrap. Seed a dedicated read-only Doppler credential for GasPeep staging over the authenticated exec connection and create namespace-scoped `DopplerSecret` resources. Map only the runtime secrets the workload needs to the Kubernetes Secret names and keys it expects. Keep LXD keys, Terraform backend credentials, and other CI-only secrets outside Kubernetes. Enable K3s secret encryption at rest and verify secret sync and rotation before removing the existing CI-driven writes.
- Keep the GasPeep application tunnel under GasPeep's configuration. The platform broker tunnel serves the enrollment endpoint independently.

## 5. Cut over staging

- The old GasPeep Terraform state at `gaspeep/staging-microcloud-host/terraform.tfstate` is unused and may be deleted without backing up the state. Verify the exact staging object before deleting it at cutover. This authorization covers the state object. Preserve the uploads deletion guard and verify the intended uploads initialization before the first apply.
- Push the staging workflow changes, build artifacts for that same commit, and run a hosted plan followed by the staging release. Verify API, application tunnel, Pages publication, public smoke checks, and credential revocation.
- After staging passes, remove GasPeep's dependency on platform workflow dispatch and the child runner. Preserve shared components needed by any other workflows.

## References

- [Doppler Kubernetes Operator](https://docs.doppler.com/docs/kubernetes-operator)
- [Doppler secret sync and namespace scope](https://docs.doppler.com/docs/doppler-k8s-operator-syncing-secrets)
- [LXD project confinement](https://canonical.com/lxd/docs/latest/howto/projects_confine/)
