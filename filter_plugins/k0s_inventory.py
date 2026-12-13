"""Inventory validation for the multi-provider k0s cluster.

Uses only the Python standard library (no netaddr, no ansible.utils).
Each rule maps to an ADR in docs/design.md.
"""

import ipaddress
import re

ACTIVE_GROUPS = ("k0s_controllers", "k0s_workers")
ALL_GROUPS = ACTIVE_GROUPS + ("k0s_decommission",)
ROLE_BY_GROUP = {"k0s_controllers": "controller", "k0s_workers": "worker"}
ZONES = ("", "onprem")
HOSTNAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


def _ip(value):
    try:
        return ipaddress.IPv4Address(str(value))
    except (ipaddress.AddressValueError, ValueError):
        return None


def _port(value):
    try:
        port = int(value)
    except (TypeError, ValueError):
        return None
    return port if 1 <= port <= 65535 else None


def _is_public(ip):
    # is_global excludes RFC1918, CGNAT (100.64.0.0/10), loopback and link-local.
    # The documentation ranges (TEST-NET) are accepted so examples validate.
    doc_nets = ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")
    return ip.is_global or any(ip in ipaddress.IPv4Network(n) for n in doc_nets)


def k0s_endpoint(hv):
    """Effective WireGuard endpoint of a host: wg_endpoint or ansible_host:wg_listen_port."""
    endpoint = hv.get("wg_endpoint")
    if endpoint:
        return str(endpoint).strip().lower()
    return "%s:%s" % (hv.get("ansible_host"), hv.get("wg_listen_port", 51820))


def _check_endpoint(name, hv, errors):
    endpoint = k0s_endpoint(hv)
    host, sep, port = endpoint.rpartition(":")
    if not sep or not host or _port(port) is None:
        errors.append("%s: invalid WireGuard endpoint '%s', expected host:port" % (name, endpoint))
        return None
    ip = _ip(host)
    if ip is not None and not _is_public(ip):
        origin = "wg_endpoint" if hv.get("wg_endpoint") else "ansible_host (no wg_endpoint)"
        errors.append(
            "%s: the WireGuard endpoint comes from %s and uses the non-public IP %s. "
            "Behind NAT, set wg_endpoint to the router's public IP and the forwarded "
            "port; CGNAT is not supported (ADR-012)" % (name, origin, ip)
        )
    return endpoint


