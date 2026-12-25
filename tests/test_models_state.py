from labctl.models import EveNode
from labctl.state import lab_slug, managed_node_ids


def test_node_parses_and_ignores_extra_fields():
    n = EveNode.model_validate({
        "id": 1, "name": "INET-CORE01", "type": "iol", "template": "iol",
        "image": "i86bi_LinuxL3-AdvEnterpriseK9-M2_157_3_May_2018.bin", "status": 2,
        "console": "", "ethernet": 3, "url": "telnet://192.0.2.10:55573",
        "left": 10, "top": 20, "config": "0",
    })
    assert n.status_text == "running"


def test_unknown_status_is_not_guessed():
    n = EveNode(id=1, name="x", type="iol", template="iol", image="i", status=7)
    assert n.status_text == "unknown(7)"


def test_lab_slug():
    assert lab_slug("/Team Labs/NetLab/Core Lab .unl") == "core-lab"


def test_no_state_file_means_nothing_managed(tmp_path):
    assert managed_node_ids("/Team Labs/NetLab/none.unl", tmp_path) == set()


def test_managed_ids_come_from_state(tmp_path):
    (tmp_path / "t.yaml").write_text("lab: x\nnodes:\n  ISP3:\n    eve_id: 26\n    role: isp-pe\n")
    assert managed_node_ids("/Team Labs/NetLab/t.unl", tmp_path) == {26}


def test_interface_ids():
    from labctl.nodes import interface_id
    assert [interface_id("iol-router", f"e0/{p}") for p in range(4)] == [0, 16, 32, 48]
    assert interface_id("iol-switch", "e1/2") == 33
    assert interface_id("fortigate", "port1") == 0 and interface_id("fortigate", "port8") == 7
    assert interface_id("ubuntu", "eth1") == 1
