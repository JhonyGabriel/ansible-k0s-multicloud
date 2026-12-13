# Design: multi-provider k0s with Ansible

Revision 3 · December 2026

## Summary and scope

A pure Ansible playbook reconciles a k0s cluster with the inventory: a host
added to the inventory joins the cluster, a host removed from it leaves. Hosts
can live on any cloud provider or on-prem, linked by their own WireGuard mesh.

**In this version:**

- Cluster bootstrap, join and removal (prune) of controllers and workers.
- Decommission: `k0s reset` on a removed host while it still answers over SSH.
- WireGuard full mesh in `10.21.0.0/24`, with a per-role nftables firewall on `wg0`.
- Cilium as the CNI, without kube-proxy.
- gVisor on every worker, required by admission policy outside exempt namespaces.
- On-prem node isolation: taint, Pod Security `restricted` and default-deny network policies.
- Manual runs, static inventory in git, Ubuntu Server 22.04 or 24.04.

**Out of this version:** k0s and Cilium upgrades, CI-driven runs, OS hardening
and ingress (see "Open items and out of scope").

**Pinned versions:** k0s `v1.36.8+k0s.0`, Cilium `1.20.5`, gVisor `20261207.4`:
the newest patches of the chosen minors in December 2026.

## Architecture

Every host, on any provider or on-prem, is a peer of the WireGuard mesh. k0s
and Cilium use only mesh IPs; on the internet only the tunnel and admin ports
are open.

Layers, bottom to top: internet, WireGuard mesh (`wg0`), k0s (etcd on the
controllers, NLLB on the workers), Cilium VXLAN inside the mesh, gVisor
sandboxes and, finally, the applications. The README has diagrams.

## Architecture decisions (ADRs)

All decisions below are accepted.

| ADR | Decision |
| --- | --- |
| 001 | Pure Ansible, no k0sctl |
| 002 | Inventory as the source of truth, with reconciliation |
| 003 | WireGuard full mesh managed by Ansible, no hub |
| 004 | Mesh in 10.21.0.0/24, fixed IP per host, AllowedIPs /32 |
| 005 | Cilium as CNI: VXLAN over wg0, no kube-proxy |
| 006 | Fixed MTU of 1380 on wg0 |
| 007 | Control plane on etcd: 1 controller first, 3 later |
| 008 | API reached by IP, with NLLB on the workers |
| 009 | Minimal security groups and per-role nftables on wg0 |
| 010 | Removal with opt-in prune, and decommission when reachable |
| 011 | Safety switches against accidental destruction |
| 012 | On-prem hosts accepted as workers, with network conditions |
| 013 | On-prem node isolation inside Kubernetes |
| 014 | No OS hardening in this version |
| 015 | Upgrades out of scope, pinned versions |
| 016 | gVisor on every worker, required by admission policy |

### ADR-001: pure Ansible, no k0sctl

**Context:** k0sctl installs clusters declaratively, but it does not remove
hosts that leave its configuration by itself.

**Decision:** the whole lifecycle is done by Ansible roles calling the `k0s`
binary directly.

**Rejected alternative:** Ansible rendering a `k0sctl.yaml`. Less code, but the
prune and the mesh would have to live outside k0sctl anyway.

**Consequence:** more code to maintain, in exchange for full control over join,
prune, networking and safety checks.

### ADR-002: inventory as the source of truth

**Context:** the goal is to add or remove a host by editing the inventory only.

**Decision:** each run compares the inventory with the real state (nodes, etcd
members, ControlNode objects, WireGuard peers) and fixes the difference. A
second run without changes changes nothing.

**Consequence:** the inventory in git is the change log of the cluster. The host
name in the inventory becomes the hostname and the node name, which is how the
prune identifies each host.

### ADR-003: WireGuard full mesh managed by Ansible

**Context:** there is no private network between different providers, and
Kubernetes requires every node to reach every other node.

**Decision:**

- Each host is a WireGuard peer with a direct tunnel to every other host.
  Ansible renders the configuration. There is no server and no hub: Ansible only
  coordinates, and only while it runs.
- The set of peers comes from the state file `state/mesh_peers.yml` (next to the
  inventory), versioned with the inventory and maintained by Ansible. For each
  peer it stores the role, `mesh_ip`, endpoint and public key.
- A host enters the state when it appears in the inventory. It leaves the state
  (and the mesh) only after it has left the cluster: worker deleted by the
  prune, or controller out of etcd. If it is in `k0s_decommission` and
  reachable, it also waits for the `k0s reset`.
- The public key is collected once, the first time the host is reached, and then
  read from the state. A host that is down during a run keeps its peer
  configured on the others.

**Rejected alternatives:**

- Netbird or Headscale: they traverse NAT, but require hosting one more control
  plane or depending on SaaS. Unneeded because every host has a public IP.
- The CNI's own WireGuard directly over public IPs: exposes etcd and kubelet on
  the internet, protected only by firewall and TLS.
