import ipaddress

import pytest
from pydantic import ValidationError

from labctl.config import resolve_lab
from labctl.console import _ios_errors
from labctl.nodes import free_iface, parse_link
from labctl.roles import IspPe, long_if


def test_resolve_lab():
    assert resolve_lab("lab-l15") == "/Team Labs/NetLab/lab-l15.unl"
    assert resolve_lab("lab-l15.unl") == "/Team Labs/NetLab/lab-l15.unl"
    assert resolve_lab("/Team Labs/NetLab/Core Lab .unl").endswith("Core Lab .unl")


@pytest.mark.parametrize("text,expect", [
    ("FGT01:port4", ("e0/1", "FGT01:port4")),
    ("e0/2=FGT01:port4", ("e0/2", "FGT01:port4")),
    ("@ISP1-BR1", ("e0/1", "@ISP1-BR1")),
    ("e0/3=@ISP1-BR1", ("e0/3", "@ISP1-BR1")),
])
def test_parse_link(text, expect):
    assert parse_link(text, "e0/1") == expect


@pytest.mark.parametrize("text", ["FGT01", "@", "a:b:c", "e0/1="])
def test_parse_link_refuses_junk(text):
    with pytest.raises(ValueError):
        parse_link(text)


def test_free_iface():
    assert free_iface("iol-router", {"e0/0", "e0/1"}) == "e0/2"
    assert free_iface("fortigate", set()) == "port1"
    with pytest.raises(ValueError):
        free_iface("ubuntu", {"eth0", "eth1"})


def test_long_if():
    assert long_if("e0/1") == "Ethernet0/1"
    with pytest.raises(ValueError):
        long_if("port4")


def test_isp_pe_follows_the_l00_addressing_rules():
    isp = IspPe(name="ISP3", asn=64499, customer_name="FGT01",
                upstream_net="198.18.0.6/31", upstream_name="INET-CORE01")
    cfg = isp.render()
    # handoff: first host = ISP, second = customer
    assert " ip address 198.18.64.9 255.255.255.248" in cfg
    assert " neighbor 198.18.64.10 remote-as 64511" in cfg
    assert " neighbor 198.18.64.10 default-originate" in cfg
    # core /31: lower = core, upper = ISP (INET-CORE01 198.18.0.0, ISP1-PE01 198.18.0.1)
    assert " ip address 198.18.0.7 255.255.255.254" in cfg
    assert " neighbor 198.18.0.6 remote-as 64496" in cfg
    assert "ip prefix-list" not in cfg and "prefix-list CUST" not in cfg   # no --accept, no filter
    assert "fall-over bfd" not in cfg


def test_isp_pe_options():
    cfg = IspPe(name="ISP4", asn=64500, handoff="203.0.113.32/29", accept=["198.51.100.0/24"],
                originate=["203.0.113.0/24"], loopback="198.18.0.246", bfd=True).render()
    assert "ip prefix-list CUST-AS64511-IN seq 5 permit 198.51.100.0/24" in cfg
    assert " neighbor 203.0.113.34 prefix-list CUST-AS64511-IN in" in cfg
    assert "ip route 203.0.113.0 255.255.255.0 Null0" in cfg
    assert " network 203.0.113.0 mask 255.255.255.0" in cfg
    assert " network 203.0.113.32 mask" not in cfg      # an aggregate replaces the handoff
    assert " bgp router-id 198.18.0.246" in cfg
    assert " neighbor 203.0.113.34 fall-over bfd" in cfg


def test_two_isps_peer_with_each_other():
    """ISP1 keeps the default (second address); ISP2 takes the first, so they don't clash."""
    isp1 = IspPe(name="ISP1", asn=64501, handoff="198.18.11.0/29", upstream_net="198.18.0.0/31",
                 upstream_asn=64502, upstream_name="ISP2").render()
    isp2 = IspPe(name="ISP2", asn=64502, handoff="198.18.12.0/29", upstream_net="198.18.0.0/31",
                 upstream_ip="198.18.0.0", upstream_asn=64501, upstream_name="ISP1").render()
    assert " ip address 198.18.0.1 255.255.255.254" in isp1 and " neighbor 198.18.0.0 remote-as 64502" in isp1
    assert " ip address 198.18.0.0 255.255.255.254" in isp2 and " neighbor 198.18.0.1 remote-as 64501" in isp2


@pytest.mark.parametrize("bad", [
    {"handoff": "198.18.64.8/31"},
    {"upstream_ip": "198.18.0.0"},                          # upstream_ip without upstream_net
    {"upstream_net": "198.18.0.6/31", "upstream_ip": "198.18.0.9"},  # not on the link                          # no room for ISP + customer
    {"upstream_net": "198.18.0.0/29"},                      # core link must be /31 or /30
    {"upstream_net": "198.18.64.8/31"},                     # overlaps the handoff
    {"customer_iface": "port4"},                            # not an IOL interface
    {"upstream_net": "198.18.0.6/31", "upstream_iface": "e0/1"},  # same interface twice
    {"name": "bad name"},
])
def test_isp_pe_refuses_bad_input(bad):
    with pytest.raises(ValidationError):
        IspPe(**{"name": "ISP3", "asn": 64499, **bad})


