"""Removal (prune) plan for hosts that left the inventory (ADRs 007, 010, 011).

Computed before any action: if the plan has errors, nothing is removed.
"""

import re

PEER_RE = re.compile(r"^[a-z]+://\[?([^\]/]+?)\]?:\d+/?$")


def _peer_address(url):
    match = PEER_RE.match(str(url))
    return match.group(1) if match else str(url)


def k0s_prune_plan(groups, nodes, etcd_members, controlnodes=None, etcd_health=None,
                   prune=False, prune_max=1, unreachable=None):
    """Compute what leaves the cluster in this run.

    groups         inventory groups
    nodes          [{"name": str, "ready": bool}] Kubernetes nodes
    etcd_members   {name: peer_url} etcd members
    controlnodes   [name] ControlNode objects
    etcd_health    {name: bool} health of each etcd member (read on the leader)
    prune, prune_max   safety switches (k0s_prune, k0s_prune_max)
    unreachable    inventory hosts that did not answer over SSH in this run

    Each worker in the plan carries "drain": it is drained only if the node is
    Ready and the host is not known to be down (a node that just went down still
    shows Ready, and the drain would never finish).

    Returns {"workers", "controllers", "controlnodes", "waiting", "errors",
    "warnings", "members"}. "members" is who stays in the cluster after the plan.
    """
    controllers = list(groups.get("k0s_controllers", []))
    workers = set(groups.get("k0s_workers", []))
    nodes = list(nodes or [])
    etcd_members = dict(etcd_members or {})
    controlnodes = list(controlnodes or [])
    etcd_health = dict(etcd_health or {})
    prune_max = int(prune_max)
    unreachable = set(unreachable or [])

    extra_workers = sorted(
        (n for n in nodes if n["name"] not in workers and n["name"] not in controllers),
        key=lambda n: n["name"],
    )
    extra_controllers = sorted(m for m in etcd_members if m not in controllers)
    stale_controlnodes = sorted(
        c for c in controlnodes if c not in controllers and c not in etcd_members
    )

    plan = {
        "workers": [],
        "controllers": [],
        "controlnodes": [],
        "waiting": [],
        "errors": [],
        "warnings": [],
        "members": [],
    }
    pending = [n["name"] for n in extra_workers] + extra_controllers

    if not prune:
        if pending:
            plan["warnings"].append(
                "Outside the inventory but still in the cluster: %s. To remove, run with "
                "-e k0s_prune=true." % ", ".join(pending)
            )
        plan["waiting"] = pending
    else:
        # Controllers leave one per run (ADR-011).
        remove_controllers = extra_controllers[:1]
        plan["waiting"] = extra_controllers[1:]
        total = len(extra_workers) + len(remove_controllers)
        if total > prune_max:
            plan["errors"].append(
                "The prune would remove %d hosts (%s), above k0s_prune_max=%d. Nothing was removed. "
                "Raise k0s_prune_max or remove fewer hosts from the inventory at a time."
                % (total, ", ".join([n["name"] for n in extra_workers] + remove_controllers), prune_max)
            )

        if remove_controllers:
            remaining = [m for m in etcd_members if m not in remove_controllers]
            if not remaining:
                plan["errors"].append("The prune would remove the last controller from etcd.")
            else:
                unhealthy = sorted(m for m in remaining if not etcd_health.get(m, False))
                if unhealthy:
                    plan["errors"].append(
                        "etcd has remaining members that are not healthy (%s). Removing %s now "
                        "would risk the quorum: recover those members first." % (", ".join(unhealthy), remove_controllers[0])
                    )
                healthy = [m for m in remaining if etcd_health.get(m, False)]
                if len(healthy) <= len(remaining) // 2:
                    plan["errors"].append(
                        "After removing %s, only %d of %d etcd members would be healthy: no quorum."
                        % (remove_controllers[0], len(healthy), len(remaining))
                    )

        if plan["waiting"]:
            plan["warnings"].append(
                "Controllers leave one per run: %s waits for the next run." % ", ".join(plan["waiting"])
            )

        if not plan["errors"]:
            plan["workers"] = [
                dict(n, drain=bool(n.get("ready")) and n["name"] not in unreachable) for n in extra_workers
            ]
            plan["controllers"] = [
                {"name": m, "peer_address": _peer_address(etcd_members[m])} for m in remove_controllers
            ]
            plan["controlnodes"] = sorted(set(stale_controlnodes) | set(remove_controllers) & set(controlnodes))
        else:
            plan["waiting"] = pending

    removed = {n["name"] for n in plan["workers"]} | {c["name"] for c in plan["controllers"]}
    plan["members"] = sorted(({n["name"] for n in nodes} | set(etcd_members)) - removed)
    return plan


class FilterModule(object):
    def filters(self):
        return {"k0s_prune_plan": k0s_prune_plan}
