# Local lab (VirtualBox + Vagrant)

Ubuntu 24.04 VMs that simulate hosts on different providers, to test the
playbook and the cluster before a real environment.

| VM | "Public" IP | mesh_ip | RAM | NIC MTU | Starts by default |
|----|-------------|---------|-----|---------|-------------------|
| cp1 | 198.51.100.10 | 10.21.0.1 | 2 GB | 1500 | yes |
| w1 | 198.51.100.20 | 10.21.0.11 | 1.5 GB | 1500 | yes |
| w2 | 198.51.100.30 | 10.21.0.12 | 1.5 GB | 1450 | yes |
| w3 | 198.51.100.40 | 10.21.0.13 | 1.5 GB | 1460 | no (add-a-worker / on-prem tests) |
| cp2, cp3 | .11, .12 | 10.21.0.2, .3 | 1.5 GB | 1500 | no (phase 2) |

The host-only network `198.51.100.0/24` (TEST-NET-2) plays the internet: the
preflight refuses WireGuard endpoints on private IPs but accepts the
documentation ranges. The host machine is `198.51.100.1`.

## Prerequisites (once)

1. **HashiCorp's Vagrant, not the apt one.** Ubuntu's `vagrant` 2.2.19 does not
   support VirtualBox 7.x, and installing it can make apt remove VirtualBox.

   ```bash
   sudo apt remove vagrant vagrant-libvirt
   ```

   ```bash
   wget -O- https://apt.releases.hashicorp.com/gpg | sudo gpg --dearmor -o /usr/share/keyrings/hashicorp-archive-keyring.gpg
   ```

   ```bash
   echo "deb [signed-by=/usr/share/keyrings/hashicorp-archive-keyring.gpg] https://apt.releases.hashicorp.com $(lsb_release -cs) main" | sudo tee /etc/apt/sources.list.d/hashicorp.list
   ```

   ```bash
   sudo apt update && sudo apt install vagrant virtualbox
   ```

2. **Allow the host-only range** (by default VirtualBox only accepts 192.168.56.0/21):

   ```bash
   echo '* 198.51.100.0/24' | sudo tee -a /etc/vbox/networks.conf
   ```

3. **KVM:** if `vagrant up` fails with `VERR_VMX_IN_VMX_ROOT_MODE`, KVM holds
   VT-x. Unload it while you use the lab:

   ```bash
   sudo modprobe -r kvm_intel kvm
   ```

4. **Box** (~1 GB download):

   ```bash
   vagrant box add bento/ubuntu-24.04 --provider virtualbox
   ```

The key `~/.ssh/id_rsa.pub` is installed for the `vagrant` user of each VM
(another key: `LAB_SSH_PUBKEY=/path/to/key.pub`).

## Usage

Everything goes through `lab/lab.sh` (works from any directory):

```bash
lab/lab.sh up
```

```bash
lab/lab.sh ping
```

```bash
lab/lab.sh play -e k0s_bootstrap=true
```

```bash
lab/lab.sh check
```

| Command | What it does |
|---------|--------------|
| `up [vms]` / `halt [vms]` / `destroy [vms]` | Vagrant in the lab directory |
| `ping` | Ansible SSH + sudo on every inventory host |
| `play [args]` | `playbooks/site.yml` with the lab inventory |
| `check` | network criteria: MTU 1380, peers = state, ping between mesh IPs, 2380/9443/10250 blocked from the workers |
| `reset-state` | empties `lab/state/mesh_peers.yml` (after destroying every VM) |

Cluster and on-prem acceptance checks live in `tests/lab/`:

```bash
ANSIBLE_CONFIG=ansible.cfg ansible-playbook -i lab/inventory/hosts.yml tests/lab/cluster.yml
```

## How the lab is wired to the repository

- `lab/inventory/group_vars/all/00-repo.yml` and the group files are symlinks to
  `inventory/group_vars/`: changes in the repository apply to the lab
  automatically. If a new group file appears there (e.g. `k0s_decommission.yml`),
  link it here too. This is also the pattern for a private inventory (see the
  main README).
- `10-lab.yml` overrides only what is needed: the `vagrant` user and SSH without
  host key checking (the VMs are recreated often). The mesh state file follows
  the inventory, so the lab uses `lab/state/mesh_peers.yml` (ignored by git).

## Scenarios

| Test | How to simulate |
|------|-----------------|
| Second run without changes | `play` twice; the second with `changed=0` |
| Add a worker | uncomment `w3` in the inventory, `up w3`, `play` |
| Host down | `halt w2`, `play` (it stays a peer on the others) |
| Prune / decommission | move the host to `k0s_decommission` or delete it from the inventory, `play -e k0s_prune=true` |
| On-prem isolation | the `w3` variant with `k0s_zone: onprem`, then `tests/lab/onprem.yml` |
| Phase 2 | `up cp2 cp3` and uncomment them in the inventory (~8 GB of RAM with everything on) |

**Not covered by the lab:** security groups and ports seen from the internet,
real NAT and port forwarding, IP changes through DDNS, latency between
providers. Note: every VM has the same VirtualBox NAT NIC (`10.0.2.15`, default
route), which does not exist in production; if Cilium or k0s ever pick that
interface, the symptom shows up here first.

**Known VirtualBox quirk:** a VM sometimes hangs at boot with `rcu_preempt`
stalls. `vagrant halt -f <vm>` and `up` again, or destroy and recreate it.
