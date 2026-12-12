# MicroCloud management VM

The independent libvirt management VM hosts the OIDC enrollment broker and
shared LXD gateway. GitHub-hosted jobs generate temporary client certificates,
enroll through the broker, and reach project-scoped LXD APIs through the gateway.
Application deployment uses LXD exec inside the project VM.

Prepare reviewed host settings from management.vars.example.yml and provision with
provision.yml. Use a dedicated management SSH key. The management subnet uses
source routing through management_egress_interface and management_egress_gateway.
Host rules allow the management VM to reach the configured LXD address on TCP 8443,
and allow outbound HTTPS, DNS, NTP and Cloudflare connector traffic.

Follow [broker setup](../microcloud-bootstrap/broker.md) to install the broker and
configure its tunnel. The shared gateway verifies broker-issued sessions and
preserves LXD client TLS. K3s access stays inside the workload VM.

The isolation template also protects the host's configured baseline workload bridge.
Direct enrollment creates separate project bridges and ACLs through LXD.
Review generated host settings locally before provisioning.

Source cleanup does not uninstall existing runner services or remove old host rules.
Review those live objects separately before decommissioning them.