- A hub on the controllers: losing a controller would break pod networking, and
  all worker-to-worker traffic would go through them.
- Removing a host from the mesh as soon as it leaves the inventory: drain and
  `etcd leave` would lose access to the host, pods would hang in `Terminating`
  and etcd would keep a dead member.

**Consequences:**

- The number of tunnels grows with the square of the number of hosts. No
  relevant impact below hundreds of nodes.
- The private key is generated on the host and never leaves it. The state file
  holds public keys only.
- A host removed from the inventory without `k0s_prune=true` stays in the mesh
  and in the cluster, with a warning on every run.
- Cutting a host off the mesh urgently (compromised host) requires the prune or
  an emergency isolation playbook, which is out of scope.

### ADR-004: mesh addressing

**Decision:**

- Range `10.21.0.0/24`, chosen because it is uncommon and avoids clashing with
  existing networks.
- Each host declares a fixed `mesh_ip` in the inventory. Removing a host does not
  renumber the others.
- Each peer gets `AllowedIPs` with a single address (`mesh_ip/32`). A host cannot
  use another host's IP, because its key is only valid for its own IP.
- wg0 gets `Address = <mesh_ip>/24`. The connected route covers the whole mesh,
  so a new peer needs no route of its own and `wg syncconf` is enough.
- Pods and services use the k0s default ranges: `10.244.0.0/16` and `10.96.0.0/12`.

**Consequence:** the preflight aborts on a duplicate IP, an IP outside the
range, or a `mesh_ip` still held by another peer of the state file.

### ADR-005: Cilium as the CNI

**Context:** WireGuard drops packets whose destination is not in `AllowedIPs`.
Each node's pod CIDR is only known after the cluster assigns it, so routing pod
packets straight through wg0 does not work.

**Decision:**

- Cilium in VXLAN tunnel mode over wg0: every packet goes from node IP to node IP.
- No Cilium encryption of its own, because wg0 already encrypts.
- kube-proxy disabled in k0s. Cilium replaces it and reaches the API through
  `localhost:7443`, the local NLLB Envoy. The name rather than `127.0.0.1`,
  because on hosts with IPv6 k0s binds Envoy only on `[::1]` (seen on a cloud
  VM); Cilium tries both addresses.
- IPAM in `kubernetes` mode. Cilium's default (cluster-pool `10.0.0.0/8`) would
  overlap the mesh.
- Installed through k0s `spec.extensions.helm`: k0s itself applies and keeps the chart.
- cilium-operator gets anti-affinity against `topology.kubernetes.io/zone=onprem`,
  because it tolerates every taint and has broad permissions.
- Cilium uses only wg0 as its device (`devices: wg0`). Otherwise it serves
  NodePorts on every interface, the public one included. An ingress (out of
  scope) will have to add the public interface explicitly.
- `MTU` pinned to the wg0 value and `rollOutCiliumPods` enabled: without it,
  chart configuration changes never reach the pods.

**Rejected alternatives:** kube-router (the k0s default) and Calico. Envoy is not
an alternative: it is a layer 7 proxy that Cilium and NLLB already use internally.

**Consequence:** Cilium pods run only on workers. Until there is a worker,
Cilium, CoreDNS and the other system pods stay pending, which is expected.

### ADR-006: fixed MTU of 1380 on wg0

**Context:** `wg-quick` derives the wg0 MTU from the outgoing interface, and
providers have different MTUs (1500, GCP 1460, OpenStack 1450, PPPoE 1492).
With different MTUs per node, compatibility depends on path MTU discovery,
which often fails inside tunnels.

**Decision:** every host uses `MTU = 1380` on wg0. Cilium reads the wg0 MTU and
subtracts the VXLAN overhead.

**Consequence:** the MTU is equal across the mesh, with negligible throughput
loss. If a host has a path with an MTU below 1460, the value is revisited.

### ADR-007: control plane topology

**Decision:**

- k0s embedded etcd, without `--single`, so growing is just editing the inventory.
- Start with 1 controller and move to 3. An even number of controllers in the
  inventory is refused: with 2 members, losing either one stops the API.
- Controllers run no workloads (no `--enable-worker`).
- Size per controller: 2 vCPU, 4 GB RAM, 40 GB SSD. Covers about 50 workers per
  the k0s sizing table.
- The 3 controllers sit in nearby regions, because etcd is latency-sensitive.

**Topology changes:**

- **Grow (1 to 3):** the new controllers join one at a time in the same run. The
  run aborts at the first join that does not become a healthy etcd member.
  Recovery follows the etcd runbook in the README.
- **Shrink (3 to 1):** the inventory goes straight to 1 controller, and the prune
  removes one per run. Between the two runs etcd has 2 members, an accepted
  window. The second run happens only after the first succeeds, and the quorum
  check of ADR-011 refuses the prune if a remaining member is unhealthy.
- **Replace a controller:** while an etcd member is outside the inventory, the
  join of new controllers is deferred with a warning. The replacement becomes two
  runs: the first, with `k0s_prune=true`, removes the old member; the second
  joins the new one. So etcd never has a dead member and a joining one at the
  same time.

