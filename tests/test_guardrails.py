import pytest

from labctl.eve import GuardrailError, check_lab_path, quote_path


def test_lab_inside_folder_is_allowed():
    assert check_lab_path("/Team Labs/NetLab/Core Lab .unl")


@pytest.mark.parametrize("path", [
    "/Other Admin/lab.unl",                       # someone else's folder
    "/Team Labs/NetLab/../Other/lab.unl",      # climbs out of the folder
    "/Team Labs/NetLab Extra/lab.unl",         # look-alike folder name
    "/Team Labs/NetLab/not-a-lab",             # not a .unl file
])
def test_lab_outside_folder_is_refused(path):
    with pytest.raises(GuardrailError):
        check_lab_path(path)


def test_quote_keeps_the_space_before_unl():
    assert quote_path("/Team Labs/NetLab/Core Lab .unl") == \
        "Team%20Labs/NetLab/Core%20Lab%20.unl"


def test_unguarded_requests_refuse_writes(tmp_path):
    eve = _client(tmp_path)
    with pytest.raises(GuardrailError):
        eve._request("POST", "/api/labs/x.unl/nodes")
    with pytest.raises(GuardrailError):
        eve._request("DELETE", "/api/labs/x.unl/nodes/1")


def _client(tmp_path):
    from labctl.config import EveSettings
    from labctl.eve import EveClient
    return EveClient(EveSettings(url="https://127.0.0.1", user="u", default_lab="x", password="p"),
                     state_dir=tmp_path)


@pytest.mark.parametrize("path", [
    "/api/labs/x.unl/nodes/1/start",
    "/api/labs/x.unl/nodes/1/stop/stopmode=3",
    "/api/labs/x.unl/nodes/1/wipe",
    "/api/wipe/x/1",
])
def test_action_gets_count_as_writes(path, tmp_path):
    with pytest.raises(GuardrailError):
        _client(tmp_path)._request("GET", path)


def test_writes_refused_outside_the_folder(tmp_path):
    eve = _client(tmp_path)
    with pytest.raises(GuardrailError):
        eve.create_network("/Other Admin/lab.unl", "x")
    with pytest.raises(GuardrailError):
        eve.create_lab("/Team Labs/other.unl")
    with pytest.raises(GuardrailError):
        eve.create_node("/Team Labs/NetLab Extra/lab.unl", {})


def test_joined_network_can_be_used_but_not_deleted(tmp_path):
    from labctl.config import TEST_LAB
    from labctl.state import record
    record(TEST_LAB, "networks", "ISP1-BR1", {"eve_id": 7, "owned": False}, state_dir=tmp_path)
    eve = _client(tmp_path)
    eve._check_network(TEST_LAB, 7)                    # connecting a labctl node to it: allowed
    with pytest.raises(GuardrailError):
        eve.delete_network(TEST_LAB, 7)                # deleting it: refused before any call


def test_only_labs_labctl_created_can_be_deleted(tmp_path):
    eve = _client(tmp_path)
    with pytest.raises(GuardrailError):
        eve.delete_lab("/Team Labs/NetLab/Core Lab .unl")


def test_node_writes_need_the_state_file(tmp_path):
    from labctl.config import TEST_LAB
    eve = _client(tmp_path)
    for call in (eve.start_node, eve.stop_node, eve.wipe_node, eve.delete_node):
        with pytest.raises(GuardrailError):
            call(TEST_LAB, 1)
    with pytest.raises(GuardrailError):
        eve.delete_network(TEST_LAB, 1)


def test_console_checks_are_show_only():
    from labctl.console import ios_show
    with pytest.raises(ValueError):
        ios_show("127.0.0.1", 1, ["show version", "configure terminal"])
