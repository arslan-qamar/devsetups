# Dev Setups

This repository provides a streamlined approach to setting up development environments using **Vagrant** for provisioning and **Ansible** for configuration and tooling. It is tailored to support relevant Git repositories and ensure a consistent development setup.

## Features
- Automated provisioning with Vagrant.
- QEMU/KVM + libvirt as the supported local virtualization stack.
- Configuration management and tooling setup using Ansible.
- Pre-configured roles for dependencies, development tools, Docker, GitHub CLI, VS Code, and more.

## Quick Start
To set up the basic tooling environment, run the following command:


```bash
wget --header="Cache-Control: no-cache" -qO- "https://raw.githubusercontent.com/arslan-qamar/devsetups/refs/heads/main/bootstrap.sh?ts=$(date +%s)" | bash -s "main.yml" "localhost," "local" "install" "deps,devbox,docker,githubcli,vscode"
```

## Set up the MicroCloud broker GitHub Apps

Run the registration helper from the Dev Setups checkout:

```bash
python3 host/microcloud-bootstrap/setup-github-app.py register source-read --owner arslan-qamar --environment stg
python3 host/microcloud-bootstrap/setup-github-app.py register platform-dispatch --owner arslan-qamar --environment stg
```

Open the loopback link each command prints and approve the GitHub registration.
For an organization owner, add `--organization` and use its login in `--owner`.
Install each App with **Only select repositories**.

- **Source Read** requests Contents read and Actions read. Select GasPeep and any other explicitly approved application repositories owned by the same account.
- **Platform Dispatch** requests Contents read and Actions write. Select only the private repository that will host the bootstrap workflow. The public Dev Setups repository is not that target.

After installing, run the same script with `verify` in place of `register` and
add `--repository OWNER/REPO` for the application or private platform target,
respectively. It reports the App ID, installation ID and the private key file
path. Pass the same `--environment` to verification. Environment-specific
credentials live under `~/.config/microcloud-bootstrap/apps/<environment>/<role>/`
with owner-only permissions. Omit `--environment` when verifying credentials
already created with the original directory layout.

After verification, the script offers to store the App ID, installation ID and
full PEM in the Doppler project `mc-creds`, config `stg` or `prd`. Sign in to
Doppler before opting in. Run the two registrations again with `--environment prd`
when production has its own broker setup and private dispatch target. Using
separate Apps gives staging and production independently revocable credentials.
Each Dispatch App should be installed only on its environment's private
platform repository to keep Actions write access separate.

The saved names use the prefixes
`MICROCLOUD_SOURCE_READ` and `MICROCLOUD_PLATFORM_DISPATCH`, each with
`_APP_ID`, `_INSTALLATION_ID` and `_PRIVATE_KEY`. PEMs are uploaded as masked
secrets. The helper preserves matching entries and refuses to replace a
different value. The staging broker setup wizard reads these credentials from
`mc-creds/stg` using the provisioning host's Doppler login.

The broker reads one reviewed platform policy. Add application repositories to
the trusted Source Read installation in GitHub. The broker discovers each
approved caller from its signed job identity, checks that installation, and
applies the shared staging policy to the project's checked-in definition.
See the [broker setup guide](host/microcloud-bootstrap/broker.md).

## Run individual VM provisioning steps

For Ubuntu project profiles, run these commands from the directory of the running VM (for example, `dev vms/portfoliozen`). To rerun the profile’s selected Ansible roles using the playbook and roles already uploaded to the guest, use:

```bash
vagrant provision --provision-with install_tools
```

After editing `main.yml` or a role on the host, upload the current files and apply them in one invocation:

```bash
vagrant provision --provision-with prepare_provisioning_dir,upload_playbook,upload_roles,install_tools
```