def test_ios_errors_name_the_refused_line():
    out = ("ISP3(config)#router bgp 64499\nISP3(config-router)#neighbor 1.1.1.1 remot 5\n"
           "                                          ^\n% Invalid input detected at '^' marker.\n")
    errors = _ios_errors(out)
    assert len(errors) == 1 and "remot 5" in errors[0]
    assert _ios_errors("ISP3(config)#hostname ISP3\nISP3(config)#") == []


# ---- link targets, against a fake EVE (reads only) ----
class _FakeEve:
    class _settings:
        url = "https://192.0.2.10"

    def lab_nodes(self, lab):
        from labctl.models import EveNode
        return [EveNode(id=5, name="EDGE-FGT01", type="qemu", template="fortinet", image="x", status=0)]

    def node_interfaces(self, lab, node_id):
        return {"ethernet": [{"name": "port1", "network_id": 7}, {"name": "port2", "network_id": 0}]}

    def lab_networks(self, lab):
        return {"7": {"name": "ISP1-BR1"}, "8": {"name": "OOB-MGMT-714"}}

    def network_detail(self, lab, net_id):
        return {7: {"smart": 0, "pnet_out": ""},
                8: {"smart": 1, "pnet_out": "pnet4", "native_vlan": 1}}[int(net_id)]


@pytest.fixture
def lab(tmp_path, monkeypatch):
    from labctl import nodes, state
    from labctl.config import TEST_LAB
    monkeypatch.setattr(nodes, "load_state", lambda p: state.load_state(p, tmp_path))
    state.record(TEST_LAB, "nodes", "FGT01", {"eve_id": 1, "kind": "fortigate", "links": {}}, state_dir=tmp_path)
    return nodes.Lab(TEST_LAB, _FakeEve())


def test_link_to_a_free_labctl_port_draws_a_new_link(lab):
    assert lab.resolve("FGT01:port4", me="ISP3") == ("p2p", "FGT01", "port4")


def test_link_to_alexs_node_joins_the_network_its_port_is_on(lab):
    assert lab.resolve("EDGE-FGT01:port1", me="ISP3") == ("join", "ISP1-BR1", 7)
    assert lab.resolve("@ISP1-BR1") == ("join", "ISP1-BR1", 7)


def test_an_uplinked_network_needs_a_vlan(lab):
    from labctl.eve import GuardrailError
    assert lab.resolve("@OOB-MGMT-714:714") == ("join", "OOB-MGMT-714", 8)
    with pytest.raises(GuardrailError, match="give the VLAN"):
        lab.resolve("@OOB-MGMT-714")
    with pytest.raises(GuardrailError):
        lab.resolve("@OOB-MGMT-714:10")


def test_link_to_an_unconnected_port_on_alexs_node_is_refused(lab):
    from labctl.eve import GuardrailError
    with pytest.raises(GuardrailError, match="won't change it"):
        lab.resolve("EDGE-FGT01:port2", me="ISP3")


@pytest.mark.parametrize("target", ["NOPE:port1", "EDGE-FGT01:port9", "@NOPE", "FGT01:e0/1", "ISP3:e0/0"])
def test_bad_link_targets(lab, target):
    with pytest.raises(ValueError):
        lab.resolve(target, me="ISP3")


def test_ubuntu_seed_matches_interfaces_by_mac():
    import yaml
    from labctl.linux import UbuntuSpec, first_mac, nth_mac, seed_files
    spec = UbuntuSpec(name="U1", interfaces={"eth0": {"address": "192.0.2.10/24"}, "eth1": {"dhcp": True}},
                      gateway="192.0.2.1")
    mac = first_mac("/Team Labs/NetLab/x.unl", "U1")
    net = yaml.safe_load(seed_files(spec, "/Team Labs/NetLab/x.unl", mac, "HASH", "KEY")["network-config"])
    assert net["ethernets"]["eth0"]["match"]["macaddress"] == mac
    assert net["ethernets"]["eth1"]["match"]["macaddress"] == nth_mac(mac, 1)
    assert net["ethernets"]["eth0"]["routes"] == [{"to": "default", "via": "192.0.2.1"}]
    assert net["ethernets"]["eth1"]["dhcp4"] is True
    assert nth_mac("50:00:2f:56:a3:00", 1) == "50:00:2f:56:a3:01"


@pytest.mark.parametrize("bad", [
    {"interfaces": {"ens3": {"dhcp": True}}},
    {"interfaces": {"eth0": {"address": "192.0.2.10/24", "dhcp": True}}},
])
def test_ubuntu_spec_refuses_bad_input(bad):
    from labctl.linux import UbuntuSpec
    with pytest.raises(ValidationError):
        UbuntuSpec(name="U1", **bad)


def test_ubuntu_gateway_must_be_on_a_subnet():
    from labctl.linux import UbuntuSpec
    with pytest.raises(ValueError):
        UbuntuSpec(name="U1", interfaces={"eth0": {"address": "192.0.2.10/24"}}, gateway="198.51.100.1").gateway_iface()


def test_seed_path_stays_in_the_seed_folder():
    from labctl.linux import SEED_DIR, seed_path
    assert seed_path("/Team Labs/NetLab/lab-l15.unl", "U1") == f"{SEED_DIR}/lab-l15-u1.iso"
    with pytest.raises(ValueError):
        seed_path("/Team Labs/NetLab/lab-l15.unl", "../x")
