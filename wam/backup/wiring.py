"""The connection files of the apps a restore leaves alone (#1846).

The App Manager derives them from which apps are installed, so its watches rewrite them for the restored set of apps.
An app the restore replaces has them in its undo copy; for every other installed app the import keeps a copy here, and
undo puts it back, so the box is again what it was.
"""
from __future__ import annotations

import stat

from . import filesystem as datafs
from .filesystem import Path

FILES = (("user-config", "docker-compose.yml"), ("app-data", "wizard/grants.json"))     # (Runtipi folder, app's file)
GRANTS = ("wizard", "wizard/grants.json")


def _regular(p: Path) -> bool:
    return p.is_file() and not p.is_symlink()


def keep(root: Path, urns: list[str], to: Path) -> list[dict]:
    """Copy the files of these apps under `to`; the journal rows `put_back` needs (a missing file has no copy)."""
    rows = []
    for urn in urns:
        app_id, store = urn.split(":")
        for part, name in FILES:
            rel = f"{part}/{store}/{app_id}/{name}"
            src, row = Path(root / rel), {"path": rel, "copy": None}
            if _regular(src):
                st, copy = datafs.lstat(src), Path(to / rel)
                copy.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                with datafs.open(src, "rb") as f:
                    copy.write_bytes(f.read())
                row.update({"copy": str(copy), "mode": stat.S_IMODE(st.st_mode), "uid": st.st_uid, "gid": st.st_gid})
            rows.append(row)
    return rows


def _same(dst: Path, row: dict, body: bytes) -> bool:
    if not _regular(dst):
        return False
    st = datafs.lstat(dst)
    if (stat.S_IMODE(st.st_mode), st.st_uid, st.st_gid) != (row["mode"], row["uid"], row["gid"]):
        return False
    with datafs.open(dst, "rb") as f:
        return f.read() == body


def _put(root: Path, row: dict) -> None:
    dst = Path(root / row["path"])
    if row["copy"] is None:
        if _regular(dst):
            dst.unlink()
        return
    if not dst.parent.is_dir():      # the owner removed the app since the import
        return
    body = Path(row["copy"]).read_bytes()
    if _same(dst, row, body):
        return
    tmp = dst.with_name(f".{dst.name}.undo")
    tmp.unlink(missing_ok=True)
    with datafs.open(tmp, "wb") as f:
        f.write(body)
    tmp.chmod(row["mode"])
    st = datafs.lstat(tmp)
    if (st.st_uid, st.st_gid) != (row["uid"], row["gid"]):
        datafs.chown(tmp, row["uid"], row["gid"])
    datafs.rename(tmp, dst)


def put_back(root: Path, rows: list[dict]) -> list[str]:
    """The files as they were before the import. Returns a note for each one that could not be put back."""
    notes = []
    for row in rows:
        try:
            _put(root, row)
        except OSError as e:
            notes.append(f"{row['path']}: its connection settings were not put back: {e}")
    return notes
