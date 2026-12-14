# IBKR Trading Bot

This repository provides a virtualized environment for setting up and running an Interactive Brokers trading bot. The setup leverages **Vagrant** for provisioning and **Ansible** for configuration management, ensuring a consistent and reliable development environment.

## Features
- Automated provisioning of a virtual machine.
- Pre-configured tools and dependencies for Interactive Brokers trading bot.
- Streamlined setup process for development and testing.

## Prerequisites
- Install [Vagrant](https://www.vagrantup.com/).
- Install libvirt with QEMU/KVM and a GUI such as virt-manager.

## Setup Instructions

### Provision the Virtual Machine
Run the following command to set up the virtual machine and install necessary tools:

```bash
vagrant up
```

### Automated Tooling Setup
The main VM and both replicas use the same IBKR profile. Vagrant uploads the local `main.yml` and `roles/` and installs the selected tools in one Ansible run. To apply local role changes to an existing VM, run `vagrant provision` from its directory.

Load a GitHub-authorized key into the host SSH agent before provisioning. The guest uses the forwarded agent to clone `interactivebrokers2`. Set `GIT_NAME` and `GIT_EMAIL`, then verify the first SSH host key prompt when [desktop SSH and OpenPGP signing](../../README.md#desktop-ssh-and-openpgp-signing) starts automatically. The project's `setup.sh` receives the IBKR paper, live, test, and service-account Doppler tokens configured by the profile.

The project bootstrap uses a GitHub App for Argo CD repository access. Install the App on `interactivebrokers2` with read-only Contents access and add `ARGOCD_GITHUB_APP_ID`, `ARGOCD_GITHUB_APP_INSTALLATION_ID`, and `ARGOCD_GITHUB_APP_PRIVATE_KEY` to Doppler's `ibkr-trading-bot/live` config. The guest checkout and Argo CD authenticate independently.

### Rerun IBKR project steps

From the running VM’s directory (`ibkr`, `ibkr/replica`, or `ibkr/replica2`), rerun the checked-out project’s `setup.sh` and its validation together:

```bash
vagrant provision --provision-with setup_project,validate_ibkr_setup
```

To check the repository, `.envrc`, TWS launcher, Docker access, and MicroK8s node readiness independently, select `validate_ibkr_setup` alone. The two guest reboots are also individually selectable as `restart_before_project_setup` and `restart_after_project_setup`. For tool installation, checkout, and signing, see the [shared provisioning steps](../../README.md#run-individual-vm-provisioning-steps).

## How It Works
1. **Provisioning**: Vagrant creates a virtual machine based on the provided configuration.
2. **Configuration**: Ansible applies configurations and installs required tools for the trading bot.

## Contributing
Contributions are welcome! Please fork the repository and submit a pull request for any improvements or additional features.

## License
This project is licensed under the MIT License. See the [LICENSE](../LICENSE) file for details.
