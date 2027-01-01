"""Write an app's recipe folder `repos/<store>/apps/<id>`, also where only Runtipi itself may (wizard-health#42).

On the App Manager (the Runtipi fork) that folder belongs to wam's own user. On stock Runtipi `repos/wizardapps` is a
git clone the runtipi container made as root, so a recipe that is not in the store (an app the owner's agent built)
could not be written there: every such install ended in `PermissionError: .../apps/<id>.tmp-<pid>`. There the finished
folder goes in through the runtipi container, swapped into place in one step.
"""
from __future__ import annotations

import io
import os
import re
import shutil
import tarfile
import tempfile
from pathlib import Path

NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")
_PUT = ('d="$1"; n="$d.wam-new-$$"; o="$d.wam-old-$$"; rm -rf "$n"; mkdir -p "$n" && tar -xf - -C "$n" '
        '|| { rm -rf "$n"; exit 1; }; '
        'if [ -e "$d" ]; then mv "$d" "$o" || { rm -rf "$n"; exit 1; }; fi; '
        'mv "$n" "$d" || { [ -e "$o" ] && mv "$o" "$d"; rm -rf "$n"; exit 1; }; rm -rf "$o"')


def own(dst: Path) -> bool:
    """This user may write in the folder's parent (or make it, when it does not exist yet)."""
    p = Path(dst).parent
    while not p.exists() and p != p.parent:
        p = p.parent
    return os.access(p, os.W_OK)


def _inside(dst: Path) -> str:
    """The same folder as the runtipi container sees it."""
    repos, store, apps, app_id = Path(dst).parts[-4:]
    if repos != "repos" or apps != "apps" or not NAME.fullmatch(store) or not NAME.fullmatch(app_id):
        raise ValueError(f"not a recipe folder: {dst}")
    return f"/data/repos/{store}/apps/{app_id}"


def staging(dst: Path) -> Path:
    """Where to build the new folder (it does not exist yet): beside `dst`, or in a private temp folder."""
    if own(dst):
        tmp = dst.with_name(f"{dst.name}.tmp-{os.getpid()}")
        shutil.rmtree(tmp, ignore_errors=True)
        return tmp
    return Path(tempfile.mkdtemp(prefix=".wizard-recipe-")) / dst.name


def discard(new: Path, dst: Path) -> None:
    """Drop a folder from `staging` that never became `dst`."""
    shutil.rmtree(new if own(dst) else new.parent, ignore_errors=True)


def _tar(folder: Path) -> bytes:
    def plain(info: tarfile.TarInfo) -> tarfile.TarInfo:   # root's, readable by wam and the apps like the rest
        info.uid = info.gid = 0
        info.uname = info.gname = "root"
        info.mode = 0o755 if info.isdir() else 0o644
        return info
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        t.add(folder, arcname=".", filter=plain)
    return buf.getvalue()


def replace(new: Path, dst: Path) -> None:
    """Move the finished folder `new` (from `staging`) to `dst`, replacing it. On failure `dst` is left as it was."""
    if own(dst):
        from . import dirswap
        dirswap.replace_dir(new, dst)
        return
    from .app_rename import _ok, _sh
    try:
        _ok(_sh(_PUT, _inside(dst), stdin=_tar(new)), f"write {dst.name}'s recipe")
    finally:
        shutil.rmtree(new.parent, ignore_errors=True)


def remove(dst: Path) -> None:
    """Delete the folder, best effort."""
    if own(dst):
        shutil.rmtree(dst, ignore_errors=True)
        return
    from .app_rename import _sh
    _sh('rm -rf "$1"', _inside(dst))
