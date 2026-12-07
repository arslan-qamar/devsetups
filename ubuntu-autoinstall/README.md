# Ubuntu Auto-Install Setup

This guide provides instructions to build a libvirt-compatible base box using Packer with QEMU/KVM. Follow the steps below to set up your environment and create the required image.

## Prerequisites

Ensure the following tools are installed on your system:
- [Packer](https://www.packer.io/)
- QEMU/KVM
- libvirt
- Samba host support (installed by the `vm_shared_folder` role)
- virt-manager (optional GUI)

## Setup Instructions

To set up the host environment with QEMU/KVM, libvirt, Packer, and Vagrant, run the following command:

```bash
wget --header="Cache-Control: no-cache" -qO- "https://raw.githubusercontent.com/arslan-qamar/devsetups/refs/heads/main/bootstrap.sh?ts=$(date +%s)" | bash -s "main.yml" "localhost," "local" "install" "qemu,kvm,libvirt,virtmanager,packer,vagrant"
```

## Building the Image

Run `./bootstrap.sh` from this directory to build the Ubuntu 26.04.1 Desktop AMD64 box. The first build prompt accepts a local ISO path. Press Enter to use the download option. You can also select either source on the command line.

```bash
./bootstrap.sh --iso /run/media/arslan/Ventoy/ubuntu-26.04.1-desktop-amd64.iso
./bootstrap.sh --download
```

The download option reuses a verified ISO in `~/Downloads` or downloads it from Canonical. Bootstrap checks both local and downloaded media against the pinned [Ubuntu 26.04.1 SHA256](https://releases.ubuntu.com/26.04.1/SHA256SUMS). It promotes a download to the cache only after verification.

Bootstrap prompts for the guest password, generates the SSH key and autoinstall seed, and builds and registers the box. The default box name and version are `ubuntu-dev` and `26.04.1`. Ubuntu profiles select the 26.04 box series. The generated `output/ubuntu-dev.json` contains the version and box archive checksum and can be used with `vagrant box add` to register the artifact separately.

## Default Configuration

The VM is configured with:
- **Username:** `ubuntu`
- **Password:** Your custom password (set during bootstrap)
- **SSH Authentication:** Key-based (using vagrant_custom_key)

## Running the Application

Navigate to the application-specific folders (e.g., `ibkr`) and start the Vagrant environment:

```bash
cd "../dev vms/ibkr"
vagrant up --provider=libvirt
```

Ubuntu and Windows profiles enable libvirt VM autostart at host boot. To opt a VM out, run Vagrant with `VAGRANT_VM_AUTOSTART=0`.

To create a VM with a larger primary disk, set `VAGRANT_VM_DISK_SIZE_GB` before `vagrant up`:

```bash
export VAGRANT_VM_DISK_SIZE_GB=150
vagrant up --provider=libvirt
```

This uses `vagrant-libvirt`'s `machine_virtual_size` setting from the shared base Vagrant configuration, so it applies to every VM that loads `ubuntu-autoinstall/vagrant-base/VagrantBaseFile`. The larger virtual disk is applied when the VM is created; existing machines typically need to be recreated to pick up a new primary disk size, and guest partition/filesystem growth is a separate concern.

For existing libvirt VMs, keep the same environment variable and run either `vagrant provision` while the machine is running or `vagrant reload --provision` / `vagrant up --provision` while it is stopped. The shared Vagrant configuration now grows the libvirt disk on the host first, then runs a guest provisioner to expand the root partition/filesystem in place.

## Additional Information

The base image now installs `spice-vdagent`, and the shared libvirt Vagrant configuration exposes the SPICE agent channel. After pulling these changes, rebuild the base box and recreate or repackage VMs that still use an older box build if you want automatic display resize support in SPICE clients.

For more details, refer to the respective README files in the application-specific folders.
