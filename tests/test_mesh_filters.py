"""Mesh filter tests. Usage: python3 -I tests/test_mesh_filters.py"""

import importlib.util
import os
import unittest

_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "filter_plugins", "k0s_mesh.py")
_spec = importlib.util.spec_from_file_location("k0s_mesh", _path)
mesh = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mesh)


def hv(ip, host, **extra):
    data = {"ansible_host": host, "mesh_ip": ip, "wg_listen_port": 51820}
    data.update(extra)
    return data


GROUPS = {"k0s_controllers": ["cp1"], "k0s_workers": ["w1", "w2"], "k0s_decommission": []}
HOSTVARS = {
    "cp1": hv("10.21.0.1", "198.51.100.10", mesh_public_key="KCP1"),
    "w1": hv("10.21.0.11", "198.51.100.20", mesh_public_key="KW1"),
    "w2": hv("10.21.0.12", "198.51.100.30", mesh_public_key="KW2"),
}


class Enter(unittest.TestCase):
    def test_new_cluster(self):
        out = mesh.k0s_mesh_enter({}, GROUPS, HOSTVARS, ["cp1", "w1", "w2"])
        self.assertEqual(sorted(out["peers"]), ["cp1", "w1", "w2"])
        self.assertEqual(out["peers"]["cp1"]["role"], "controller")
        self.assertEqual(out["peers"]["w2"]["endpoint"], "198.51.100.30:51820")
        self.assertEqual(out["peers"]["w2"]["public_key"], "KW2")
        self.assertEqual(out["warnings"], [])

    def test_unreachable_keeps_state_key(self):
        state = mesh.k0s_mesh_enter({}, GROUPS, HOSTVARS, ["cp1", "w1", "w2"])["peers"]
        out = mesh.k0s_mesh_enter(state, GROUPS, HOSTVARS, ["cp1", "w1"])
        self.assertEqual(out["peers"]["w2"]["public_key"], "KW2")

    def test_new_unreachable_left_out(self):
        out = mesh.k0s_mesh_enter({}, GROUPS, HOSTVARS, ["cp1", "w1"])
        self.assertNotIn("w2", out["peers"])
        self.assertEqual(len(out["warnings"]), 1)

    def test_removed_from_inventory_stays(self):
        state = mesh.k0s_mesh_enter({}, GROUPS, HOSTVARS, ["cp1", "w1", "w2"])["peers"]
        groups = dict(GROUPS, k0s_workers=["w1"])
        out = mesh.k0s_mesh_enter(state, groups, HOSTVARS, ["cp1", "w1"])
        self.assertIn("w2", out["peers"])


class Leave(unittest.TestCase):
    def setUp(self):
        self.state = mesh.k0s_mesh_enter({}, GROUPS, HOSTVARS, ["cp1", "w1", "w2"])["peers"]

    def test_removed_and_out_of_cluster_leaves(self):
        groups = dict(GROUPS, k0s_workers=["w1"])
        out = mesh.k0s_mesh_leave(self.state, groups, ["cp1", "w1"], ["cp1", "w1"], [])
        self.assertEqual(out["removed"], ["w2"])

    def test_removed_but_still_in_cluster_stays(self):
        groups = dict(GROUPS, k0s_workers=["w1"])
        out = mesh.k0s_mesh_leave(self.state, groups, ["cp1", "w1", "w2"], ["cp1", "w1"], [])
        self.assertEqual(out["removed"], [])

    def test_decommission_reachable_waits_for_reset(self):
        groups = dict(GROUPS, k0s_workers=["w1"], k0s_decommission=["w2"])
        out = mesh.k0s_mesh_leave(self.state, groups, ["cp1", "w1"], ["cp1", "w1", "w2"], [])
        self.assertEqual(out["removed"], [])
        out = mesh.k0s_mesh_leave(self.state, groups, ["cp1", "w1"], ["cp1", "w1", "w2"], ["w2"])
        self.assertEqual(out["removed"], ["w2"])

    def test_decommission_unreachable_leaves(self):
        groups = dict(GROUPS, k0s_workers=["w1"], k0s_decommission=["w2"])
        out = mesh.k0s_mesh_leave(self.state, groups, ["cp1", "w1"], ["cp1", "w1"], [])
        self.assertEqual(out["removed"], ["w2"])


class WgPeers(unittest.TestCase):
    def test_same_site_uses_lan_and_onprem_keepalive(self):
        hostvars = dict(HOSTVARS)
        hostvars["w1"] = hv("10.21.0.11", "203.0.113.10", mesh_public_key="KW1", mesh_site="home",
                            wg_lan_ip="192.168.10.21", k0s_zone="onprem",
                            wg_endpoint="home.example.net:51821", wg_listen_port=51821)
        hostvars["w2"] = hv("10.21.0.12", "203.0.113.10", mesh_public_key="KW2", mesh_site="home",
                            wg_lan_ip="192.168.10.22", k0s_zone="onprem",
                            wg_endpoint="home.example.net:51822", wg_listen_port=51822)
        peers = mesh.k0s_mesh_enter({}, GROUPS, hostvars, ["cp1", "w1", "w2"])["peers"]
        w1 = {p["name"]: p for p in mesh.k0s_wg_peers(peers, "w1")}
        self.assertEqual(w1["w2"]["endpoint"], "192.168.10.22:51822")
        self.assertEqual(w1["cp1"]["endpoint"], "198.51.100.10:51820")
        self.assertEqual(w1["cp1"]["keepalive"], 25)
        self.assertEqual(w1["w2"]["allowed_ip"], "10.21.0.12/32")
        cp1 = {p["name"]: p for p in mesh.k0s_wg_peers(peers, "cp1")}
        self.assertEqual(cp1["w1"]["endpoint"], "home.example.net:51821")
        self.assertEqual(cp1["w1"]["keepalive"], 0)
        self.assertNotIn("cp1", cp1)

    def test_ips_by_role(self):
        peers = mesh.k0s_mesh_enter({}, GROUPS, HOSTVARS, ["cp1", "w1", "w2"])["peers"]
        self.assertEqual(mesh.k0s_mesh_ips(peers, "controller"), ["10.21.0.1"])
        self.assertEqual(mesh.k0s_mesh_ips(peers), ["10.21.0.1", "10.21.0.11", "10.21.0.12"])


if __name__ == "__main__":
    unittest.main()
