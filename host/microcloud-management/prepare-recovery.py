#!/usr/bin/env python3
"""Gate newly provisioned LXD at next boot while the FAN/kernel incident is reviewed.

Does not stop services, reboot, access disks or change existing libvirt guests.
Remove the gate only after reviewing the unused FAN network and kernel compatibility.
"""
import os
from pathlib import Path

if os.geteuid() != 0:
    raise SystemExit('Run with sudo to write the LXD service recovery gate.')

path = Path('/etc/systemd/system/snap.lxd.daemon.service.d/devsetups-recovery.conf')
content = ('[Unit]\n'
           '# Temporary gate for the 2026-12-04 FAN/RCU incident.\n'
           'ConditionPathExists=/run/devsetups-microcloud-lxd-reviewed\n')
if path.exists() and path.read_text() != content:
    raise SystemExit('Existing recovery configuration differs; review it manually.')
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(content)
path.chmod(0o644)
print('LXD will remain gated after reboot. Its data and the independent management VM are retained.')
print('No reboot was requested. Review host/microcloud-management/README.md before resuming.')