**Consequence:** no high availability until phase 2. An even member count exists
only in the cluster, during the windows above, never in the inventory.

### ADR-008: API access by IP, with NLLB

**Decision:**

- No DNS name. The API certificates carry the public and mesh IPs of every controller.
- No virtual IP: keepalived does not work across providers.
- NLLB enabled from the start: a local Envoy on each worker spreads the
  connections over all controllers.
- When the SAN list changes (a controller joining or leaving), the controllers
  restart one at a time to regenerate the certificates. Each restart starts only
  when the previous one is back and etcd is healthy.

**Consequences:**

- Going from 1 to 3 controllers needs no worker reconfiguration.
- In phase 1, with a single controller, the SAN restart causes a short API outage.
- The admin kubeconfig points at the public IP of a controller.

### ADR-009: firewall

**Decision:**

- Each provider's security group opens only the WireGuard port, SSH from the
  Ansible machine and, optionally, the API on the controllers from admin IPs.
- Inside wg0, an nftables table rendered by Ansible allows only the ports of each
  role (matrix in the Firewall section). Each healthy host filters what it
  receives, so root on a compromised host does not change what the others accept.
- The kubelet (10250/tcp) is not allowed on wg0: the apiserver reaches it through
  konnectivity (below).
- ufw is not used: it conflicts with the Cilium rules. The nftables table only
  filters what enters through wg0.

**Konnectivity:** controllers are neither nodes nor run Cilium, so they cannot
reach the pod network. k0s enables konnectivity by itself: an agent on each
worker opens an outbound tunnel to the controllers (8132/tcp). The apiserver
uses that tunnel for `kubectl logs`, `exec` and `port-forward`, for admission
webhooks and for aggregated APIs such as metrics-server.

### ADR-010: host removal

**Decision:**

- Prune only with `k0s_prune=true`. Leftover workers are cordoned, drained and
  deleted. Leftover controllers leave etcd (`k0s etcd leave`) and their
  ControlNode is deleted.
- The drain has a timeout. If the node is `NotReady`, or the host did not answer
  over SSH in this run (a node that just went down still shows Ready for about
  40 s), it is deleted directly, without waiting for its pods.
- Decommission acts only on a host that already left the cluster: if it is still
  a node or an etcd member, the playbook warns that the prune is missing.
- Hosts in `k0s_decommission` that answer over SSH get `k0s reset`, lose wg0 and
  the nftables table, and are rebooted.
- Hosts in `k0s_decommission` that do not answer are skipped with a warning.
- In every case, the peer leaves the mesh only after the host left the cluster (ADR-003).

### ADR-011: safety switches against accidental destruction

**Decision:**

- Creating a cluster from scratch requires `k0s_bootstrap=true`. With no live
  controller and without that flag, the playbook aborts.
- The bootstrap is also refused if any inventory host already has k0s data.
- Removals are limited to `k0s_prune_max` hosts per run, and controllers leave
  one at a time.
- The playbook refuses to remove the last controller, to leave etcd without
  quorum, or to remove a controller while a remaining member is unhealthy. Each
  member's health is read on the leader through the etcd peer port (`/version`
  with the k0s peer certificates, over HTTP/1.1), because a remaining member may
  already be outside the inventory (3 to 1 reduction).
- A preflight or mesh failure on any reachable host stops the whole run. An
  unreachable host is not a failure: it gets a warning and is skipped in the
  next steps, but it stays a peer on the other hosts.

### ADR-012: on-prem hosts

**Decision:** on-prem hosts join as workers, never as controllers. Network conditions:

- The host must receive UDP from outside, directly or through a router port
  forward (`wg_endpoint` with the public IP and port).
- SSH from the Ansible machine also needs a port forward on the router.
- Several hosts behind the same IP use different ports. Hosts at the same site
  (`mesh_site`) connect through their LAN IP.
- A dynamic IP is accepted with a DDNS name in `wg_endpoint`. WireGuard resolves
  the name only when it loads the configuration, so a re-resolve timer
  (`reresolve-dns.sh` from wireguard-tools) is needed on hosts with a DDNS peer.
  **Not implemented yet** (see "Open items"); until then, re-run the playbook or
  restart `wg-quick@wg0` after an IP change.
- CGNAT, or NAT without a port forward: the preflight aborts.

### ADR-013: on-prem node isolation in Kubernetes

**Context:** an on-prem host has a higher risk of being compromised. The goal is
to limit what it can reach until the compromise is detected.

**Decision:**

- NodeRestriction declared explicitly on the API: the kubelet only reads the
  secrets of pods scheduled on its own node.
- On-prem hosts get the `zone=onprem:NoSchedule` taint and the
  `topology.kubernetes.io/zone=onprem` label. Only workloads that ask for it run
  there, and nothing with sensitive credentials.
- System deployments that tolerate every taint (such as cilium-operator) get
  anti-affinity against `zone=onprem`.
