"""An app's sign-in folder stays its own: folders 0700, files 0600, at every depth (claude-connection#48).

Stock Runtipi gives everything in an app's data folder a+rwx on every install, start, restart and update, so anything on
the box that reads app data could copy or replace the owner's Claude sign-in, renewal token included. Stock Runtipi has no
setting to leave a folder alone, so `wam serve` closes it again right after (like the gateway's key file, gateway_keys
#1832). The App Manager fork closes the same folders itself: PRIVATE_APP_FOLDERS in app-files-manager.ts, keep both in
step. Docker makes a missing bind folder as root's, Runtipi's restore makes every folder root's, and the app then works
only because Runtipi opened them: what is root's goes to the app's own user (`uid`/`gid` in its config.json) first.
"""
from __future__ import annotations

import stat
import sys
import threading
import time
from pathlib import Path

from .gateway_keys import STORE, RuntipiFiles

FOLDERS = {"wizard-claude": "data/claude"}   # app id -> its folder that is the owner's sign-in from top to bottom

WATCH_EVERY_S = 0.5
WATCH_RETRY_S = 5.0

# In the runtipi container, as root (the folder is the app's user's, and a restored recipe is root's alone). argv: the
# folder and the app's config.json, as the container names them.
# Every step goes through an open folder and never through a link, so nothing outside the folder can be changed. Runtipi
# may still be walking through the folder: done once two looks in a row find nothing open. Prints how much it closed.
CLOSE = r"""
const fs = require('fs');
const { O_RDONLY, O_NOFOLLOW, O_NONBLOCK, O_DIRECTORY } = fs.constants;
const [top, recipe] = process.argv.slice(1);
let uid, gid;
try { ({ uid, gid } = JSON.parse(fs.readFileSync(recipe, 'utf8'))); } catch {}
const named = Number.isInteger(uid) && Number.isInteger(gid);
const open = (p, dir) => fs.openSync(p, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | (dir ? O_DIRECTORY : 0));
const gone = (e) => ['ENOENT', 'ELOOP', 'ENOTDIR', 'ENXIO'].includes(e.code);
function fix(fd, mode) {
  const st = fs.fstatSync(fd), ours = named && uid !== 0 && st.uid === 0;
  if (ours) fs.fchownSync(fd, uid, gid);
  if ((st.mode & 0o777) !== mode) fs.fchmodSync(fd, mode); else if (!ours) return 0;
  return 1;
}
function look(fd) {
  let n = fix(fd, 0o700);
  for (const name of fs.readdirSync(`/proc/self/fd/${fd}`)) {
    const p = `/proc/self/fd/${fd}/${name}`;
    let child;
    try {
      const st = fs.lstatSync(p), dir = st.isDirectory();
      if (!dir && (!st.isFile() || ((st.mode & 0o777) === 0o600 && st.uid !== 0))) continue;
      child = open(p, dir);
      if (dir) n += look(child);
      else if (fs.fstatSync(child).isFile()) n += fix(child, 0o600);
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
if (!named && fs.fstatSync(fd).uid === 0) { console.error("the folder is root's and the app names no user"); process.exit(4); }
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


def close(runtipi_root: Path, only: str | None = None) -> list[str]:
    """Close every folder of FOLDERS (or only app `only`'s) that is open; the app ids it closed. Cheap when nothing is
    open: one lstat per app, no container."""
    from .app_rename import _ok, _sh
    root, out = Path(runtipi_root), []
    for app, rel in FOLDERS.items():
        folder = root / "app-data" / STORE / app / rel
        if only not in (None, app) or not _open(folder):
            continue
        inner = RuntipiFiles(root)._inner
        _ok(_sh('exec node -e "$1" -- "$2" "$3"', CLOSE, inner(folder),
                inner(root / "apps" / STORE / app / "config.json"), timeout=120), f"close {folder}")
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
