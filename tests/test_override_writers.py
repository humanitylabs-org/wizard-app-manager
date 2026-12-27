"""The network block, the share mounts and the one-shot job labels live in one user-config override (#1846)."""
import itertools

import pytest

from wam import network, stock_grants


class Disk:
    def read(self, p):
        return p.read_text() if p.exists() else None

    def write(self, p, text, mode=0o644):
        p.write_text(text)
        return True


def _writers(path, link="wizard-link-messenger--contacts", target="/shared"):
    nets = {"services": {"messenger": {link: None}}, "networks": {link: {"name": link, "external": True}}}
    shares = {"messenger": [{"type": "bind", "source": "/data/photos", "target": target}]}
    return {"networks": lambda: network.write_overlay(path, nets),
            "jobs": lambda: stock_grants.write_jobs_overlay(Disk(), path, ["unified-init"]),
            "shares": lambda: stock_grants.write_share_overlay(Disk(), path, shares)}


@pytest.mark.parametrize("order", list(itertools.permutations(("networks", "jobs", "shares"))))
def test_a_second_round_changes_nothing(tmp_path, order):
    """Each writer reported a change every round, and a changed job label restarts the app: every 10 minutes."""
    path = tmp_path / "docker-compose.yml"
    path.write_text("# mine\nservices:\n  messenger:\n    environment:\n      A: '1'\n")
    writers = _writers(path)
    assert all(writers[w]() for w in order)
    text = path.read_text()
    assert not any(writers[w]() for w in order * 2)
    assert path.read_text() == text and text.startswith("# mine\n")


def test_a_real_change_is_still_written(tmp_path):
    path = tmp_path / "docker-compose.yml"
    for write in _writers(path).values():
        assert write()
    assert _writers(path, link="wizard-link-messenger--files")["networks"]()
    assert _writers(path, target="/other")["shares"]()
    doc = network.load_yaml(path.read_text())
    assert doc["services"]["messenger"]["networks"].value == {"wizard-link-messenger--files": None}
    assert [v["target"] for v in doc["services"]["messenger"]["volumes"]] == ["/other"]
    assert stock_grants.write_jobs_overlay(Disk(), path, []) and not stock_grants.write_jobs_overlay(Disk(), path, [])
