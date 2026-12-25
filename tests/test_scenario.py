"""Scenario files and management addresses: parsing, refusals and rendering. No EVE, no network."""
import ipaddress
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from labctl import mgmt
from labctl.eve import GuardrailError
from labctl.scenario import MGMT_NET, Scenario, _link_present, fortigate_lines, load

DEMO = Path(__file__).resolve().parents[1] / "scenarios" / "demo.yaml"


def make(**over):
    base = {"lab": "lab-t", "nodes": {"R1": {"kind": "iol-router"}, "F1": {"kind": "fortigate"}}, "links": []}
    base.update(over)
    return Scenario.model_validate(base)


def test_demo_scenario_is_valid():
    sc = load(DEMO)
    assert sc.lab_path == "/Team Labs/NetLab/labctl-demo.unl"
    targets = {(l.node, l.iface): l.target for l in sc.parsed_links}
    assert targets[("FGT01", "port7")] == f"@{MGMT_NET}:714"         # mgmt: adds port7 -> VLAN 714
    assert sc.all_networks[MGMT_NET].pnet == "pnet4"
    assert "neighbor 198.18.64.10 description FGT01" in sc.render("ISP1")   # customer named from the link
    assert "ip route 0.0.0.0 0.0.0.0 10.2.20.1" in sc.render("R2")
    assert sc.render("U1").gateway == ipaddress.IPv4Address("10.1.10.1")


def test_fortigate_lines_put_mgmt_in_its_own_vrf():
    sc = load(DEMO)
    lines = fortigate_lines("FGT01", sc.nodes["FGT01"], "192.0.2.200")
    text = "\n".join(lines)
    assert 'set hostname "FGT01"' in text
    assert "set ip 198.18.64.10 255.255.255.248" in text
    assert "set vrf 99\nset mode static\nset ip 192.0.2.200 255.255.255.0" in text
    assert 'set gateway 192.0.2.1\nset device "port7"' in text
    assert text.endswith("end")                                        # the extra BGP lines come last


def test_link_ends_may_be_written_either_way_round():
    sc = make(links=["@LAN:10 R1:e0/0", "F1:port1 R1:e0/1"], networks={"LAN": {"smart": True}})
    assert [(l.node, l.iface, l.target) for l in sc.parsed_links] == [("R1", "e0/0", "@LAN:10"),
                                                                      ("F1", "port1", "R1:e0/1")]


@pytest.mark.parametrize("over, match", [
    ({"links": ["R1:e0/0 F1:port1", "R1:e0/0 F1:port2"]}, "already used"),
    ({"links": ["R1:e0/0 F1:port1", "F1:port1 R1:e0/1"]}, "already used"),
    ({"links": ["R1:e0/9 F1:port1"]}, "e0/0..e0/3"),
    ({"links": ["R1:e0/0 @LAN:10"], "networks": {"LAN": {}}}, "isn't a smart bridge"),
    ({"links": ["R1:e0/0"]}, "write it as"),
    ({"links": ["X:e0/0 Y:e0/1"]}, "one end must be"),
    ({"links": ["R1:e0/0 R1:e0/1"]}, "itself"),
    ({"nodes": {"R1": {"kind": "iol-router", "mgmt": "auto"}}}, "for FortiGates"),
    ({"nodes": {"F1": {"kind": "fortigate", "mgmt": "198.51.100.5"}}}, "address in"),
    ({"nodes": {"F1": {"kind": "fortigate", "mgmt": "auto", "interfaces": {"port7": "10.0.0.1/24"}}}}, "management port"),
    ({"nodes": {"F1": {"kind": "fortigate", "mgmt": "auto"}}, "links": ["F1:port7 @X"], "networks": {"X": {}}}, "management port"),
    ({"nodes": {"R1": {"kind": "iol-router", "interfaces": {"e0/0": "10.0.0.1/24"}, "gw": "10.9.9.9"}}}, "subnet"),
    ({"nodes": {"S1": {"kind": "iol-switch", "interfaces": {"e0/0": "10.0.0.1/24"}}}}, "layer 2"),
    ({"nodes": {"U1": {"kind": "ubuntu", "config": "apt install x"}}}, "cloud-init"),
    ({"nodes": {"I1": {"role": "isp-pe"}}}, "asn"),
    ({"nodes": {"I1": {"role": "isp-pe", "isp": {"asn": 1, "name": "x"}}}}, "leave them out"),
    ({"nodes": {"R1": {"kind": "iol-router", "isp": {"asn": 1}}}}, "role: isp-pe"),
    ({"nodes": {"R1": {"kind": "cisco"}}}, "kind must be"),
    ({"nodes": {"R1": {"kind": "iol-router", "colour": "red"}}}, "Extra inputs"),
    ({"nodes": {"bad name": {"kind": "iol-router"}}}, "node name"),
])
def test_bad_scenarios_are_refused(over, match):
    with pytest.raises((ValidationError, ValueError), match=match):
        make(**over)