Profiles with a project repository also provide `checkout_project`, which checks access to the remote and clones a missing checkout using the forwarded host SSH agent. Profiles with Git signing provide `setup_git_signing` and `validate_setup`. Pass any of these names to `--provision-with` to run that step individually. For project setup and validation on IBKR and its replicas, see the [IBKR README](dev%20vms/ibkr/README.md#rerun-ibkr-project-steps).

### Desktop SSH and OpenPGP signing

Profiles with Git signing register two independent systemd user services on the
host. Each VM and replica gets its own pair. Vagrant registers them after the
first successful setup and removes them on destroy. The services also handle
boots from virt-manager while you are logged in.

On the host, load the GitHub identity into your session agent (GCR on Ubuntu)
and use the host Git setup to import your OpenPGP key from Doppler. Check that
`ssh-add -l` lists your identity and `git config --global user.signingkey`
selects one OpenPGP secret key. Review and reload `dev vms/.envrc` if direnv
requests approval.

For new VMs, run `vagrant up`. To update an existing VM, run the following
from the repository root, adjusting the profile path as needed.

```bash
cd "dev vms/ibkr"
vagrant provision --provision-with setup_git_signing
../../host/vm-agents.sh check
```

Verify the first host key prompt against
`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` in the guest console.
The check lists SSH identities and verifies an empty signed commit in a
temporary guest repository. It requires `[ultimate]` trust for this check only.
Approve GPG pinentry on the host if prompted.
In the guest desktop, test repository access with
`git -C ~/interactivebrokers2 ls-remote origin HEAD`.

- **SSH** uses native agent forwarding. The guest selects the forwarded socket
  for GitHub via `IdentityAgent`. A desktop `ssh-add -l` can show a different
  agent. Vagrant keeps its own session forwarding for provisioning.
- **OpenPGP** checks that the exported public certificate's primary fingerprint
  matches the host signing key before importing it. Registration grants that
  key ultimate trust only in the guest's dedicated Git keyring. On rotation,
  registration clears the previous key's managed trust and keeps its public
  certificate for verifying earlier signatures. A separate
  tunnel connects a fixed guest socket to the host GPG agent's restricted extra
  socket. Provisioning enables `StreamLocalBindUnlink` for the guest's
  `ubuntu` SSH account to replace stale sockets. Git uses a separate keyring
  and requires a live tunnel to sign.
- **Reconnects** use the VM UUID to look up the current DHCP lease. Services
  wait for libvirt events while the VM is off and retry connection failures
  after 15 seconds. A failed GPG registration leaves SSH enabled.

From the profile directory, run `../../host/vm-agents.sh disable` to stop both
desktop services across boots and reprovisioning. Run
`../../host/vm-agents.sh enable` to resume, refresh the public certificate
after key rotation, or update installed scripts. Disable before deleting a VM
outside Vagrant. For logs, run the following in the profile directory.

```bash
uuid=$(cat .vagrant/machines/vm/libvirt/id)
journalctl --user -u "devsetups-agents@ssh-$uuid" -u "devsetups-agents@gpg-$uuid"
```

Use only trusted guests. Processes with socket access can request authentication
or signatures. The GitHub client setting does not restrict agent access.
Reprovisioning leaves older private keys, `~/.gnupg/git-signing-passphrase`
and `~/.local/bin/git-gpg-sign` untouched. After verifying backups and forwarding,
retire those guest credentials separately or rebuild the VM.

## Running Ansible Playbook Against a VM
To run the Ansible playbook directly against a VM (for example, to configure MicroK8s on a remote host), use:

```bash
ansible-playbook -i '<vm-name.local | 192.168.0.*>,' -u ubuntu --ssh-common-args="-F $VAGRANT_SSH_CFG " $MAIN_ANSIBLE  --extra-vars "state=present target_hosts=<vm-name.local | 192.168.0.*>" -t="microk8s" -K
```

Replace `<vm-name.local | 192.168.0.*>` with your VM's Name or VM's IP address. This command uses the specified SSH config and runs the playbook with the `microk8s` tag. The `-K` flag will prompt for the sudo password if needed.

## Enable 3D Graphics After Provisioning

VMs created through the shared Vagrant base use two virtio display heads and a SPICE Unix socket at `/tmp/<VM_NAME>.sock`. For example, after `vagrant up` in `dev vms/ibkr`, connect with:

```bash
remote-viewer 'spice+unix:///tmp/ibkr_vm.sock'
```

The socket exists only while the VM is running. The shared Vagrant triggers apply this configuration after `vagrant up` and `vagrant reload`, register the URI in the host Remote Viewer app's recent connections, and restart a running guest once if the graphics definition needs updating. `vagrant destroy` removes the Remote Viewer entry after the libvirt domain is gone. To update an existing domain directly, run `bash ubuntu-autoinstall/vagrant-base/configure_spice_socket.sh <domain>`.

To enable the custom libvirt 3D graphics layout on a VM after it has already been created and provisioned, run:

```bash
./toolbox/libvirt/enable_3d_graphics.sh <domain|vm-name|vm-directory>
```

Examples:

```bash
./toolbox/libvirt/enable_3d_graphics.sh gaspeep
./toolbox/libvirt/enable_3d_graphics.sh gaspeep_vm
./toolbox/libvirt/enable_3d_graphics.sh "dev vms/gaspeep"
```

The command patches the libvirt domain XML to use the separate SPICE socket, `egl-headless`, and virtio video configuration, then restarts or starts the VM so the change takes effect.

If a host cannot initialize EGL and a patched VM fails to start with `eglInitialize failed: EGL_NOT_INITIALIZED`, restore the standard SPICE-only graphics layout with:

```bash
./toolbox/libvirt/disable_3d_graphics.sh <domain|vm-name|vm-directory>
```

## Libvirt Network After Host Reboot
If a VM created with `vagrant-libvirt` fails to start after a host reboot with `network 'vagrant-libvirt' is not active`, enable and start that network once on the host:

```bash
virsh -c qemu:///system net-autostart vagrant-libvirt
virsh -c qemu:///system net-start vagrant-libvirt
```

The shared Vagrant base enables `vagrant-libvirt`'s management-network autostart setting. The provider activates the network during `vagrant up` and marks it to start on future host boots.

## Shared host and VM data

All Ubuntu and Windows VM profiles share `~/VMShared` with the host through one
authenticated Samba share. Ubuntu mounts it at `/shared`; Windows maps it to
`S:`. Configure the host and register the host username once with:

```bash
ansible-playbook main.yml -i 'localhost,' --connection=local \
  --extra-vars 'state=present' --tags vm_shared_folder -K
sudo smbpasswd -a "$USER"
```

Before running Vagrant, export `VAGRANT_SHARED_SMB_USER="$USER"` and
`VAGRANT_SHARED_SMB_PASSWORD` with the password chosen above. The sensitive
value is passed only to the mount provisioner and is not committed. Guests
discover the host address from their active Vagrant SSH connection, so custom
libvirt management subnets work without configuration. Samba accepts only
authenticated clients from loopback and RFC1918 private networks by default.
Override the Ansible variable `vm_shared_folder_path` to change the host path,
or set `VAGRANT_SHARED_DISABLED=1` for a VM that should not receive the share.
If the password is absent, Vagrant skips only the optional shared-folder
provisioner and continues normally.

For bridged guest networking, the shared Vagrant base prefers an active host bridge such as `br0`. If no host bridge exists, it uses the host's active uplink interface in libvirt direct bridge mode. If neither is available, the VM retains its Vagrant management NIC without adding a second private NIC. You can override the selected interface with `VAGRANT_BRIDGE=<interface>` before running `vagrant up`.

## Configure Host GPU Passthrough
To re-apply the host-side VFIO and GRUB changes needed for NVIDIA GPU passthrough after a host reinstall, run:

```bash
sudo ./toolbox/libvirt/configure_gpu_passthrough_host.sh
```

By default the script targets the current RTX 3060 Ti GPU function IDs that were inspected on this host:

```bash
10de:2486,10de:228b
```

To target a different GPU after hardware changes, override the PCI IDs:

```bash
sudo ./toolbox/libvirt/configure_gpu_passthrough_host.sh --vfio-pci-ids 10de:1b80,10de:10f0
```

The script updates `/etc/default/grub`, writes `/etc/modprobe.d/vfio.conf`, ensures VFIO modules load early, rebuilds initramfs, and runs `update-grub`. Reboot the host afterwards, then verify the GPU functions are bound to `vfio-pci` before creating or starting a passthrough VM.

## Repository Structure
- **bootstrap.sh**: Entry point script for setting up the environment.
- **roles/**: Contains Ansible roles for various tools and configurations.
  - **deps/**: Handles dependencies.
  - **nodejs/**: Installs Node.js from NodeSource.
  - **devbox/**: Sets up the development box.
  - **docker/**: Configures Docker.
  - **githubcli/**: Installs and configures GitHub CLI.
  - **vscode/**: Sets up Visual Studio Code.
  - **mongodb_compass/**: Installs MongoDB Compass.
  - **zsh/**: Configures Zsh shell.
- **ubuntu-autoinstall/**: Contains files for Ubuntu auto-installation and Vagrant base setup.

To install Node.js on its own, run the playbook with the `nodejs` tag.

## How It Works
1. **Provisioning**: Vagrant is used to create and manage virtual machines.
2. **Configuration**: Ansible applies configurations and installs necessary tools.

For a comprehensive understanding of how all components work together, see the [Codebase Tutorial](codebase%20tutorial/index.md).

## Contributing
Contributions are welcome! Please fork the repository and submit a pull request for any improvements or additional features.

## License
This project is licensed under the MIT License. See the [LICENSE](LICENSE) file for details.
