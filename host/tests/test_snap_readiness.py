"""Exercise the real Ansible wait/retry tasks using a fake snap executable."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
TASKS = ROOT / 'roles/microcloud_host/tasks'


@unittest.skipUnless(shutil.which('ansible-playbook'), 'Ansible is required for task integration tests')
class SnapReadinessTests(unittest.TestCase):
    def run_tasks(self, tasks, snap_body):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            binary = directory / 'snap'
            log = directory / 'calls'
            binary.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$SNAP_TEST_LOG"\n' + snap_body)
            binary.chmod(0o755)
            marker = directory / 'installation-started'
            playbook = directory / 'test.yml'
            playbook.write_text(yaml.safe_dump([dict(
                hosts='localhost', connection='local', gather_facts=False,
                environment={'PATH': f'{directory}:{os.environ["PATH"]}', 'SNAP_TEST_LOG': str(log)},
                vars={'microcloud_snap_seed_timeout': 1,
                      'microcloud_snap_inventory': {'results': [
                          {'rc': 1, 'item': {'name': 'lxd', 'channel': '5.21/stable'}}]}},
                tasks=tasks + [{'name': 'Installation marker', 'ansible.builtin.command':
                               {'argv': ['touch', str(marker)]}}],
            )]))
            result = subprocess.run(['ansible-playbook', '-i', 'localhost,', str(playbook)],
                                    capture_output=True, text=True, timeout=30)
            return result, log.read_text().splitlines(), marker.exists()

    def test_seeded_daemon_allows_the_next_stage(self):
        tasks = yaml.safe_load((TASKS / 'snap_ready.yml').read_text())
        result, calls, marker = self.run_tasks(tasks, 'exit 0\n')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(calls, ['wait system seed.loaded'])
        self.assertTrue(marker)

    def test_seed_timeout_blocks_installation_with_diagnostics(self):
        tasks = yaml.safe_load((TASKS / 'snap_ready.yml').read_text())
        result, calls, marker = self.run_tasks(tasks, 'exec sleep 10\n')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Snapd did not finish initial seeding', result.stdout)
        self.assertEqual(calls, ['wait system seed.loaded'])
        self.assertFalse(marker)

    def install_task(self):
        return next(task for task in yaml.safe_load((TASKS / 'bootstrap.yml').read_text())
                    if task.get('name') == 'Install absent compatible snaps without upgrading existing snaps')

    def test_transient_registration_race_is_retried(self):
        body = '''
if [ "$(wc -l < "$SNAP_TEST_LOG")" -eq 1 ]; then
  echo 'error: too early for operation, device not yet seeded or device model not acknowledged' >&2
  exit 10
fi
exit 0
'''
        result, calls, marker = self.run_tasks([self.install_task()], body)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(calls), 2)
        self.assertTrue(marker)

    def test_permanent_install_failure_is_not_retried(self):
        result, calls, marker = self.run_tasks([self.install_task()], 'echo "no such channel" >&2\nexit 1\n')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(calls), 1)
        self.assertFalse(marker)


if __name__ == '__main__':
    unittest.main()