@pytest.mark.parametrize("over", [
    {"networks": {"UP": {"smart": True, "pnet": "pnet4"}}, "links": ["R1:e0/0 @UP"]},       # no VLAN on an uplink
    {"networks": {"UP": {"smart": True, "pnet": "pnet4"}}, "links": ["R1:e0/0 @UP:10"]},    # not 713/714
    {"networks": {"UP": {"smart": True, "pnet": "pnet0"}}},                                 # not an allowed uplink
    {"networks": {"L": {"smart": True}}, "links": ["R1:e0/0 @L:999"]},                      # forbidden VLAN
    {"lab": "/Other Folder/x.unl"},                                                          # outside the folder
])
def test_guardrails_hold_in_scenarios(over):
    with pytest.raises((GuardrailError, ValidationError)):
        make(**over)


def test_a_link_already_in_place_is_skipped_and_a_clash_is_refused():
    sc = make(links=["R1:e0/0 F1:port1", "R1:e0/1 @LAN:10"], networks={"LAN": {"smart": True}})
    p2p, lan = sc.parsed_links
    state = {"nodes": {"R1": {"links": {"e0/0": "R1:e0/0--F1:port1", "e0/1": "LAN"}, "vlans": {"e0/1": 10}},
                       "F1": {"links": {"port1": "R1:e0/0--F1:port1"}}}}
    assert _link_present(state, p2p) and _link_present(state, lan)
    state["nodes"]["R1"]["vlans"]["e0/1"] = 20
    with pytest.raises(ValueError, match="already linked"):
        _link_present(state, lan)
    assert not _link_present({"nodes": {}}, p2p)


# ---- management addresses ----
@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(mgmt, "probe", lambda ip, timeout=3.0: (str(ip) == "192.0.2.201", "test"))
    return tmp_path / "mgmt-714.yaml"


def test_allocate_skips_known_and_busy_addresses_and_is_repeatable(ledger):
    a = mgmt.allocate("/x/lab.unl", "FGT01", path=ledger)
    assert str(a) == "192.0.2.202"                                     # .201 answered the probe
    assert mgmt.allocate("/x/lab.unl", "FGT01", path=ledger) == a      # same node, same address
    b = mgmt.allocate("/x/lab.unl", "FGT02", path=ledger)
    assert str(b) == "192.0.2.203"
    assert yaml.safe_load(ledger.read_text())["192.0.2.203"] == {"lab": "/x/lab.unl", "node": "FGT02"}
    assert mgmt.release("/x/lab.unl", "FGT01", path=ledger) == ["192.0.2.202"]
    assert "192.0.2.202" not in mgmt.ledger(ledger)


@pytest.mark.parametrize("want, match", [("192.0.2.211", "existing lab device"), ("192.0.2.1", "existing"),
                                         ("192.0.2.201", "in use"), ("192.0.2.255", "host address"),
                                         ("192.0.2.100", "DHCP"), ("192.0.2.200", "DHCP"), ("192.0.2.150", "DHCP"),
                                         ("198.51.100.5", "host address")])
def test_allocate_refuses_a_taken_address(ledger, want, match):
    with pytest.raises(ValueError, match=match):
        mgmt.allocate("/x/lab.unl", "FGT01", want, path=ledger)


def test_pool_never_offers_the_dhcp_range():
    assert all(not 100 <= int(str(ip).rsplit(".", 1)[1]) <= 200 for ip in mgmt.POOL)
    assert str(mgmt.POOL[0]) == "192.0.2.201" and str(mgmt.POOL[-1]) == "192.0.2.99"


def test_an_address_labctl_holds_is_not_given_twice(ledger):
    mgmt.allocate("/x/lab.unl", "FGT01", "192.0.2.230", path=ledger)
    with pytest.raises(ValueError, match="already labctl's"):
        mgmt.allocate("/x/other.unl", "FGT09", "192.0.2.230", path=ledger)