def k0s_validate_inventory(groups, hostvars, mesh_cidr, mesh_peers=None):
    """Return the list of inventory errors. An empty list means a valid inventory."""
    errors = []
    mesh_peers = mesh_peers or {}

    try:
        network = ipaddress.IPv4Network(str(mesh_cidr), strict=True)
    except (ipaddress.AddressValueError, ipaddress.NetmaskValueError, ValueError):
        return ["mesh_cidr '%s' is not a valid IPv4 network" % mesh_cidr]

    members = {g: list(groups.get(g, [])) for g in ALL_GROUPS}

    # Each host in exactly one group (ADR-002).
    for name in groups.get("all", []):
        found = [g for g in ALL_GROUPS if name in members[g]]
        if not found:
            errors.append("%s: is not in any of the groups %s" % (name, ", ".join(ALL_GROUPS)))
        elif len(found) > 1:
            errors.append("%s: is in more than one group (%s)" % (name, ", ".join(found)))

    # Control plane topology (ADR-007).
    n_controllers = len(members["k0s_controllers"])
    if n_controllers == 0:
        errors.append("k0s_controllers is empty: the cluster needs at least 1 controller")
    elif n_controllers % 2 == 0:
        errors.append(
            "k0s_controllers has %d hosts: use an odd number (with an even number, "
            "losing one controller can stop the API)" % n_controllers
        )

    seen_ips = {}
    seen_endpoints = {}
    for group in ALL_GROUPS:
        active = group in ACTIVE_GROUPS
        for name in members[group]:
            hv = hostvars[name]

            # The host name becomes the hostname and the node name (ADR-002).
            if not HOSTNAME_RE.match(name):
                errors.append(
                    "%s: invalid name for a hostname and node (lowercase, digits and '-', up to 63)" % name
                )

            if not hv.get("ansible_host"):
                errors.append("%s: ansible_host is required" % name)

            raw_ip = hv.get("mesh_ip")
            ip = None
            if raw_ip in (None, ""):
                if active:
                    errors.append("%s: mesh_ip is required" % name)
            else:
                ip = _ip(raw_ip)
                if ip is None:
                    errors.append("%s: mesh_ip '%s' is not a valid IPv4 address" % (name, raw_ip))
                elif ip not in network or ip in (network.network_address, network.broadcast_address):
                    errors.append("%s: mesh_ip %s is outside %s or reserved" % (name, ip, network))
                elif str(ip) in seen_ips:
                    errors.append("%s: mesh_ip %s duplicated (already used by %s)" % (name, ip, seen_ips[str(ip)]))
                else:
                    seen_ips[str(ip)] = name

            if not active:
                continue

            # Addressing and on-prem (ADRs 004, 012, 013).
            zone = hv.get("k0s_zone") or ""
            if zone not in ZONES:
                errors.append("%s: invalid k0s_zone '%s', use empty or 'onprem'" % (name, zone))
            if zone == "onprem" and group == "k0s_controllers":
                errors.append("%s: on-prem hosts can only be workers (ADR-012)" % name)

            if _port(hv.get("wg_listen_port", 51820)) is None:
                errors.append("%s: invalid wg_listen_port '%s'" % (name, hv.get("wg_listen_port")))

            if hv.get("mesh_site"):
                lan_ip = _ip(hv.get("wg_lan_ip"))
                if lan_ip is None:
                    errors.append("%s: mesh_site requires wg_lan_ip with a valid IPv4 address" % name)
                elif lan_ip in network:
                    errors.append("%s: wg_lan_ip %s is inside the mesh %s" % (name, lan_ip, network))

            endpoint = _check_endpoint(name, hv, errors)
            if endpoint:
                if endpoint in seen_endpoints:
                    errors.append(
                        "%s: endpoint %s duplicated (already used by %s). Hosts behind the "
                        "same IP need different ports" % (name, endpoint, seen_endpoints[endpoint])
                    )
                else:
                    seen_endpoints[endpoint] = name

    # Consistency with the mesh state file (ADRs 003 and 004).
    inventory_role = {}
    for group, role in ROLE_BY_GROUP.items():
        for name in members[group]:
            inventory_role[name] = role
    state_ip_owner = {}
    for peer, data in mesh_peers.items():
        data = data or {}
        if data.get("mesh_ip"):
            state_ip_owner[str(data["mesh_ip"])] = peer
    for name in members["k0s_controllers"] + members["k0s_workers"] + members["k0s_decommission"]:
        raw_ip = hostvars[name].get("mesh_ip")
        state = mesh_peers.get(name)
        if state:
            if raw_ip and str(state.get("mesh_ip")) != str(raw_ip):
                errors.append(
                    "%s: mesh_ip changed from %s to %s. Changing the mesh_ip of a mesh host is "
                    "not supported: remove the host and add it under another name" % (name, state.get("mesh_ip"), raw_ip)
                )
            if name in inventory_role and state.get("role") and state["role"] != inventory_role[name]:
                errors.append(
                    "%s: role changed from %s to %s. Changing the role of a host is not "
                    "supported: remove the host and add it under another name" % (name, state["role"], inventory_role[name])
                )
        if raw_ip:
            owner = state_ip_owner.get(str(raw_ip))
            if owner and owner != name:
                errors.append(
                    "%s: mesh_ip %s still belongs to peer %s in the mesh state file "
                    "(it is released only after %s leaves the cluster)" % (name, raw_ip, owner, owner)
                )

    return errors


class FilterModule(object):
    def filters(self):
        return {
            "k0s_validate_inventory": k0s_validate_inventory,
            "k0s_endpoint": k0s_endpoint,
        }
