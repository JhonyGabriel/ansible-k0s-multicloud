# ansible-k0s-multicloud

Run one [k0s](https://k0sproject.io) Kubernetes cluster across **any mix of
cloud providers and on-prem machines**, managed by a single, idempotent Ansible
playbook.

The inventory is the source of truth: add a host and it joins the cluster;
remove it and it is drained, removed from etcd, reset and dropped from the
network. A second run with no changes reports `changed=0`.

```bash
ansible-playbook playbooks/site.yml -e k0s_bootstrap=true   # create
ansible-playbook playbooks/site.yml                         # reconcile
ansible-playbook playbooks/site.yml -e k0s_prune=true       # also remove what left the inventory
```

## Highlights

- **Own WireGuard full mesh** (`10.21.0.0/24`): every host has a direct tunnel to
  every other, no hub, no SaaS. Private keys are generated on the host and never
  leave it. k0s, etcd and Cilium only ever use mesh IPs.
- **Per-role nftables firewall on `wg0`**: workers cannot reach etcd, the
  controller join API or other kubelets, not even from inside the mesh.
- **Cilium** in VXLAN mode over the mesh, **without kube-proxy**, installed and
  kept by k0s itself.
- **gVisor on every worker**: a `ValidatingAdmissionPolicy` requires
  `runtimeClassName: gvisor` outside the exempt namespaces.
- **On-prem nodes kept at arm's length**: taint plus label, an admission policy
  that stops other namespaces from tolerating the taint, Pod Security
  `restricted` and default-deny Cilium network policies.
- **Safety switches**: bootstrap and prune are opt-in flags, removals are capped
  per run, controllers leave one at a time, and etcd quorum is checked before any
  removal. The whole removal plan is computed and validated before anything is
  touched.
- **Unreachable hosts are not failures**: they are skipped with a warning and
  keep their mesh peer on the others.
- **Pure Ansible**: no k0sctl, no extra Python packages (the filter plugins use
  the standard library only).
- **Tested**: offline preflight and filter tests, plus a Vagrant/VirtualBox lab
  with acceptance playbooks.

Every decision is recorded as an ADR in [docs/design.md](docs/design.md).

## Architecture

```mermaid
flowchart LR
    admin["Ansible machine<br/>(SSH + kubeconfig)"]

    subgraph A["Cloud provider A"]
        cp1["cp1<br/>controller<br/>10.21.0.1"]
        w1["w1<br/>worker<br/>10.21.0.11"]
    end
    subgraph B["Cloud provider B"]
        cp2["cp2<br/>controller<br/>10.21.0.2"]
        w2["w2<br/>worker<br/>10.21.0.12"]
    end
    subgraph H["On-prem site (behind NAT)"]
        w3["w3<br/>worker, zone=onprem<br/>10.21.0.50"]
    end

    cp1 <-. "WireGuard wg0" .-> cp2
    cp1 <-.-> w1
    cp1 <-.-> w2
    cp1 <-.-> w3
    cp2 <-.-> w1
    cp2 <-.-> w2
    cp2 <-.-> w3
    w1 <-.-> w2
    w1 <-.-> w3
    w2 <-.-> w3

    admin -- "22/tcp" --> A
    admin -- "22/tcp" --> B
    admin -- "port forward" --> H
```

Each dotted line is a direct WireGuard tunnel. On the internet a host exposes
only its WireGuard UDP port and SSH (and, optionally, the API on controllers for
admin IPs). Everything else travels inside `wg0`:

```mermaid
flowchart TB
    apps["Applications (gVisor sandboxes)"]
    cilium["Cilium: VXLAN overlay, kube-proxy replacement, network policies"]
    k0s["k0s: etcd + API on controllers · kubelet + NLLB Envoy on workers"]
    nft["nftables table inet k0s_mesh: per-role allow list on wg0"]
    wg["WireGuard full mesh wg0 · 10.21.0.0/24 · MTU 1380"]
    net["Internet / provider networks"]
    apps --> cilium --> k0s --> nft --> wg --> net
```

### What is allowed inside the mesh

| From | To | Ports |
| --- | --- | --- |
| all | all | ICMP, 8472/udp (VXLAN), 4240/tcp (Cilium health) |
| workers | controllers | 6443/tcp (API through the NLLB Envoy), 8132/tcp (konnectivity) |
| controllers | controllers | 2380/tcp (etcd), 6443, 8132, 9443/tcp (join) |

Workers open no ports to each other beyond VXLAN and health checks; the
apiserver reaches the kubelets through konnectivity tunnels that the workers open
themselves.

## How a run works

```mermaid
flowchart TD
    P["1. preflight<br/>validate inventory + state,<br/>skip unreachable hosts, pick leader"]
    ME["2. mesh: enter<br/>keys, wg0, nftables, ping"]
    C["3. k0s_common<br/>hostname, swap, sysctls, k0s binary"]
    BS["4. bootstrap<br/>(leader, only with k0s_bootstrap=true)"]
    CJ["5. controller join<br/>one at a time, rolling restart on SAN change"]
    WJ["6. gVisor + worker join"]
    POL["7. policies<br/>on-prem taints, RuntimeClass,<br/>admission policies, namespaces"]
    PR["8. prune<br/>list members; remove only with k0s_prune=true"]
    DE["9. decommission<br/>k0s reset + reboot of removed hosts"]
    ML["10. mesh: leave<br/>drop peers that left the cluster"]
    KC["11. kubeconfig<br/>admin.conf on the Ansible machine"]
    P --> ME --> C --> BS --> CJ --> WJ --> POL --> PR --> DE --> ML --> KC
```

A host leaves the mesh only in step 10, **after** it has left the cluster: the
drain and the `etcd leave` always still have a network path to it.

### Lifecycle of a host

```mermaid
stateDiagram-v2
    [*] --> Mesh: added to the inventory
    Mesh --> Member: join (1-hour token, deleted after use)
    Member --> Leftover: removed from the inventory or moved to k0s_decommission
    Leftover --> Member: added back
    Leftover --> Removed: run with k0s_prune=true (drain / etcd leave)
    Removed --> Reset: in k0s_decommission and reachable (k0s reset + reboot)
    Removed --> [*]: peer dropped from the mesh
    Reset --> [*]: peer dropped from the mesh
```

Without `k0s_prune=true`, a leftover host stays in the cluster and in the mesh,
and every run warns about it.

## Requirements

- **Ansible machine:** ansible-core 2.17 or newer with the `ansible.posix` and
  `community.general` collections; SSH access with sudo to the hosts.
- **Hosts:** Ubuntu 22.04 or 24.04, a public IP (or, on-prem, a router port
  forward for the WireGuard UDP port and SSH), outbound internet access (GitHub,
  helm.cilium.io and storage.googleapis.com).
- **Security groups** on each provider:

  | Port | Hosts | Source |
  | --- | --- | --- |
  | 51820/udp (or `wg_listen_port`) | all | 0.0.0.0/0 |
  | 22/tcp | all | the Ansible machine |
  | 6443/tcp | controllers | admin IPs (optional; not needed with an in-cluster access agent or an SSH tunnel) |

- Sizing per controller: 2 vCPU, 4 GB RAM, 40 GB SSD (about 50 workers).

```bash
ansible-galaxy collection install ansible.posix community.general
```

## Quick start

1. Describe your hosts in `inventory/hosts.yml` (better: in a private inventory,
   see below). Names become hostnames and node names; the `mesh_ip` of each host
   is fixed for its lifetime.

   ```yaml
   all:
     children:
       k0s_controllers:
         hosts:
           cp1: { ansible_host: 198.51.100.10, mesh_ip: 10.21.0.1 }
       k0s_workers:
         hosts:
           w1: { ansible_host: 198.51.100.20, mesh_ip: 10.21.0.11 }
           w2: { ansible_host: 192.0.2.30, mesh_ip: 10.21.0.12 }
           w-home-1:                         # on-prem, behind NAT
             ansible_host: 203.0.113.10
             mesh_ip: 10.21.0.50
             wg_endpoint: home.example.net:51821
             wg_listen_port: 51821
             wg_lan_ip: 192.168.10.21
             mesh_site: home
             k0s_zone: onprem
       k0s_decommission:
         hosts: {}
   ```

2. Check the inventory without touching any host:

   ```bash
   ansible-playbook playbooks/site.yml --tags preflight_inventory
   ```

3. Create the cluster (refused if any host already has `/var/lib/k0s`):

   ```bash
   ansible-playbook playbooks/site.yml -e k0s_bootstrap=true
   ```

4. Use it. Each run writes the admin kubeconfig next to the inventory (mode 600,
   ignored by git), pointing at the leader's public IP:

   ```bash
   KUBECONFIG=kubeconfig/admin.conf kubectl get nodes -o wide
   ```

5. Every pod outside `kube-system` must run under gVisor:

   ```yaml
   spec:
     runtimeClassName: gvisor
   ```

### Variables

Per host:

| Variable | Required | Default | Use |
| --- | --- | --- | --- |
| `ansible_host` | yes |  | Public IP used by SSH |
| `mesh_ip` | yes (active hosts) |  | Fixed IP on `wg0`, inside `mesh_cidr` |
| `wg_endpoint` | no | `ansible_host:wg_listen_port` | How peers reach the host (router IP or DDNS name) |
| `wg_listen_port` | no | `51820` | Local WireGuard UDP port |
| `mesh_site` | no |  | Hosts with the same value talk over `wg_lan_ip` |
| `wg_lan_ip` | with `mesh_site` |  | LAN IP of the host |
| `k0s_zone` | no |  | `onprem` applies the isolation taint and label (workers only) |

Global defaults live in [`inventory/group_vars/all.yml`](inventory/group_vars/all.yml)
(pinned versions, mesh range and MTU, gVisor, on-prem namespaces). The safety
switches `k0s_bootstrap`, `k0s_prune` and `k0s_prune_max` are meant for the
command line.

## Using a private inventory

This repository ships only examples. Keep each real environment (inventory, mesh
state, kubeconfig) in a **private** repository or directory, and point Ansible at
it. The mesh state file and the kubeconfig are resolved relative to the
inventory, so they land in your private tree:

```
my-cluster/                      # private
  inventory/
    hosts.yml
    group_vars/
      all/
        00-repo.yml  -> <this repo>/inventory/group_vars/all.yml
        10-env.yml   # your overrides (ansible_user, onprem_namespaces, ...)
      k0s_controllers.yml -> <this repo>/inventory/group_vars/k0s_controllers.yml
      k0s_workers.yml     -> <this repo>/inventory/group_vars/k0s_workers.yml
  state/mesh_peers.yml           # written by Ansible; public keys only, commit it
  kubeconfig/admin.conf          # admin credentials; never commit it
```

Run from this repository so its `ansible.cfg` (roles, filter plugins) applies:

```bash
ansible-playbook -i ../my-cluster/inventory/hosts.yml playbooks/site.yml
```

The lab ([lab/inventory](lab/inventory)) uses exactly this layout.

`state/mesh_peers.yml` holds no secrets, but it does contain your hosts' public
IPs and WireGuard public keys: keep it next to the private inventory, not in a
public fork.

## Operations

Every operation is: edit the inventory, run the same playbook.

**Add a worker:** add the host to `k0s_workers` with a free `mesh_ip` and run.
It joins the mesh, joins the cluster with a 1-hour token (deleted afterwards),
and the run waits until the node is Ready.

**Add controllers (1 to 3):** add both to `k0s_controllers` and run. Existing
controllers restart one at a time to regenerate certificates with the new SANs
(with a single controller the API is down for a few seconds), then the new ones
join one at a time. An even number of controllers is refused.

**Remove a worker:** delete it from the inventory (or move it to
`k0s_decommission`) and run with the prune:

```bash
ansible-playbook playbooks/site.yml -e k0s_prune=true
```

It is cordoned, drained and deleted (a powered-off node is deleted directly),
and only then dropped from the mesh. Without `k0s_prune=true` the playbook only
warns.

**Decommission:** move the host to `k0s_decommission` and run with
`-e k0s_prune=true`. After the prune, a reachable host gets `k0s reset`, loses
`wg0`, the nftables table, gVisor and the k0s files, and is rebooted. A host that
is down only leaves the mesh; if it comes back while still in the group, the
cleanup runs then. Afterwards, delete it from the inventory.

**Several hosts at once:** the prune refuses to remove more than `k0s_prune_max`
(default 1) before touching anything:

```bash
ansible-playbook playbooks/site.yml -e k0s_prune=true -e k0s_prune_max=2
```

**Shrink controllers (3 to 1):** keep one controller in the inventory and run
with `-e k0s_prune=true` twice; each run removes one etcd member. The second run
is refused if etcd is not healthy.

**Replace a dead controller:** rename it in the inventory (for example `cp2` to
`cp4`, with another `mesh_ip`). The first run with `-e k0s_prune=true` removes
`cp2` from etcd and defers the `cp4` join; the second run joins it.

**A host is down:** the run goes on with a warning, the host is skipped and stays
a peer on the others. The bootstrap is the exception: it needs every host.

**On-prem isolation:** hosts with `k0s_zone: onprem` get the
`topology.kubernetes.io/zone=onprem` label and the `zone=onprem:NoSchedule`
taint. Namespaces in `onprem_namespaces` get Pod Security `restricted` and a
deny-all network policy, with DNS allowed plus the rules in `onprem_netpol_allow`:

```yaml
onprem_namespaces: [app-home]
onprem_netpol_allow:
  app-home:
    egress:
      - toFQDNs: [{matchName: api.example.com}]
        toPorts: [{ports: [{port: "443", protocol: TCP}]}]
```

Namespaces removed from the list are not deleted. On the command line, pass the
list as JSON (`-e '{"onprem_namespaces": ["app-home"]}'`): the preflight refuses
a plain string.

**gVisor:** outside `gvisor_exempt_namespaces` (default: only `kube-system`) the
`k0s-gvisor-required` policy rejects pods without `runtimeClassName: gvisor`. A
second policy, `k0s-onprem-toleration`, rejects tolerating the on-prem taint
outside `onprem_namespaces` and `kube-system`. The policies reject pods, not
Deployments: if a Deployment creates no pods, look at the ReplicaSet events.

- To exempt a namespace (database, heavy disk I/O, hostNetwork), add it to
  `gvisor_exempt_namespaces`, keeping `kube-system`.
- To migrate a cluster that already runs workloads, run first with
  `-e k8s_admission_action=Warn`: the policies only warn.
- `cilium connectivity test` creates its own pods: run it with its namespace
  exempt, e.g. `-e '{"gvisor_exempt_namespaces": ["kube-system", "cilium-test-1"]}'`.

**Tags** must include the preflight, which picks the leader:
`--tags preflight,policies`.

## etcd runbook

Run on a healthy controller (`sudo`).

**List members:**

```bash
sudo k0s etcd member-list
```

**A controller join failed halfway** (the new host is listed but does not come
up): remove it from etcd and clean the host before trying again.

```bash
sudo k0s etcd leave --peer-address <mesh_ip of the new host>
```

```bash
sudo k0s reset
```

`k0s reset` runs on the failed host; reboot it afterwards. Then run the playbook
again.

**A dead member that will not come back:** run the playbook with the host out of
the inventory and `-e k0s_prune=true` (the prune refuses if a remaining member is
unhealthy), or run the `k0s etcd leave` above by hand.

**Quorum loss** (half or more of the members down): the API stops. If the members
do not come back, restore from a backup (`k0s backup` / `k0s restore`) on one
controller and recreate the others. The playbook does not automate this.

## Repository layout

```
ansible.cfg
inventory/hosts.yml          example inventory (documentation IPs)
inventory/group_vars/        pinned versions, switches, network ranges
state/mesh_peers.yml         empty mesh state template
playbooks/site.yml           the only playbook
roles/                       preflight, mesh, k0s_common, k0s_controller, gvisor,
                             k0s_worker, k8s_policies, k0s_prune,
                             k0s_decommission, kubeconfig
filter_plugins/              inventory validation, mesh state, prune plan
tests/                       offline tests and lab acceptance playbooks
lab/                         local VMs (VirtualBox + Vagrant), see lab/README.md
docs/design.md               design and ADRs
```

## Testing

Offline (no hosts), on the Ansible machine:

```bash
tests/run.sh
```

It runs the filters' YAML scenarios (`tests/scenarios/`), the unit tests and
every inventory in `tests/cases/` against the preflight. Passing cases must also
report `changed=0`. `tests/run.sh <text>` runs only the cases whose name
contains `<text>`.

On the lab VMs ([lab/README.md](lab/README.md)):

```bash
lab/lab.sh play -e k0s_bootstrap=true
```

```bash
lab/lab.sh check
```

```bash
ANSIBLE_CONFIG=ansible.cfg ansible-playbook -i lab/inventory/hosts.yml tests/lab/cluster.yml
```

```bash
ANSIBLE_CONFIG=ansible.cfg ansible-playbook -i lab/inventory/hosts.yml tests/lab/onprem.yml
```

`onprem.yml` needs an on-prem worker in the lab inventory (the commented `w3`
variant) and a previous run with `-e '{"onprem_namespaces": ["lab-onprem"]}'`.

## Limitations

- Upgrades of k0s, Cilium and gVisor are out of scope: versions are pinned and
  the preflight refuses a host with another k0s version.
- No OS hardening (disk encryption, Secure Boot, SSH policy).
- No ingress; the suggested path is Cilium's Gateway API.
- DDNS endpoints are resolved only when WireGuard loads its configuration; a
  re-resolve timer is not implemented yet.
- CGNAT is not supported: every host must be reachable on a UDP port.
- Root on an on-prem node can still use the cilium-agent token and forge VXLAN
  identities (accepted risks, see ADR-013 in [docs/design.md](docs/design.md)).

## License

Licensed under the [Apache License, Version 2.0](LICENSE). See [NOTICE](NOTICE)
for the copyright notice.
