"""An app's sign-in folder stays its own: folders 0700, files 0600, at every depth (claude-connection#48).

Stock Runtipi gives everything in an app's data folder a+rwx on every install, start, restart and update, so anything on
the box that reads app data could copy or replace the owner's Claude sign-in, renewal token included. Stock Runtipi has no
setting to leave a folder alone, so `wam serve` closes it again right after (like the gateway's key file, gateway_keys
#1832). The App Manager fork closes the same folders itself: PRIVATE_APP_FOLDERS in app-files-manager.ts, keep both in
step. Docker makes a missing bind folder as root's, and the app then works only because Runtipi opened it: a root-owned
folder goes to the app's own user (`uid`/`gid` in its config.json) before it is closed.
"""
from __future__ import annotations

import json
import stat
import sys
import threading
import time
from pathlib import Path

from .gateway_keys import STORE, RuntipiFiles

FOLDERS = {"wizard-claude": "data/claude"}   # app id -> its folder that is the owner's sign-in from top to bottom

WATCH_EVERY_S = 0.5
WATCH_RETRY_S = 5.0

# In the runtipi container, as root (the folder is the app's user's). argv: the folder inside it, uid, gid.
# Every step goes through an open folder and never through a link, so nothing outside the folder can be changed. Runtipi
# may still be walking through the folder: done once two looks in a row find nothing open. Prints how much it closed.
CLOSE = r"""
const fs = require('fs');
const { O_RDONLY, O_NOFOLLOW, O_NONBLOCK, O_DIRECTORY } = fs.constants;
const [top, uid, gid] = process.argv.slice(1);
const open = (p, dir) => fs.openSync(p, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | (dir ? O_DIRECTORY : 0));
const gone = (e) => ['ENOENT', 'ELOOP', 'ENOTDIR', 'ENXIO'].includes(e.code);
function look(fd) {
  let n = 0;
  if ((fs.fstatSync(fd).mode & 0o777) !== 0o700) { fs.fchmodSync(fd, 0o700); n++; }
  for (const name of fs.readdirSync(`/proc/self/fd/${fd}`)) {
    const p = `/proc/self/fd/${fd}/${name}`;
    let child;
    try {
      const st = fs.lstatSync(p), dir = st.isDirectory();
      if (!dir && (!st.isFile() || (st.mode & 0o777) === 0o600)) continue;
      child = open(p, dir);
      if (dir) n += look(child);
      else if (fs.fstatSync(child).isFile()) { fs.fchmodSync(child, 0o600); n++; }
    } catch (e) { if (!gone(e)) throw e; } finally { if (child !== undefined) fs.closeSync(child); }
  }
  return n;
}
let fd = open('/', true);
try {
  for (const part of top.split('/').filter(Boolean)) {
    const next = open(`/proc/self/fd/${fd}/${part}`, true);
    fs.closeSync(fd);
    fd = next;
  }
} catch (e) { if (gone(e)) { console.log(0); process.exit(0); } throw e; }
if (fs.fstatSync(fd).uid === 0) {
  if (!uid) { console.error("the folder is root's and the app names no user"); process.exit(4); }
  fs.fchownSync(fd, Number(uid), Number(gid));
}
let closed = 0;
for (let quiet = 0, end = Date.now() + 20000; quiet < 2 && Date.now() < end; ) {
  const n = look(fd);
  closed += n;
  quiet = n ? 0 : quiet + 1;
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 250);
}
console.log(closed);
"""


def _open(folder: Path) -> bool:
    """Can anyone but its owner open the folder? Runtipi opens the folder before what is in it, so its own mode tells.
    One wam can't reach is closed already; a link is never followed."""
    try:
        mode = folder.lstat().st_mode
    except OSError:
        return False
    return stat.S_ISDIR(mode) and bool(mode & 0o077)


def _user(root: Path, app: str) -> tuple[str, str]:
    """The user the installed app runs as, ("", "") when its recipe names none."""
    try:
        doc = json.loads((root / "apps" / STORE / app / "config.json").read_text())
        uid, gid = doc.get("uid"), doc.get("gid")
    except (OSError, ValueError, AttributeError):
        return "", ""
    return (str(uid), str(gid)) if type(uid) is int and type(gid) is int else ("", "")


def close(runtipi_root: Path, only: str | None = None) -> list[str]:
    """Close every folder of FOLDERS (or only app `only`'s) that is open; the app ids it closed. Cheap when nothing is
    open: one lstat per app, no container."""
    from .app_rename import _ok, _sh
    root, out = Path(runtipi_root), []
    for app, rel in FOLDERS.items():
        folder = root / "app-data" / STORE / app / rel
        if only not in (None, app) or not _open(folder):
            continue
        _ok(_sh('exec node -e "$1" -- "$2" "$3" "$4"', CLOSE, RuntipiFiles(root)._inner(folder), *_user(root, app),
                timeout=120), f"close {folder}")
        out.append(app)
    return out


def watch_step(c) -> float:
    """One look of the watch below. Returns the seconds until the next one."""
    from . import restore_lock
    try:
        # never into data a backup import or undo is putting back (#1846); the look after it closes what came back open
        with restore_lock.no_restore(getattr(c, "runtipi_root", None), wait=False) as free:
            for app in close(c.runtipi_root) if free else []:
                print(f"private folders: {app}'s sign-in folder was open to everyone; private again", flush=True)
        return WATCH_EVERY_S
    except Exception as e:  # noqa: BLE001 - keep watching
        print(f"private folders: a sign-in folder is still open ({str(e)[:160]})", file=sys.stderr, flush=True)
        return WATCH_RETRY_S


def start_watch(c) -> None:
    """`wam serve`: the folders stay private whoever starts or updates the app (Runtipi's own page too)."""
    def loop():
        while True:
            time.sleep(watch_step(c))
    threading.Thread(target=loop, name="private-folders-watch", daemon=True).start()
