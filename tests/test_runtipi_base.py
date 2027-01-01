"""An existing box's Runtipi base moves to the release the installer needs, in place (#1918, wam/runtipi_base.py)."""
import os
import re
import stat
from pathlib import Path

import pytest

from wam import runtipi_base as rb

OLD_ENV = ("TIPI_VERSION=v4.10.2\nNGINX_PORT=8480\nINTERNAL_IP=127.0.0.1\nPOSTGRES_PASSWORD=pw=1\n"
           "JWT_SECRET=jwt==\nMINE=a b\n")
COMPOSE = "services:\n  runtipi-db:\n    image: postgres:14\n"
# Like runtipi-cli: works on its own folder, writes a new .env from the env file, exits 0 on its own errors.
CLI = """#!/bin/sh
cd "$(dirname "$0")"; echo "$*" >> calls
[ "$1 $2 $3" = "prepare --no-permissions --env-file" ] || exit 9
{ echo TIPI_VERSION=%(version)s; echo NGINX_PORT=80; grep -v ^NGINX_PORT= "$4"; %(env)s } > .env
printf 'services:\\n  runtipi-db:\\n    image: postgres:%(pg)s\\n  runtipi: {}\\n' > docker-compose.yml
printf %(version)s > VERSION
%(end)s
"""


def cli(version="v4.12.0", pg="14", env='grep ^NGINX_PORT= "$4";', end=""):
    def fetch(_version, folder):
        p = Path(folder) / "runtipi-cli"
        p.write_text(CLI % {"version": version, "pg": pg, "env": env, "end": end})
        p.chmod(0o755)
        return p
    return fetch


@pytest.fixture
def box(tmp_path):
    root, home = tmp_path / "runtipi", tmp_path / ".wizard-os"
    (root / "app-data" / "notes").mkdir(parents=True)
    (root / "app-data" / "notes" / "n.txt").write_text("mine")
    (root / ".env").write_text(OLD_ENV)
    (root / "docker-compose.yml").write_text(COMPOSE)
    (root / "VERSION").write_text("v4.10.2")
    (root / "runtipi-cli").write_text("old cli")
    return root, home


def files(root):
    return {f: (root / f).read_text() for f in rb.FILES}


def up(box, target="v4.12.0", **kw):
    return rb.upgrade(*box, target, fetch=cli(**kw), docker=lambda: ["docker"])


def test_an_old_base_moves_and_keeps_every_setting(box):
    root, home = box
    inodes = [(root / f).stat().st_ino for f in (".env", "docker-compose.yml")]
    was = files(root)
    res = up(box)
    assert (res["upgraded"], res["from"], res["to"]) == (True, "v4.10.2", "v4.12.0")
    env = rb.env_lines((root / ".env").read_text())
    assert env == {**rb.env_lines(OLD_ENV), "TIPI_VERSION": "v4.12.0"}
    assert "runtipi: {}" in (root / "docker-compose.yml").read_text() and (root / "VERSION").read_text() == "v4.12.0"
    assert "prepare" in (root / "runtipi-cli").read_text() and os.access(root / "runtipi-cli", os.X_OK)
    assert not (root / rb.NEW_CLI).exists()
    # The runtipi container mounts these two files by inode.
    assert inodes == [(root / f).stat().st_ino for f in (".env", "docker-compose.yml")]
    saved = Path(res["saved"])
    assert files(saved) == was and stat.S_IMODE(saved.stat().st_mode) == 0o700
    assert (root / "app-data" / "notes" / "n.txt").read_text() == "mine"
    assert up(box) == {"upgraded": False, "from": "v4.12.0", "to": "v4.12.0"}
    assert (root / "calls").read_text().count("prepare") == 1


@pytest.mark.parametrize("kw,why", [
    ({"version": "v4.10.2", "end": "echo 'Error: docker version 27.5.1 is not supported'"}, "27.5.1 is not supported"),
    ({"env": ""}, "settings changed: NGINX_PORT"),
    ({"pg": "17"}, "Postgres 14 to 17"),
    ({"end": "exit 3"}, "could not be set up"),
])
def test_a_failed_step_puts_the_old_base_back(box, kw, why):
    root, home = box
    was = files(root)
    with pytest.raises(rb.BaseRefused, match=re.escape(why)):
        up(box, **kw)
    assert files(root) == was and not (root / rb.NEW_CLI).exists()
    assert not list((home / rb.SAVE_DIR).iterdir())


def test_a_base_never_moves_back_and_an_unknown_one_stays(box):
    root, _ = box
    for here, target in (("v4.12.0", "v4.10.2"), ("nightly", "v4.12.0"), ("", "v4.12.0")):
        (root / ".env").write_text(f"TIPI_VERSION={here}\n")
        assert up(box, target)["upgraded"] is False
    assert not (root / "calls").exists()
    with pytest.raises(rb.BaseRefused, match="not a Runtipi release"):
        up(box, "latest")


def test_a_run_killed_half_way_starts_over_from_the_old_files(box, monkeypatch):
    root, home = box
    was = files(root)
    with monkeypatch.context() as m:                    # killed: no clean-up runs, unchecked new files stay behind
        m.setattr(rb, "_put_back", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            up(box, env="")
    assert "v4.12.0" in (root / ".env").read_text() and (root / rb.NEW_CLI).exists()
    res = up(box)
    assert res["upgraded"] is True and files(Path(res["saved"])) == was
    assert rb.env_lines((root / ".env").read_text())["NGINX_PORT"] == "8480"
    assert "prepare" in (root / "runtipi-cli").read_text() and not (root / rb.NEW_CLI).exists()