- In the `onprem_namespaces`: Pod Security `restricted` and a Cilium policy that
  denies everything, allowing only DNS and the rules declared in
  `onprem_netpol_allow`.
- The deny policy was written only after the test that checks it. In a
  `CiliumNetworkPolicy`, `ingress: [{}]` denies everything, the opposite of the
  same snippet in a `NetworkPolicy`.

**Risks accepted in this version:**

- ~~The taint alone prevents nothing: any pod, in any namespace, can declare the
  toleration.~~ Closed by ADR-016: an admission policy rejects the toleration
  outside `onprem_namespaces` and `kube-system`.
- NodeRestriction only limits the kubelet. Root on the on-prem node also obtains
  the cilium-agent service account token, which has cluster-wide permissions.
- In tunnel mode, Cilium carries the security identity in the VXLAN header. Root
  on the on-prem node can forge packets with any identity and bypass the network
  policies of the other nodes.
- The two risks above remain accepted. ADR-016 lowers the chance of reaching root
  through a pod escape, but does not change the impact nor cover direct access to
  the host (ADR-014).

### ADR-014: no OS hardening in this version

**Decision:** a `hardening` role (LUKS with TPM, Secure Boot, key-only SSH) was
taken out of scope. On-prem host protection relies on the network and
Kubernetes isolation of ADRs 009, 013 and 016.

### ADR-015: upgrades out of scope

**Decision:** k0s, Cilium and gVisor versions are pinned in `group_vars`. The
playbook does not upgrade versions in this phase and aborts if it finds a host
with a k0s version other than the pinned one.

### ADR-016: gVisor on every worker

**Context:** a compromised pod that exploits a kernel bug gains root on the node.
On an on-prem node that leads straight to the risks accepted in ADR-013. Also,
any pod could tolerate the on-prem taint.

**Decision:**

- Every worker gets gVisor (`runsc` and `containerd-shim-runsc-v1`, version pinned
  in `gvisor_version`, verified against the release checksum), registered in the
  k0s containerd through a drop-in in `/etc/k0s/containerd.d/`. The default
  runtime stays `runc`.
- The `gvisor` RuntimeClass (handler `runsc`) is created in step 7.
- The `k0s-gvisor-required` admission policy rejects pods without
  `runtimeClassName: gvisor` outside `gvisor_exempt_namespaces`. `kube-system` is
  mandatory in that list, because Cilium, konnectivity and NLLB need the real
  kernel. Other namespaces join the list only by explicit decision (databases,
  heavy disk I/O, hostNetwork, GPU), and never an on-prem namespace.
- The `k0s-onprem-toleration` admission policy rejects tolerating the on-prem
  taint, including tolerating every taint, outside `onprem_namespaces` and
  `kube-system`. On a pod update it only rejects pods that add the toleration.
- Both policies use `k8s_admission_action`: `Deny` (default) or `Warn`, to
  migrate a cluster that already runs workloads.
- Cilium uses `socketLB.hostNamespaceOnly: true`. gVisor has its own network
  stack and bypasses socket load balancing; without this option gVisor pods
  cannot reach Services (seen in the lab: DNS failed). `runc` pods then use
  per-packet load balancing.

**Consequences:**

- The policies reject the pod, not the Deployment: a non-compliant Deployment is
  accepted, and the error shows in the ReplicaSet events.
- Every application pays the gVisor cost: slower disk and network I/O and a few
  tens of MB per pod. Some system calls do not exist in gVisor.
- Tools that create their own pods (for example `cilium connectivity test`) need
  an exempt namespace while they run.

## Inventory, variables and repository

The inventory has three groups: `k0s_controllers`, `k0s_workers` and
`k0s_decommission`. A host may be in only one of them, and the host name is the
node name.

