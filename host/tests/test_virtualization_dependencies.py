import os
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
LIBRARY = ROOT / 'host/lib/virtualization-dependencies.sh'


class DependencyBootstrapTests(unittest.TestCase):
    def group_refresh_needed(self, account, session):
        script = r'''
source "$TEST_LIBRARY"
VAGRANT_USER=testuser
id() {
  if (( $# == 2 )); then printf '%s\n' "$TEST_ACCOUNT";
  else printf '%s\n' "$TEST_SESSION"; fi
}
if virtualization_groups_need_refresh; then echo refresh; else echo unchanged; fi
'''
        result = subprocess.run(['bash', '-c', script], check=True, text=True, capture_output=True,
                                env=dict(os.environ, TEST_LIBRARY=str(LIBRARY),
                                         TEST_ACCOUNT=account, TEST_SESSION=session))
        return result.stdout.strip() == 'refresh'

    def test_refresh_detects_new_account_groups(self):
        self.assertTrue(self.group_refresh_needed('user sudo kvm libvirt', 'user sudo'))

    def test_no_refresh_when_session_groups_are_current(self):
        self.assertFalse(self.group_refresh_needed('user sudo kvm libvirt', 'user sudo kvm libvirt'))

    def test_missing_account_membership_needs_installation_not_refresh(self):
        self.assertFalse(self.group_refresh_needed('user sudo', 'user sudo'))

    @unittest.skipIf(os.geteuid() == 0, 'The interactive wrapper intentionally refuses root callers')
    def test_wrapper_refreshes_once_and_preserves_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            sudo = Path(directory) / 'sudo'
            sudo.write_text('#!/usr/bin/python3\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n')
            sudo.chmod(0o755)
            bash_env = Path(directory) / 'bash_env'
            bash_env.write_text('id() {\n'
                                ' if [[ $* == "-un" ]]; then echo testuser;\n'
                                ' elif (( $# == 2 )); then echo "testuser kvm libvirt";\n'
                                ' else echo testuser; fi\n}\n')
            environment = dict(os.environ, PATH=f'{directory}:{os.environ["PATH"]}',
                               BASH_ENV=str(bash_env), DEVSETUPS_MICROCLOUD_GROUPS_REFRESHED='0')
            arguments = ['--output', '/tmp/path with spaces.yml', '--dependencies-only']
            result = subprocess.run(['bash', str(ROOT / 'host/bootstrap-microcloud.sh'), *arguments],
                                    env=environment, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            command = json.loads(result.stdout.splitlines()[-1])
            self.assertEqual(command[:4], ['-H', '-u', 'testuser', '--'])
            self.assertIn('DEVSETUPS_MICROCLOUD_GROUPS_REFRESHED=1', command)
            self.assertEqual(command[-len(arguments):], arguments)
            environment['DEVSETUPS_MICROCLOUD_GROUPS_REFRESHED'] = '1'
            retry = subprocess.run(['bash', str(ROOT / 'host/bootstrap-microcloud.sh'), *arguments],
                                   env=environment, capture_output=True, text=True)
            self.assertNotEqual(retry.returncode, 0)
            self.assertIn('Group refresh did not take effect', retry.stderr)
            self.assertNotIn('["-H"', retry.stdout)

    def run_profile(self, profile, plugin=True, missing_ansible=False):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / 'commands'
            script = r'''
set -euo pipefail
source "$TEST_LIBRARY"
run_as_vagrant_user() { "$@"; }
ansible-playbook() {
  printf 'ansible: %s\nbecome: %s\n' "$*" "${ANSIBLE_BECOME_EXE:-}" >> "$TEST_LOG"
}
sudo() { printf 'sudo: %s\n' "$*" >> "$TEST_LOG"; }
vagrant() {
  if [[ $* == 'plugin list' ]]; then
    [[ $TEST_PLUGIN == true ]] && echo 'vagrant-libvirt (test)'
    return 0
  fi
  printf 'vagrant: %s\n' "$*" >> "$TEST_LOG"
}
command() {
  if [[ $* == '-v ansible-playbook' && $TEST_MISSING_ANSIBLE == true ]]; then return 1; fi
  builtin command "$@"
}
bootstrap_host_dependencies "$TEST_PROFILE"
'''
            environment = dict(os.environ, TEST_LIBRARY=str(LIBRARY), TEST_LOG=str(log),
                               TEST_PROFILE=profile, TEST_PLUGIN=str(plugin).lower(),
                               TEST_MISSING_ANSIBLE=str(missing_ansible).lower())
            subprocess.run(['bash', '-c', script], env=environment, check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            return log.read_text()

    def test_microcloud_uses_narrow_existing_roles(self):
        log = self.run_profile('microcloud')
        self.assertIn('--tags deps,kvm,libvirt,qemu,vagrant', log)
        self.assertIn('host/microcloud-dependencies.yml', log)
        self.assertNotIn('vm_shared_folder', log)
        self.assertNotIn('packer', log)
        self.assertNotIn('virtmanager', log)
        self.assertNotIn('sudo:', log)
        self.assertNotIn('vagrant:', log)

    def test_image_profile_preserves_its_existing_dependencies(self):
        log = self.run_profile('image')
        self.assertIn('--tags deps,virtmanager,kvm,libvirt,qemu,packer,vagrant,vm_shared_folder', log)
        self.assertNotIn('microcloud-dependencies.yml', log)
        self.assertIn('--ask-become-pass', log)
        self.assertNotIn('sudo: -v', log)
        expected = os.getenv('ANSIBLE_BECOME_EXE', '')
        if (not expected and not os.getenv('ANSIBLE_SUDO_EXE')
                and Path('/usr/bin/sudo-rs').exists()
                and Path('/usr/bin/sudo').samefile('/usr/bin/sudo-rs')
                and os.access('/usr/bin/sudo.ws', os.X_OK)):
            expected = '/usr/bin/sudo.ws'
        self.assertIn(f'become: {expected}\n', log)

    def test_missing_ansible_is_installed_before_using_roles(self):
        log = self.run_profile('microcloud', missing_ansible=True)
        self.assertIn('sudo: apt-get install -y ansible python3', log)
        self.assertLess(log.index('sudo:'), log.index('ansible:'))

    def test_missing_plugin_is_installed_for_the_invoking_user(self):
        self.assertIn('vagrant: plugin install vagrant-libvirt',
                      self.run_profile('microcloud', plugin=False))

    def test_join_installs_only_shared_tools_without_virtualization_stack(self):
        log = self.run_profile('microcloud-join', plugin=False)
        self.assertIn('host/microcloud-dependencies.yml', log)
        self.assertIn('microcloud_node_role=join', log)
        self.assertNotIn('/main.yml', log)
        self.assertNotIn('vagrant:', log)
        self.assertNotIn('--tags', log)

    def test_join_dependency_detection_never_requires_libvirt_or_vagrant(self):
        script = r'''
source "$TEST_LIBRARY"
command() {
  if [[ $1 == -v ]]; then printf '%s\n' "$2" >> "$TEST_LOG"; return 0; fi
  builtin command "$@"
}
systemctl() { return 0; }
has_vagrant_libvirt_plugin() { echo forbidden >> "$TEST_LOG"; return 1; }
microcloud_host_dependencies_needed join || true
'''
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / 'commands'
            subprocess.run(['bash', '-c', script], check=True,
                           env=dict(os.environ, TEST_LIBRARY=str(LIBRARY), TEST_LOG=str(log)))
            tools = log.read_text().splitlines()
            self.assertIn('snap', tools)
            self.assertNotIn('virsh', tools)
            self.assertNotIn('vagrant', tools)
            self.assertNotIn('qemu-system-x86_64', tools)
            self.assertNotIn('forbidden', tools)

    def test_list_bypasses_dependency_bootstrap(self):
        with tempfile.TemporaryDirectory() as directory:
            python = Path(directory) / 'python3'
            python.write_text('#!/bin/sh\nprintf "wizard: %s\\n" "$*"\n')
            python.chmod(0o755)
            # Force the detector to see QEMU as missing if called. --list must
            # bypass it and invoke Python even without a terminal.
            bash_env = Path(directory) / 'bash_env'
            bash_env.write_text('command() {\n'
                                ' if [[ $* == "-v qemu-system-x86_64" ]]; then return 1; fi\n'
                                ' builtin command "$@"\n}\n')
            result = subprocess.run(['bash', str(ROOT / 'host/bootstrap-microcloud.sh'), '--list'],
                                    env=dict(os.environ, PATH=f'{directory}:{os.environ["PATH"]}',
                                             BASH_ENV=str(bash_env)),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('configure-microcloud.py --list', result.stdout)
            self.assertNotIn('prerequisites', result.stdout)


if __name__ == '__main__':
    unittest.main()
