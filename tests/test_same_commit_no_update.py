"""A fresh box must not offer an update right after install (Miguel, 16 Dec 2026: Files "Version 4 · latest 5").

`write_recipe` raised the store copy's tipi_version on every re-prepare, even at the same commit, so a release-pinned
default prepared twice looked like it had an update. Only a new commit is an update."""
import json

from wam import private

OLD, NEW = "6" * 40, "7" * 40


def write(tmp_path, commit, tipi=4):
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    cfg = src / "config.json"
    cfg.write_text(json.dumps({"id": "files", "tipi_version": tipi, "version": "2.63.23-wizard3"}))
    private.write_recipe(tmp_path / "rt", "wizardapps", src, {"id": "files", "name": "Files"}, "---\nid: files\n---\n# Files\n",
                         cfg, {"services": {}}, commit, source_url="https://github.com/x/files",
                         source_doc={"repo": "x/files"}, selection=None)
    return json.loads((tmp_path / "rt/repos/wizardapps/apps/files/config.json").read_text())["tipi_version"]


def test_same_commit_prepared_again_is_not_an_update(tmp_path):
    assert write(tmp_path, OLD) == 4
    assert write(tmp_path, OLD) == 4
    assert write(tmp_path, OLD) == 4


def test_new_commit_is_an_update(tmp_path):
    assert write(tmp_path, OLD) == 4
    assert write(tmp_path, NEW) == 5
    assert write(tmp_path, NEW) == 5


def test_recipe_raise_still_wins(tmp_path):
    assert write(tmp_path, OLD) == 4
    assert write(tmp_path, NEW, tipi=9) == 9
