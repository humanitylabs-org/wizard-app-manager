"""Write an app's recipe folder `repos/<store>/apps/<id>`, also where only Runtipi itself may (wizard-health#42).

On the App Manager (the Runtipi fork) that folder belongs to wam's own user. On stock Runtipi `repos/wizardapps` is a
git clone the runtipi container made as root, so a recipe that is not in the store (an app the owner's agent built)
could not be written there: every such install ended in `PermissionError: .../apps/<id>.tmp-<pid>`. There the finished
folder goes in through the runtipi container, swapped into place in one step.
"""
from __future__ import annotations

import contextlib
import filecmp
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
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
    if _sh('rm -rf "$1"', _inside(dst)).returncode:
        print(f"WARNING: {dst.name}'s recipe could not be removed from the store folder", file=sys.stderr)


def write_file(dst: Path, name: str, text: str) -> None:
    """Write one file in the recipe folder, as root through the runtipi container where the folder is root's."""
    try:
        (Path(dst) / name).write_text(text)
    except PermissionError:
        from .app_rename import rt_write
        rt_write(f"{_inside(dst)}/{name}", text.encode())


def drop_file(dst: Path, name: str) -> None:
    """Delete one file from the recipe folder (a missing one is fine), the same two ways."""
    try:
        (Path(dst) / name).unlink(missing_ok=True)
    except PermissionError:
        from .app_rename import _ok, _sh
        _ok(_sh('rm -f "$1"', f"{_inside(dst)}/{name}"), f"remove {Path(dst).name}'s {name}")


def keep(dst: Path) -> Path | None:
    """A private copy of the folder as it is now, for `put_back`; None when there is none."""
    if not dst.is_dir():
        return None
    copy = Path(tempfile.mkdtemp(prefix=".wizard-recipe-before-"))
    shutil.copytree(dst, copy / "recipe", symlinks=True)
    return copy


def forget(copy: Path | None) -> None:
    if copy is not None:
        shutil.rmtree(copy, ignore_errors=True)


def same_files(a: Path, b: Path) -> bool:
    def files(d: Path) -> list[str]:
        return sorted(str(p.relative_to(d)) for p in d.rglob("*") if not p.is_dir())
    names = files(a)
    return names == files(b) and not any(filecmp.cmpfiles(a, b, names, shallow=False)[1:])


def _lay(dst: Path, copy: Path) -> None:
    tmp = staging(dst)
    try:
        shutil.copytree(copy / "recipe", tmp, symlinks=True)
        replace(tmp, dst)
    finally:
        discard(tmp, dst)


HOLD_SECONDS = 0.25


@contextlib.contextmanager
def held(home: Path | None, dst: Path):
    """Keep the recipe now in `dst` there while Runtipi installs or updates from it (#2013).

    Stock Runtipi downloads its store again every 15 minutes (and on any pull) and puts the store's own, maybe older,
    recipe back. It reads this folder when the app's own install starts, minutes after the release was written here if
    dependencies go first, and an update reads it a second time after its backup. So look all the way through, and
    compare every file: a download replaces them one by one. The App Manager respects the pin: nothing to hold there."""
    from . import stock_runtipi
    copy = keep(dst) if stock_runtipi.on(home) else None
    if copy is None:
        yield
        return
    done, told = threading.Event(), set()

    def tell(line: str) -> None:
        if line not in told:
            told.add(line)
            print(line, file=sys.stderr, flush=True)

    def watch() -> None:
        while not done.wait(HOLD_SECONDS):
            try:
                # Without its git folder the store is being downloaded anew: a folder made now would stop that.
                if same_files(copy / "recipe", dst) or not (dst.parents[1] / ".git" / "HEAD").is_file() \
                        or not dst.parent.is_dir():
                    continue
                _lay(dst, copy)
                tell(f"{dst.name}: Runtipi refreshed its store meanwhile; the chosen release's recipe is back in place")
            except (OSError, RuntimeError, subprocess.SubprocessError) as e:   # files come and go: look again
                tell(f"note: {dst.name}'s recipe not checked against the store's refresh ({str(e)[:160]})")
    t = threading.Thread(target=watch, name=f"hold-{dst.name}", daemon=True)
    t.start()
    try:
        yield
    finally:
        done.set()
        t.join()
        forget(copy)


def put_back(dst: Path, copy: Path | None) -> None:
    """Make the folder what it was at `keep`, best effort; the copy is gone afterwards."""
    if copy is None:
        return
    try:
        _lay(dst, copy)
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        print(f"WARNING: {dst.name}'s recipe could not be put back: {str(e)[:160]}", file=sys.stderr)
    finally:
        forget(copy)
