#cloud-config
autoinstall:
  version: 1
  identity:
    hostname: ubuntu-vm
    username: ubuntu
    password: "{{ ubuntu_password }}"
  ssh:
    install-server: true
    allow-pw: false
    authorized-keys:
      - {{ ssh_authorized_key }}
  apt:
    fallback: offline-install
  packages:
    - spice-vdagent
    - cifs-utils
  late-commands:
      - echo 'ubuntu ALL=(ALL) NOPASSWD:ALL' > /target/etc/sudoers.d/ubuntu
      - chmod 0440 /target/etc/sudoers.d/ubuntu
