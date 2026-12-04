import json
import subprocess

import pytest

from wam import network


def _fake(monkeypatch, answers):
    calls = []

    def run(argv, capture_output=True, text=True, timeout=60):
        args = argv[1:]
        calls.append(args)
        for prefix, (rc, out, err) in answers:
            if args[:len(prefix)] == prefix:
                return subprocess.CompletedProcess(argv, rc, out, err)
        raise AssertionError(args)
    monkeypatch.setattr(network.subprocess, "run", run)
    return calls


def _ctr(cid, name):
    return {"Id": cid + "0" * 52, "Name": "/" + name, "Config": {"Labels": {"runtipi.appurn": name + ":wizardapps",
            "com.docker.compose.service": name}}, "State": {"Running": True}, "HostConfig": {"NetworkMode": "bridge"},
            "NetworkSettings": {"Ports": {}, "Networks": {}}}


def test_container_removed_between_ps_and_inspect_is_skipped(monkeypatch):
    found = [_ctr("aaaaaaaaaaaa", "files"), _ctr("bbbbbbbbbbbb", "notes")]
    _fake(monkeypatch, [
        (["network", "ls"], (0, "", "")),
        (["ps"], (0, "aaaaaaaaaaaa\nc8fc385962ff\nbbbbbbbbbbbb\n", "")),
        (["inspect"], (1, json.dumps(found), "error: no such object: c8fc385962ff\n")),
    ])
    live = network.observe(["docker"])
    assert [c["name"] for c in live["containers"]] == ["files", "notes"]


def test_network_removed_between_ls_and_inspect_is_skipped(monkeypatch):
    nets = [{"Name": "files_wizardapps_network", "Labels": {}, "IPAM": {"Config": [{"Subnet": "10.1.0.0/24"}]}}]
    _fake(monkeypatch, [
        (["network", "ls"], (0, "n1\nn2\n", "")),
        (["network", "inspect"], (1, json.dumps(nets), "Error: No such network: n2\n")),
        (["ps"], (0, "", "")),
    ])
    assert list(network.observe(["docker"])["networks"]) == ["files_wizardapps_network"]


def test_network_removed_real_docker_wording_is_skipped(monkeypatch):
    # Real Docker (29.x) words a vanished network as "Error response from daemon: network <id> not found".
    nets = [{"Name": "files_wizardapps_network", "Labels": {}, "IPAM": {"Config": [{"Subnet": "10.1.0.0/24"}]}}]
    _fake(monkeypatch, [
        (["network", "ls"], (0, "n1\na959c8e1dfcc\n", "")),
        (["network", "inspect"], (1, json.dumps(nets), "Error response from daemon: network a959c8e1dfcc not found\n")),
        (["ps"], (0, "", "")),
    ])
    assert list(network.observe(["docker"])["networks"]) == ["files_wizardapps_network"]


def test_not_found_for_something_else_still_fails(monkeypatch):
    _fake(monkeypatch, [
        (["network", "ls"], (0, "", "")),
        (["ps"], (0, "aaaaaaaaaaaa\n", "")),
        (["inspect"], (1, "", "Error response from daemon: context not found\n")),
    ])
    with pytest.raises(network.NetworkError):
        network.observe(["docker"])


def test_other_inspect_errors_still_fail(monkeypatch):
    _fake(monkeypatch, [
        (["network", "ls"], (0, "", "")),
        (["ps"], (0, "aaaaaaaaaaaa\n", "")),
        (["inspect"], (1, "", "permission denied while trying to connect to the Docker daemon socket\n")),
    ])
    with pytest.raises(network.NetworkError):
        network.observe(["docker"])
