import pytest

from labctl.config import TEST_LAB
from labctl.eve import GuardrailError, check_vlans
from labctl.nodes import split_vlan
from labctl.state import record


@pytest.mark.parametrize("target,expect", [
    ("@SB1:10", ("@SB1", 10)),
    ("@OOB-MGMT-714:714", ("@OOB-MGMT-714", 714)),
    ("@SB1", ("@SB1", None)),
    ("FGT01:port4", ("FGT01:port4", None)),
    ("@ISP3:e0/1--FGT01:port4", ("@ISP3:e0/1--FGT01:port4", None)),
])
def test_split_vlan(target, expect):
    assert split_vlan(target) == expect


@pytest.mark.parametrize("pnet,native,ports", [
    ("", 1, [10, 20, 4094]),          # internal smart bridge: any VLAN
    ("pnet4", 1, [714, 713]),         # uplink: only the site's uplink VLANs
])
def test_vlans_allowed(pnet, native, ports):
    check_vlans(pnet, native, ports)


@pytest.mark.parametrize("pnet,native,ports", [
    ("", 1, [999]),                   # forbidden VLAN, never
    ("", 999, []),
    ("pnet4", 1, [100]),              # not a site uplink VLAN
    ("pnet4", 714, [713]),            # native 714 would send untagged frames into 714
    ("pnet0", 1, [714]),              # another uplink
    ("", 1, [0]),
    ("", 1, [4095]),
])
def test_vlans_refused(pnet, native, ports):
    with pytest.raises(GuardrailError):
        check_vlans(pnet, native, ports)


def _client(tmp_path, detail):
    from labctl.config import EveSettings
    from labctl.eve import EveClient
    eve = EveClient(EveSettings(url="https://127.0.0.1", user="u", default_lab="x", password="p"), state_dir=tmp_path)
    eve.network_detail = lambda lab, net_id: detail
    eve.sent = []
    eve._write = lambda method, lab, suffix, json=None: eve.sent.append((method, suffix, json))
    return eve


MGMT = {"smart": 1, "vlan8021ad": 0, "native_vlan": 1, "pnet_out": "pnet4", "name": "OOB-MGMT-714",
        "l2filter_lldp": 0, "l2filter_stp": 0, "l2filter_cisco": 0, "l2filter_lacp": 0,
        "interfaces": [{"NodeId": 15, "NodeName": "CORE-FGT01", "IfId": 6, "IfName": "port7", "VlanId": 714},
                       {"NodeId": 30, "NodeName": "FGT09", "IfId": 6, "IfName": "port7", "VlanId": 1}]}


def _joined(tmp_path):
    record(TEST_LAB, "networks", "OOB-MGMT-714", {"eve_id": 2, "owned": False}, state_dir=tmp_path)
    record(TEST_LAB, "nodes", "FGT09", {"eve_id": 30, "kind": "fortigate", "links": {}}, state_dir=tmp_path)


def test_joined_network_only_labctl_ports_change(tmp_path):
    _joined(tmp_path)
    eve = _client(tmp_path, MGMT)
    eve.manage_network(TEST_LAB, 2, smart=1, native_vlan=1, pnet_out="pnet4", port_vlans={(30, 6): 714})
    method, suffix, body = eve.sent[0]
    assert (method, suffix) == ("PUT", "/network/manage")
    assert body["port"]["0"] == {"NodeId": "15", "NodeName": "CORE-FGT01", "IfId": "6", "IfName": "port7", "Vlan": "714"}
    assert body["port"]["1"]["Vlan"] == "714" and body["pnet_out"] == "pnet4" and body["smart"] == "1"


def test_joined_network_settings_and_unmanaged_ports_are_refused(tmp_path):
    _joined(tmp_path)
    eve = _client(tmp_path, MGMT)
    with pytest.raises(GuardrailError):           # a hand-built node's port
        eve.manage_network(TEST_LAB, 2, smart=1, native_vlan=1, pnet_out="pnet4", port_vlans={(15, 6): 713})
    with pytest.raises(GuardrailError):           # the network's own settings
        eve.manage_network(TEST_LAB, 2, smart=0, native_vlan=1, pnet_out="", port_vlans={})
    with pytest.raises(GuardrailError):           # not an uplink VLAN
        eve.manage_network(TEST_LAB, 2, smart=1, native_vlan=1, pnet_out="pnet4", port_vlans={(30, 6): 100})
    assert eve.sent == []


def test_network_not_in_state_is_refused(tmp_path):
    eve = _client(tmp_path, MGMT)
    with pytest.raises(GuardrailError):
        eve.manage_network(TEST_LAB, 2, smart=1, native_vlan=1, pnet_out="pnet4", port_vlans={})
