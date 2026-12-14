require 'shellwords'

module ProjectVM
  DEFAULT_TOOLS = %w[deps doppler helm argocd kubectl python docker githubcli zsh vscode dotnet rider microk8s].freeze

  def self.agent_triggers(config, root, profile)
    script = File.join(root, 'host', 'vm-agents.sh')
    # All three commands can provision a new guest. Registration is per UUID.
    config.trigger.after :up, :reload, :provision do |trigger|
      trigger.info = 'Registering desktop agents if needed'
      trigger.on_error = :continue
      trigger.run = { inline: Shellwords.join(['/bin/bash', script, 'ensure', profile]) }
    end

    # Save the UUID while Vagrant still has it. A cancelled destroy keeps its ID.
    id = File.join(profile, '.vagrant/machines/vm/libvirt/id')
    return unless File.file?(id)

    uuid = File.read(id).strip
    config.trigger.after :destroy do |trigger|
      trigger.info = 'Cleaning up desktop agent forwarding for destroyed VM'
      trigger.run = { inline: Shellwords.join(['/bin/bash', script, 'cleanup', profile, uuid]) }
    end
  end

  def self.provision(config, repository: nil, tools: DEFAULT_TOOLS, git_signing:)
    root = File.expand_path('..', __dir__)
    guest_dir = '/home/ubuntu/.cache/devsetups/provisioning'
    config.ssh.forward_agent = true

    # Refresh the staged playbook on every provision, including edits to local roles.
    config.vm.provision 'prepare_provisioning_dir', type: 'shell', privileged: false, inline: "mkdir -p #{guest_dir}/roles"
    config.vm.provision 'upload_playbook', type: 'file', source: File.join(root, 'main.yml'), destination: "#{guest_dir}/main.yml"
    config.vm.provision 'upload_roles', type: 'file', source: File.join(root, 'roles', '.'), destination: "#{guest_dir}/roles"

    config.vm.provision 'install_tools', type: 'ansible_local' do |ansible|
      ansible.provisioning_path = guest_dir
      ansible.playbook = 'main.yml'
      ansible.tags = tools
      ansible.extra_vars = { state: 'present', target_hosts: 'all' }
    end

    if repository
      config.vm.provision 'checkout_project', type: 'shell', privileged: false,
        env: { 'REPOSITORY_NAME' => repository },
        path: File.join(__dir__, 'checkout_project.sh')
    end

    if git_signing
      agent_triggers(config, root, Dir.pwd)
      config.vm.provision 'setup_git_signing', type: 'shell', privileged: false,
        env: {
          'GIT_NAME' => ENV['GIT_NAME'],
          'GIT_EMAIL' => ENV['GIT_EMAIL']
        },
        path: File.join(__dir__, 'setup_git_gpg_signing.sh')
      config.vm.provision 'validate_setup', type: 'shell', privileged: false,
        args: ['--forwarded-agent'], path: File.join(__dir__, 'provision_validate_setup.sh')
    end
  end
end
