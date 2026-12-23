import pytest

import clab_client
import packet_capture
import settings


def test_strip_cidr_removes_prefix_length():
    assert clab_client._strip_cidr("172.20.20.2/24") == "172.20.20.2"


@pytest.mark.parametrize("value", [None, "", "N/A", "-"])
def test_strip_cidr_treats_placeholder_values_as_none(value):
    assert clab_client._strip_cidr(value) is None


def test_short_node_name_strips_clab_lab_prefix():
    assert clab_client._short_node_name("clab-mylab-r1", "mylab") == "r1"


def test_short_node_name_falls_back_to_last_dash_segment():
    # lab name unknown / doesn't match the prefix
    assert clab_client._short_node_name("clab-mylab-r1", None) == "r1"


def test_short_node_name_returns_input_unchanged_when_not_clab_prefixed():
    assert clab_client._short_node_name("bare-host", None) == "bare-host"


def test_normalize_inspect_json_accepts_plain_list():
    raw = [{"name": "clab-x-r1"}]
    assert clab_client._normalize_inspect_json(raw) == raw


def test_normalize_inspect_json_accepts_containers_key():
    raw = {"containers": [{"name": "clab-x-r1"}]}
    assert clab_client._normalize_inspect_json(raw) == raw["containers"]


def test_normalize_inspect_json_accepts_labname_keyed_dict():
    raw = {"mylab": [{"name": "clab-mylab-r1"}, {"name": "clab-mylab-r2"}]}
    result = clab_client._normalize_inspect_json(raw)
    assert result == raw["mylab"]


def test_normalize_inspect_json_raises_on_unrecognized_structure():
    with pytest.raises(RuntimeError):
        clab_client._normalize_inspect_json("not a valid structure")


def test_env_int_returns_default_when_unset(monkeypatch):
    monkeypatch.delenv("SOME_UNSET_INT_VAR", raising=False)
    assert settings._env_int("SOME_UNSET_INT_VAR", 20) == 20


def test_env_int_parses_valid_value(monkeypatch):
    monkeypatch.setenv("SOME_INT_VAR", "42")
    assert settings._env_int("SOME_INT_VAR", 20) == 42


def test_env_int_falls_back_to_default_on_invalid_value(monkeypatch):
    """不正な値で起動時に例外クラッシュせず、警告のみで既定値へフォールバックすること。"""
    monkeypatch.setenv("SOME_BAD_INT_VAR", "not-a-number")
    assert settings._env_int("SOME_BAD_INT_VAR", 20) == 20


def test_find_wireshark_prefers_path_lookup(monkeypatch):
    monkeypatch.setattr(packet_capture.shutil, "which", lambda name: "/usr/bin/wireshark")
    assert packet_capture._find_wireshark() == "/usr/bin/wireshark"


def test_find_wireshark_returns_none_when_not_found_anywhere(monkeypatch):
    monkeypatch.setattr(packet_capture.shutil, "which", lambda name: None)
    monkeypatch.setattr(packet_capture.os.path, "isfile", lambda path: False)
    assert packet_capture._find_wireshark() is None


def test_find_wireshark_falls_back_to_platform_path_on_macos(monkeypatch):
    monkeypatch.setattr(packet_capture.shutil, "which", lambda name: None)
    monkeypatch.setattr(packet_capture.sys, "platform", "darwin")
    monkeypatch.setattr(
        packet_capture.os.path,
        "isfile",
        lambda path: path == "/Applications/Wireshark.app/Contents/MacOS/Wireshark",
    )
    assert (
        packet_capture._find_wireshark()
        == "/Applications/Wireshark.app/Contents/MacOS/Wireshark"
    )
