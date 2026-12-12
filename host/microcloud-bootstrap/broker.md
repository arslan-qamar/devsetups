# Direct LXD enrollment broker

GitHub-hosted jobs POST an OIDC token and a short-lived public client certificate
to /v1/lxd/enroll. The broker verifies the repository and its Source Read App
installation, the approved GitHub environment, the pinned reusable workflow,
and the run's current main-branch commit and project definition.
Any caller workflow on main can use that reusable workflow if it passes the
environment's deployment protections.
It reconciles an isolated bridge and restricted LXD project and returns an expiring
gateway session, project, network, member and pinned server certificate.

Review broker-config.example.json. The installer accepts the previous direct_lxd.workflow
override and migrates its active pin into enrollment. Dispatch configuration and the
SQLite request journal are retired.

Run python3 host/microcloud-management/configure-broker-tunnel.py --setup-broker.
Source Read App credentials come from mc-creds/stg in Doppler. After local
MicroCloud initialization, the installer can create the lxd directory beside
the reviewed config. It asks before registering the broker's client certificate
as an LXD administrator and saves the pinned server certificate and a 32-byte
session key. An existing directory must already contain lxd-admin.crt,
lxd-admin.key, lxd-server.crt, and lxd-session.key.
The shared gateway forwards client TLS to LXD and requires broker sessions.

The management VM needs outbound Internet access and private LXD access.
K3s deployment runs through LXD exec inside each project VM. The broker exposes
no Kubernetes endpoint. GasPeep consumes the published microcloud-lxd-v1 workflow.

Installer tunnel cutover validates Access conflicts and restores the previous
configuration if gateway verification fails. Source cleanup does not remove
existing services, GitHub Apps, credentials or cloud resources.
