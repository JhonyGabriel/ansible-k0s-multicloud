"""WireGuard mesh state computation (ADR-003).

The state (state/mesh_peers.yml next to the inventory) is the list of mesh
peers. A host joins when it appears in the inventory and leaves only after it
has left the cluster.
"""

import importlib.util
import ipaddress
import os

# Ansible's loader does not put filter_plugins/ on sys.path: import by path.
_spec = importlib.util.spec_from_file_location(
    "k0s_inventory_shared", os.path.join(os.path.dirname(os.path.abspath(__file__)), "k0s_inventory.py")
)
_inventory = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_inventory)
k0s_endpoint = _inventory.k0s_endpoint

ROLE_BY_GROUP = {"k0s_controllers": "controller", "k0s_workers": "worker"}


def _inventory_entry(hv, role):
    return {
        "role": role,
        "mesh_ip": str(hv.get("mesh_ip")),
        "endpoint": k0s_endpoint(hv),
        "listen_port": int(hv.get("wg_listen_port", 51820)),
        "mesh_site": str(hv.get("mesh_site") or ""),
        "lan_ip": str(hv.get("wg_lan_ip") or ""),
        "zone": str(hv.get("k0s_zone") or ""),
    }


def k0s_mesh_enter(current, groups, hostvars, reachable):
    """Add the active inventory hosts to the state.

    - Reachable active host: inventory data and the public key read from the host now.
    - Unreachable active host already in the state: inventory data, key from the state.
    - New unreachable active host: left out (no key), with a warning.
    - Peers outside the inventory or in decommission: kept as they are.

    Returns {"peers": {...}, "warnings": [...]}.
    """
    peers = {name: dict(data or {}) for name, data in (current or {}).items()}
    reachable = set(reachable or [])
    warnings = []
    for group, role in ROLE_BY_GROUP.items():
        for name in groups.get(group, []):
            hv = hostvars[name]
            entry = _inventory_entry(hv, role)
            key = hv.get("mesh_public_key") if name in reachable else None
            if not key:
                key = peers.get(name, {}).get("public_key")
            if not key:
                warnings.append(
                    "%s: new and unreachable host, no public key: left out of the mesh until it answers" % name
                )
                continue
            entry["public_key"] = str(key)
            peers[name] = entry
    return {"peers": peers, "warnings": warnings}


def k0s_mesh_leave(current, groups, cluster_members, reachable, decommissioned):
    """Remove from the state the peers that already left the cluster.

    A peer leaves the mesh when it is not in the cluster (cluster_members) and:
    - it is no longer in the inventory; or
    - it is in k0s_decommission and was reset in this run, or it is unreachable.

    Returns {"peers": {...}, "removed": [...]}.
    """
    active = set(groups.get("k0s_controllers", [])) | set(groups.get("k0s_workers", []))
    decommission = set(groups.get("k0s_decommission", []))
    in_cluster = set(cluster_members or [])
    reachable = set(reachable or [])
    decommissioned = set(decommissioned or [])
    peers = {}
    removed = []
    for name, data in (current or {}).items():
        leave = False
        if name not in active and name not in in_cluster:
            if name not in decommission:
                leave = True
            elif name in decommissioned or name not in reachable:
                leave = True
        if leave:
            removed.append(name)
        else:
            peers[name] = data
    return {"peers": peers, "removed": sorted(removed)}


def k0s_wg_peers(peers, me):
    """Peers for a host's wg0.conf, with the right endpoint for each one.

    Hosts in the same mesh_site use the LAN IP. An on-prem host sends keepalives
    to everyone (it is the one keeping the NAT mapping open).
    """
    mine = peers[me]
    result = []
    for name in sorted(peers):
        if name == me:
            continue
        data = peers[name]
        if not data.get("public_key"):
            continue
        endpoint = data["endpoint"]
        if mine.get("mesh_site") and data.get("mesh_site") == mine["mesh_site"] and data.get("lan_ip"):
            endpoint = "%s:%s" % (data["lan_ip"], data["listen_port"])
        result.append({
            "name": name,
            "public_key": data["public_key"],
            "allowed_ip": "%s/32" % data["mesh_ip"],
            "endpoint": endpoint,
            "keepalive": 25 if mine.get("zone") == "onprem" else 0,
        })
    return result


def k0s_mesh_ips(peers, role=None):
    """Mesh IPs from the state, optionally filtered by role, sorted."""
    ips = [
        str(d["mesh_ip"]) for d in (peers or {}).values()
        if d and d.get("mesh_ip") and (role is None or d.get("role") == role)
    ]
    return sorted(ips, key=ipaddress.IPv4Address)


class FilterModule(object):
    def filters(self):
        return {
            "k0s_mesh_enter": k0s_mesh_enter,
            "k0s_mesh_leave": k0s_mesh_leave,
            "k0s_wg_peers": k0s_wg_peers,
            "k0s_mesh_ips": k0s_mesh_ips,
        }
