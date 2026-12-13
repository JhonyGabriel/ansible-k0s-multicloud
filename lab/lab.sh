#!/usr/bin/env bash
# Local lab shortcuts. Usage: lab/lab.sh <command> [args]
#
#   up [vms]        start the VMs (default: cp1 w1 w2)
#   halt [vms]      power off VMs (simulates a host that is down)
#   destroy [vms]   delete VMs
#   status          VM status
#   ping            test Ansible SSH and sudo on every inventory VM
#   play [args]     run playbooks/site.yml against the lab inventory
#                   e.g. lab/lab.sh play -e k0s_bootstrap=true
#   check           check the network criteria (lab/checks/network.yml)
#   reset-state     empty lab/state/mesh_peers.yml (use after destroying every VM)
set -euo pipefail

lab="$(cd "$(dirname "$0")" && pwd)"
repo="$(dirname "$lab")"
inv="$lab/inventory/hosts.yml"
state="$lab/state/mesh_peers.yml"
export ANSIBLE_CONFIG="$repo/ansible.cfg"
export VAGRANT_CWD="$lab"

reset_state() {
  mkdir -p "$(dirname "$state")"
  printf '# Lab mesh state. Reset with: lab/lab.sh reset-state\nmesh_peers: {}\n' > "$state"
  echo "state reset: $state"
}

[[ -f "$state" ]] || reset_state

cmd="${1:-help}"
shift || true
case "$cmd" in
  up)          vagrant up "$@" ;;
  halt)        vagrant halt "$@" ;;
  destroy)     vagrant destroy -f "$@" ;;
  status)      vagrant status ;;
  ping)        ansible -i "$inv" k0s_controllers:k0s_workers:k0s_decommission -b -m ansible.builtin.ping ;;
  play)        ansible-playbook -i "$inv" "$repo/playbooks/site.yml" "$@" ;;
  check)       ansible-playbook -i "$inv" "$lab/checks/network.yml" "$@" ;;
  reset-state) reset_state ;;
  *)           sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//' ;;
esac