```yaml
all:
  children:
    k0s_controllers:
      hosts:
        cp1: { ansible_host: 198.51.100.10, mesh_ip: 10.21.0.1 }
    k0s_workers:
      hosts:
        w1:  { ansible_host: 198.51.100.20, mesh_ip: 10.21.0.11 }
        w2:  { ansible_host: 192.0.2.30,    mesh_ip: 10.21.0.12 }
        w-home-1:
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

The IPs and names above are examples (documentation ranges).

### Per-host variables

| Variable | Required | Default | Use |
| --- | --- | --- | --- |
| `ansible_host` | yes |  | Public IP used by SSH |
| `mesh_ip` | yes (active hosts) |  | Fixed IP on wg0, inside `mesh_cidr` |
| `wg_endpoint` | no | `ansible_host:wg_listen_port` | Address the peers use to reach the host (router IP or DDNS) |
| `wg_listen_port` | no | 51820 | Local WireGuard UDP port |
| `mesh_site` | no | empty | Hosts with the same value connect through `wg_lan_ip` |
| `wg_lan_ip` | with `mesh_site` |  | Local network IP, used between hosts of the same site |
| `k0s_zone` | no | empty | `onprem` applies the isolation taint and label |

### Global variables (`inventory/group_vars/all.yml`)

| Variable | Default | Use |
| --- | --- | --- |
| `k0s_version` | `v1.36.8+k0s.0` | Pinned k0s version |
| `cilium_version` | `1.20.5` | Pinned Cilium chart version |
| `gvisor_version` | `20261207.4` | Pinned gVisor release |
| `mesh_cidr` | `10.21.0.0/24` | Mesh range |
| `mesh_mtu` | `1380` | wg0 MTU on every host |
| `mesh_state_file` | `<inventory>/../state/mesh_peers.yml` | Mesh state file |
| `kubeconfig_path` | `<inventory>/../kubeconfig/admin.conf` | Admin kubeconfig |
| `k0s_bootstrap` | `false` | Allows creating the cluster from scratch |
| `k0s_prune` | `false` | Allows removing hosts that left the inventory |
| `k0s_prune_max` | `1` | Maximum hosts removed per run |
| `onprem_namespaces` | `[]` | Namespaces that may run on on-prem nodes |
| `onprem_netpol_allow` | `{}` | Network allowances per on-prem namespace |
| `gvisor_exempt_namespaces` | `[kube-system]` | Namespaces where pods may skip gVisor |
| `k8s_admission_action` | `Deny` | `Deny` or `Warn` for the admission policies |

No secret is stored in the repository. WireGuard private keys stay on the hosts,
and the mesh state file holds public keys only. Join tokens are created on the
fly, are valid for 1 hour and are deleted from the host right after the join.
The admin kubeconfig is written locally with mode 600 and ignored by git.

## site.yml flow

`site.yml` runs the roles in this order, and each step starts only when the
previous one finished on every host.

1. **preflight** (every host, including decommission)
   - Hosts that do not answer over SSH get a warning and stay out of the
     `k0s_reachable` group used by the next steps. Any other failure on a
     reachable host aborts the run.
   - Validates that each host is in a single group, with a unique `mesh_ip`
     inside `mesh_cidr` and no conflict with the state file.
   - Refuses an even number of controllers and `k0s_zone: onprem` on controllers.
   - Checks SSH access, Ubuntu 22.04 or 24.04 and any installed k0s version.
   - Picks the leader: the first inventory controller with k0s running. If there
     is none, it aborts, unless `k0s_bootstrap=true` and no host has k0s data
     (`/var/lib/k0s`; the binary and `k0s.yaml` do not count, because the
     playbook installs them before the bootstrap).
   - If an etcd member is outside the inventory, marks the controller join as
     deferred in this run.
2. **mesh: enter** (state file peers plus new inventory hosts; `any_errors_fatal`)
   - Installs `wireguard-tools` and `nftables`.
   - Generates `/etc/wireguard/private.key` (mode 600) only if missing. Collects
     the public key of new hosts and writes it to the state file.
   - Renders `wg0.conf` with `Address = <mesh_ip>/24`, `MTU = 1380`, one peer per
     state entry, `AllowedIPs` of `mesh_ip/32`, and the LAN IP as endpoint when
     the `mesh_site` matches. On-prem hosts use `PersistentKeepalive = 25`.
   - The private key enters wg0 through `PostUp` and never appears in `wg0.conf`
     nor goes through Ansible. The route comes from the mesh `/24` (`Table = off`).
   - Applies with `wg syncconf`, without taking the interface down, and enables
     `wg-quick@wg0`. `syncconf` clears the interface key if it is missing from the
     configuration, so the key is injected into its input, read from the file. If
     the key active on wg0 differs from the state, it is restored.
   - Renders and applies the `inet k0s_mesh` nftables table (matrix in the
     Firewall section) with an atomic replace. Hosts waiting for prune keep their
     role in the rules.
   - The table is loaded at boot by its own service (`k0s-mesh-nftables`), before
     wg0. Ubuntu's `nftables.service` is not used, because the default
     `/etc/nftables.conf` runs `flush ruleset` and would wipe the Cilium rules.
   - Pings every other `mesh_ip` from each host, with retries (the first
     handshake with an on-prem host may wait for the keepalive).
3. **k0s_common** (active hosts)
   - Sets the hostname to the inventory name, and tells cloud-init to keep it
     (`preserve_hostname: true`).
   - Turns swap off and loads the kernel modules and sysctls Kubernetes needs.
   - Downloads the pinned k0s binary and verifies its checksum.
4. **k0s_controller: bootstrap** (leader only, only when there is no cluster)
   - Writes `/etc/k0s/k0s.yaml`, runs `k0s install controller` and waits only for
     the API. Cilium comes up once there is a worker.
5. **k0s_controller: join** (new controllers, one at a time; skipped if deferred)
   - The leader creates a token with `k0s token create --role=controller --expiry=1h`, under `no_log`.
   - The token is written to `/etc/k0s/join-token` (mode 600) on the new host,
     which runs `k0s install controller --token-file` with the same `k0s.yaml`.
   - Waits for the host to become an etcd member. If it does not, the run aborts.
   - Deletes the token file.
   - If the SANs changed, restarts the existing controllers one at a time,
     waiting for the API and etcd between each.
6. **gvisor + k0s_worker: join** (workers)
   - Installs gVisor and its containerd drop-in on every worker.
   - The leader creates a 1-hour worker token, under `no_log`, written to
     `/etc/k0s/join-token` (mode 600) on the host.
   - The host runs `k0s install worker --token-file`, with `--node-ip=<mesh_ip>`
     in the kubelet arguments and, if on-prem, the isolation label and taint.
   - Waits for the node to be Ready and deletes the token file.
   - Only when a worker joined in this run: waits for the Cilium pod on the new
     node and for the `Available` condition of cilium-operator and CoreDNS. A
     worker that is down must not block later runs.
7. **k8s_policies** (on the leader)
   - Reapplies the labels and taints of on-prem nodes.
   - Applies the `gvisor` RuntimeClass and the two admission policies.
   - Applies Pod Security `restricted` and the Cilium policies in the `onprem_namespaces`.
   - Checks that the system DaemonSets tolerate the on-prem taint, that no
     non-DaemonSet system pod runs on an on-prem node (the node's static pods
     are allowed) and that NodeRestriction is enabled.
8. **k0s_prune** (on the leader)
   - Always lists who is in the cluster.
   - With `k0s_prune=true`: workers in the cluster but outside the inventory are
     cordoned, drained with a timeout (`--ignore-daemonsets --delete-emptydir-data`)
     and deleted. A `NotReady` or unreachable node is deleted directly.
   - etcd members and ControlNodes outside the inventory: `k0s etcd leave
     --peer-address`, one controller per run.
   - Aborts before acting if it would exceed `k0s_prune_max`, break the quorum,
     or if a remaining member is unhealthy.
   - Without `k0s_prune`, it only lists what would be removed, with a warning.
9. **k0s_decommission** (the `k0s_decommission` group, skips unreachable hosts)
   - `k0s stop`, `k0s reset`, removes wg0, the WireGuard configuration, the
     nftables table and gVisor, and reboots the host.
10. **mesh: leave** (active hosts)
    - Removes from the state file the peers that already left the cluster (and,
      if reachable and in `k0s_decommission`, were reset).
    - Re-renders `wg0.conf` and the nftables table without those peers and
      applies them with `wg syncconf`.
11. **kubeconfig** (on the leader)
    - Copies the admin kubeconfig to the Ansible machine, pointing at the
      leader's public IP.

A host removed from the inventory loses mesh access only in step 10, after it
has left the cluster.

## Firewall

On the internet, each host exposes only the WireGuard tunnel and SSH. The API
may be opened on the controllers for admin IPs only. Everything else goes
through wg0 and is filtered by role.

### Security groups (set by hand on each provider)

| Port | Hosts | Source | Why |
| --- | --- | --- | --- |
| 51820/udp (or `wg_listen_port`) | all | 0.0.0.0/0 | WireGuard does not answer packets without a valid key. An open source avoids editing every security group for each new host |
| 22/tcp | all | Ansible machine IP | Playbook runs |
| 6443/tcp | controllers | admin IPs | kubectl from outside the cluster. Optional: not needed with access through an in-cluster agent (such as Teleport) or an SSH tunnel |
| 80/443 or others | ingress nodes | per application | Defined together with the ingress |

On-prem hosts: forward the UDP port to the host's `wg_listen_port` and a TCP
port to its SSH on the router.

### nftables matrix on wg0 (rendered by Ansible)

The `inet k0s_mesh` table only looks at traffic entering through wg0. It accepts
established connections and what is in the matrix, and drops the rest. Other
interfaces and the Cilium rules are left alone.

| Source | Destination | Ports | Use |
| --- | --- | --- | --- |
| all | all | ICMP | Check pings and Cilium health |
| all | all | 8472/udp | Cilium VXLAN |
| all | all | 4240/tcp | Cilium health check |
| workers | controllers | 6443/tcp | API, through the NLLB Envoy |
| workers | controllers | 8132/tcp | Konnectivity |
| controllers | controllers | 2380/tcp | etcd between members |
| controllers | controllers | 6443/tcp, 8132/tcp | API and konnectivity |
| controllers | controllers | 9443/tcp | Controller join |

So no worker (on-prem included) reaches etcd, the controller join port or
another node's kubelet. The IP sets of each role come from the mesh state file
and are re-rendered on every run.

## k0s and Cilium configuration

Every controller uses the same `/etc/k0s/k0s.yaml`, rendered from
[`roles/k0s_controller/templates/k0s.yaml.j2`](../roles/k0s_controller/templates/k0s.yaml.j2).
Only `api.address` and `etcd.peerAddress` change per host. Highlights:

```yaml
spec:
  api:
    address: "{{ mesh_ip }}"
    sans: [<public and mesh IPs of every controller>]
    extraArgs:
      enable-admission-plugins: NodeRestriction
  network:
    provider: custom
    kubeProxy: { disabled: true }
    nodeLocalLoadBalancing:
      enabled: true
      type: EnvoyProxy
      envoyProxy: { apiServerBindPort: 7443 }
  extensions:
    helm:
      charts:
        - name: cilium
          values: |
            routingMode: tunnel
            tunnelProtocol: vxlan
            kubeProxyReplacement: true
            k8sServiceHost: localhost
            k8sServicePort: 7443
            socketLB: { hostNamespaceOnly: true }
            ipam: { mode: kubernetes }
            devices: wg0
            MTU: 1380
            operator:
              affinity: <NotIn zone=onprem, one per node>
