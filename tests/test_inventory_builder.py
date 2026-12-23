import pytest
import json
from types import SimpleNamespace

import clab_client
import nornir_runtime
import settings

NODES = [
    {"name": "r1", "container": "clab-x-r1", "kind": "arista_ceos", "mgmt_ip": "172.20.20.2"},
    {"name": "r2", "container": "clab-x-r2", "kind": "juniper_crpd", "mgmt_ip": "172.20.20.3"},
    {"name": "srv1", "container": "clab-x-srv1", "kind": "linux", "mgmt_ip": "172.20.20.4"},
    {"name": "noip", "container": "clab-x-noip", "kind": "linux", "mgmt_ip": None},
]


def test_build_host_returns_none_when_ssh_node_has_no_mgmt_ip():
    assert nornir_runtime._build_host({"name": "noip", "kind": "arista_ceos", "mgmt_ip": None}) is None


def test_build_host_keeps_linux_node_without_mgmt_ip():
    name, host = nornir_runtime._build_host(NODES[-1])
    assert name == "noip"
    assert host.hostname is None
    assert host.data["container"] == "clab-x-noip"


def test_build_host_sets_platform_and_data_from_kind():
    name, host = nornir_runtime._build_host(NODES[0])
    assert name == "r1"
    assert host.hostname == "172.20.20.2"
    assert host.platform == "arista_eos"
    assert host.data["kind"] == "arista_ceos"
    assert host.data["container"] == "clab-x-r1"


def test_build_nornir_includes_linux_hosts_without_mgmt_ip():
    nr = nornir_runtime._build_nornir(NODES)
    assert set(nr.inventory.hosts.keys()) == {"r1", "r2", "srv1", "noip"}


def test_build_nornir_applies_node_filter_regex():
    nr = nornir_runtime._build_nornir(NODES, node_filter_regex="^r")
    assert set(nr.inventory.hosts.keys()) == {"r1", "r2"}


def test_build_nornir_raises_when_no_hosts_match():
    with pytest.raises(RuntimeError):
        nornir_runtime._build_nornir(NODES, node_filter_regex="^nomatch$")


def test_build_nornir_converts_bad_regex_to_runtime_error():
    # re.error must not leak past _build_nornir: callers only catch RuntimeError.
    with pytest.raises(RuntimeError):
        nornir_runtime._build_nornir(NODES, node_filter_regex="(unclosed[")


def test_build_nornir_worker_count_capped_by_host_count():
    nr = nornir_runtime._build_nornir(NODES, node_filter_regex="^r")
    assert nr.runner.num_workers == 2


def test_live_label_lookup_uses_host_argv_and_extracts_only_labels(monkeypatch):
    monkeypatch.setattr(settings, "CLAB_HOST", "remote")
    monkeypatch.setattr(settings, "CLAB_SUDO", True)
    captured = []

    def run(argv, timeout, label):
        captured.append(argv)
        return SimpleNamespace(returncode=0, stdout=json.dumps({
            "Name": "/clab-x-r1", "Labels": {"role": "leaf"}
        }) + "\n", stderr="")

    monkeypatch.setattr(clab_client, "_run_argv", run)
    result = clab_client._inspect_node_labels([NODES[0]])
    assert result == {"clab-x-r1": {"role": "leaf"}}
    assert captured[0][0] == "ssh"
    assert "sudo -n docker inspect --format" in captured[0][-1]
    assert "Config.Labels" in captured[0][-1]