```

**Worker:** `k0s install worker --token-file /etc/k0s/join-token
--kubelet-extra-args=--node-ip=<mesh_ip>`. Hosts with `k0s_zone: onprem` add
`--labels=topology.kubernetes.io/zone=onprem` and `--taints=zone=onprem:NoSchedule`.

**Policies in the on-prem namespaces:** label
`pod-security.kubernetes.io/enforce=restricted` and a deny-all
`CiliumNetworkPolicy`, plus a rule that only allows egress to kube-dns on port
53. Further allowances come from `onprem_netpol_allow`.

**Validated in the lab:**

- The local NLLB Envoy port is 7443 (pinned in `nodeLocalLoadBalancing.envoyProxy.apiServerBindPort`).
- k0s assigns each node's `podCIDR` with the `custom` provider (`10.244.0.0/24`, `10.244.1.0/24`).
- `kubectl top nodes` and `kubectl logs` work without 10250 on wg0.
- Nodes, etcd, API endpoints and CiliumNodes use only mesh IPs.
- On clouds with cloud-init (`preserve_hostname: false`), the hostname would go
  back to the instance name on every boot: `k0s_common` writes `preserve_hostname: true`.
- `cilium connectivity test`: 82 tests passed, 56 skipped (disabled features or
  tests that modify nodes).
- A host that is down is skipped with a warning and stays a peer. A prune with
  the host down deletes the node without a drain. A prune of a host only removed
  from the inventory (no decommission) drains it, and the kubelet does not
  register the node again after the mesh cut.
- Decommission with the host up runs `k0s reset` and reboots. With the host down,
  the node leaves and the host leaves the mesh. When the host comes back still in
  `k0s_decommission`, the cleanup runs.
- `k0s_prune_max` refuses removing two hosts at once without touching anything.
- On-prem (w3): pods without the toleration and cilium-operator stay off. A
  privileged pod is refused. The restricted pod resolves DNS and reaches neither
  the API, the internet nor other namespaces (a control pod outside the namespace
  does). Another worker's kubelet cannot read a foreign secret. The NLLB Envoy is
  a static pod (owner `Node`) and is accepted on on-prem nodes.
- 1→3 controllers in one run (with a restart of the existing one for the new
  SANs); 1 of 3 down keeps the API; replacement of a dead controller in two runs;
  3→1 in two runs.
- The etcd peer port only answers the health check over HTTP/1.1 when there is
  more than one member.
- The leader follows the inventory order (the `intersect` filter shuffled it and
  the leader changed between runs).
- gVisor (ADR-016): test pods run under `runsc` (`dmesg` shows gVisor), resolve
  DNS and reach Services only with `socketLB.hostNamespaceOnly`. A pod without
  `runtimeClassName` is refused outside `kube-system`; the on-prem toleration
  (including tolerate-all) is refused outside the on-prem namespaces; `Warn` only
  warns. The ADR-013 on-prem isolation still passes with the pods under gVisor.

## Implementation plan

Seven milestones, in sequence. Each one ends only when it runs twice in a row
and the second run changes nothing. All seven are done.

1. **Skeleton and preflight:** `ansible.cfg`, example inventory, `group_vars`,
   `site.yml` and the complete `preflight` role. Done when an invalid inventory
   (duplicate IP, 2 controllers, on-prem controller) is refused with a clear message.
2. **Mesh:** keys, state file, `wg0.conf`, `wg syncconf`, nftables and ping
   test. Done when every host pings over wg0 and a controller's port 2380 does
   not answer from a worker.
3. **Bootstrap:** `k0s_common` and `k0s_controller` (bootstrap) with `k0s.yaml`
   and Cilium. Done when the controller comes up with `k0s_bootstrap=true`, the
   API answers and a run without the flag recreates nothing.
4. **Join:** workers and controllers, 1-hour tokens deleted after the join,
   rolling restart on SAN changes, etcd recovery runbook. Done when workers on two
   providers are Ready, Cilium is healthy, pods talk across nodes, and
   `kubectl top nodes` and `kubectl logs` work.
5. **Removal:** `k0s_prune`, `k0s_decommission`, the mesh exit and the safety
   switches. Done when a removed worker leaves the cluster without breaking
   applications and only then leaves the mesh, the reset runs on reachable hosts,
   and the switches refuse the forbidden scenarios.
6. **On-prem isolation:** `k8s_policies`, with the tests written before the
   policies. Done when a pod without the toleration stays off the on-prem node and
   a privileged pod is refused in the on-prem namespaces.
7. **Kubeconfig and documentation:** `kubeconfig` role and a README with the
   operation commands and the etcd runbook.

Phase 2 (3 controllers and an on-prem worker) uses the same code. ADR-016
(gVisor) came after phase 2.

## Tests and acceptance criteria

Checked in the lab (`lab/`, `tests/lab/`) with 1 or 3 controllers and up to 3
workers simulating different providers.

**Lifecycle**

- [x] Creation from scratch with `k0s_bootstrap=true`, and a second run without changes.
- [x] Without `k0s_bootstrap` and without a live controller, the playbook aborts touching nothing.
- [x] Adding a worker to the inventory: it joins and becomes Ready.
- [x] After the join, no token file is left on the host, and k0s comes back after a restart.
- [x] Removing a worker with `k0s_prune=true`: drain and delete without errors in the test pods, and only then the peer leaves the mesh.
- [x] Removing a worker without `k0s_prune`: the playbook warns, and the host stays in the cluster and the mesh.
- [x] Removing a powered-off worker with `k0s_prune=true`: the `NotReady` node is deleted without hanging on the drain.
- [x] Decommission of a reachable host: `k0s reset`, no wg0, rebooted.
- [x] Decommission of a powered-off host: warning and the run completes.
- [x] A removal above `k0s_prune_max` is refused before any action.

**Network**

- [x] Ping between every `mesh_ip`.
- [x] `cilium connectivity test` passes with pods on different nodes.
- [x] `kubectl top nodes` and `kubectl logs` work on pods of several nodes.
- [x] From a worker, ports 2380, 9443 and 10250 of other hosts do not answer over wg0.
- [ ] From the internet, only the WireGuard port and the ports opened in the security group answer (needs a real provider).
- [x] A host that left the cluster has no peer left on any other host.
- [x] wg0 has MTU 1380 on every host.

**On-prem isolation**

- [x] A pod without the toleration is never scheduled on the on-prem node.
- [x] cilium-operator is never scheduled on the on-prem node.
- [x] A privileged pod is refused in an `onprem_namespaces` namespace.
- [x] A pod in an on-prem namespace resolves DNS and reaches nothing outside `onprem_netpol_allow`.
- [x] With a worker's kubelet credentials, the secrets of pods on other nodes cannot be read.
- [ ] With a DDNS peer, change the on-prem host IP and confirm the mesh recovers without running the playbook (needs the re-resolve timer).

**Phase 2**

- [x] From 1 to 3 controllers by editing the inventory only, without reconfiguring the workers.
- [x] Powering off 1 of 3 controllers does not take the API down.
- [x] Replacing a controller: the first run removes the old one and defers the join, the second joins the new one.
- [x] Shrinking from 3 to 1: two runs in a row, and the second is refused if etcd is unhealthy.

**gVisor**

- [x] Test pods run under `runsc`, resolve DNS and reach a Service.
- [x] A pod without `runtimeClassName: gvisor` is refused outside the exempt namespaces.
- [x] Tolerating the on-prem taint is refused outside the on-prem namespaces.

## Open items and out of scope

**Open:**

- [ ] DDNS re-resolve timer (`reresolve-dns.sh`) on hosts with a DDNS peer (ADR-012).
- [ ] Internet-side port check on a real provider.

**Out of scope for this version:**

- k0s, Cilium and gVisor upgrades (ADR-015).
- OS hardening: LUKS, Secure Boot, key-only SSH (ADR-014).
- CI-driven runs.
- Ingress: the recommendation is Cilium's own Gateway API, which reuses its
  Envoy, rather than a separate Envoy Gateway.
- Runtime detection (Tetragon) and flow visibility (Hubble).
- An emergency isolation playbook (`isolate.yml`) that would remove a host's peer
  on every other host without waiting for the prune. With the mesh releasing a
  peer only after it left the cluster (ADR-003), it is the only fast way to cut
  off a compromised host.

## History

- **Revision 3:** ADR-016 (gVisor on every worker and admission policies), which
  closes the first ADR-013 risk; `k8sServiceHost: localhost` and cloud-init
  `preserve_hostname`, found on the first cloud cluster.
- **Revision 2:** a host leaves the mesh only after it leaves the cluster, with a
  mesh state file; public keys kept in the state; fixed MTU of 1380; bootstrap
  without waiting for Cilium; etcd topology change rules; rolling restart on SAN
  changes; etcd runbook; 10250 out of the matrix; cilium-operator anti-affinity;
  ADR-013 risks recorded; join token deleted after the join; `any_errors_fatal`
  and retries on the ping.

**Sources:** [k0s system requirements](https://docs.k0sproject.io/stable/system-requirements/),
[k0s releases](https://github.com/k0sproject/k0s/releases),
[Cilium releases](https://github.com/cilium/cilium),
[gVisor](https://gvisor.dev).
