"""Unix sockets in an app's data wait outside it while stock Runtipi copies that data before an update (#2057).

Stock Runtipi stops the app, copies its data folder (the backup), starts it again and then updates it. Its copy opens
every entry, a socket can't be opened (ENXIO), and one socket fails the whole update. The App Manager fork's copy skips
sockets; stock Runtipi has no setting for it. Extra agents keep running while the Agent Service is stopped, so their
`ingress.sock` is alive at that moment and deleting it would cut the agent off until it restarts. A rename keeps a live
socket working, so each one is moved beside the app's data (same disk, `<app-data>/.wam-aside-sockets/<store>/<app>`)
and moved back to its own path when the copy is done. Only one whose program ended meanwhile (the app's own: it was
stopped for the copy) stays away: that program could not clean up after itself, and may not start with it there.

One helper in the runtipi container does the moving as root (the files are the agents' own). It puts everything back
when wam ends the conversation or dies.
"""
from __future__ import annotations

import contextlib
import fcntl
import subprocess
import sys
import threading
import time
from pathlib import Path

ASIDE = ".wam-aside-sockets"
POLL_S = 0.2
RETRY_S = 2.0
END_S = 60
HOST_PROC = "/host/proc"                      # where Runtipi's own compose file mounts the box's /proc
COPY_PHASES = ("stopping", "copying")           # Runtipi's job phases from stopping the app to the end of the copy
COPY_FAILED = "Failed to copy app data for backup"

# argv: the app's data folder, the folder its sockets wait in, the box's /proc. stdin: `park` (keep the
# data free of sockets) or `back`; its end means `back` and exit. Every step goes through open folders and never through
# a link: an agent can write its own folders, and nothing outside the app's data may be moved. `backups` folders are the
# ones Runtipi doesn't copy.
HELPER = r"""
const fs = require('fs'), path = require('path');
const { O_RDONLY, O_NOFOLLOW, O_DIRECTORY } = fs.constants;
const [data, aside, proc] = process.argv.slice(1);
const open = (p) => fs.openSync(p, O_RDONLY | O_NOFOLLOW | O_DIRECTORY);
const gone = (e) => ['ENOENT', 'ELOOP', 'ENOTDIR'].includes(e.code);
const quiet = (f) => { try { return f(); } catch (e) { if (!gone(e)) throw e; } };
const told = new Set();
const note = (what, e) => {
  const line = `${what}: ${e.code || e.message}`;
  if (!told.has(line)) { told.add(line); console.error(line); }
};
function look(fd, rel, found) {
  for (const entry of fs.readdirSync(`/proc/self/fd/${fd}`, { withFileTypes: true })) {
    if (entry.name === 'backups') continue;
    const at = path.join(rel, entry.name);
    if (entry.isSocket()) found.push(at);
    else if (entry.isDirectory()) quiet(() => {
      const child = open(`/proc/self/fd/${fd}/${entry.name}`);
      try { look(child, at, found); } finally { fs.closeSync(child); }
    });
  }
  return found;
}
function inside(rel, step) {   // step(the entry's path through its open folder)
  let fd = open(data);
  try {
    for (const part of path.dirname(rel).split('/').filter((p) => p && p !== '.')) {
      const next = open(`/proc/self/fd/${fd}/${part}`);
      fs.closeSync(fd);
      fd = next;
    }
    return step(`/proc/self/fd/${fd}/${path.basename(rel)}`);
  } finally { fs.closeSync(fd); }
}
const sockets = () => quiet(() => {
  const fd = open(data);
  try { return look(fd, '', []); } finally { fs.closeSync(fd); }
}) || [];
let count = 0, before = null;   // before: the names bound when the helper started
function park(rel) {
  quiet(() => inside(rel, (from) => {
    if (!fs.lstatSync(from).isSocket()) return;
    fs.mkdirSync(aside, { recursive: true, mode: 0o700 });
    const to = path.join(aside, `${process.pid}-${Date.now()}-${count++}`);
    fs.writeFileSync(`${to}.json`, JSON.stringify({ rel, live: !!before && before.has(path.basename(rel)) }));
    try {
      fs.renameSync(from, to);
      if (!fs.lstatSync(to).isSocket()) { fs.renameSync(to, from); throw new Error('no longer a socket'); }
    } catch (e) { fs.rmSync(`${to}.json`, { force: true }); throw e; }
  }));
}
// The file names some process has bound a socket to, null when unknown. Asked of the kernel and never by connecting:
// that is a visitor the agent's own program has to deal with.
function bound() {
  const names = new Set();
  if (!fs.existsSync(`${proc}/1/net/unix`)) return null;   // other users' processes may be hidden too
  for (const pid of fs.readdirSync(proc)) {
    if (!/^\d+$/.test(pid)) continue;
    let text;
    try { text = fs.readFileSync(`${proc}/${pid}/net/unix`, 'utf8'); } catch (e) {
      if (['ENOENT', 'ESRCH', 'EINVAL'].includes(e.code)) continue;   // ended meanwhile
      return null;
    }
    for (const line of text.split('\n')) {   // Num RefCount Protocol Flags Type St Inode Path
      const at = /^(?:\S+\s+){7}(.+)$/.exec(line.trimStart());
      if (at) names.add(path.basename(at[1]));
    }
  }
  return names;
}
function back() {
  const waiting = quiet(() => fs.readdirSync(aside)) || [], now = waiting.length ? bound() : null;
  for (const name of waiting) {
    if (!name.endsWith('.json')) continue;
    const record = path.join(aside, name), from = record.slice(0, -5);
    try {
      const { rel, live } = JSON.parse(fs.readFileSync(record, 'utf8'));
      const ended = live && now && !now.has(path.basename(rel));
      if (fs.existsSync(from) && !ended) {
        // a link never replaces what the app made there meanwhile
        quiet(() => inside(rel, (to) => {
          try { fs.linkSync(from, to); } catch (e) { if (e.code !== 'EEXIST') throw e; }
        }));
      }
      fs.rmSync(from, { force: true });
      fs.rmSync(record, { force: true });
    } catch (e) { note(`not put back (${from})`, e); }
  }
  for (let d = aside, n = 0; n < 3; d = path.dirname(d), n++) try { fs.rmdirSync(d); } catch { break; }
}
let want = '', ended = false, known = [];
process.stdin.setEncoding('utf8');
process.stdin.on('data', (text) => { want = text.trim().split('\n').pop() || want; });
process.stdin.on('end', () => { ended = true; });
process.stdin.on('error', () => { ended = true; });
const pause = (ms) => new Promise((r) => setTimeout(r, ms));
(async () => {
  back();   // what an interrupted update left aside
  try { before = bound(); known = sockets(); } catch (e) { note('not looked through', e); }
  console.log('ready');
  let parked = false;
  while (!ended) {
    if (want === 'park') {
      parked = true;
      for (const rel of known) try { park(rel); } catch (e) { note(`not moved (${rel})`, e); }
      try { known = sockets(); } catch (e) { note('not looked through', e); known = []; }
      await pause(100);
    } else {
      if (parked) { back(); parked = false; console.log('back'); }
      await pause(50);
    }
  }
  back();
  process.exit(0);
})();
"""


def _start(urn: str) -> subprocess.Popen:
    from .agent_link import _docker
    from .app_rename import RUNTIPI_CONTAINER, app_data_dir
    app, store = urn.split(":", 1)
    base = app_data_dir()
    return subprocess.Popen(_docker() + ["exec", "-i", RUNTIPI_CONTAINER, "node", "-e", HELPER, "--",
                                         f"{base}/{store}/{app}", f"{base}/{ASIDE}/{store}/{app}", HOST_PROC],
                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)


def _say(p: subprocess.Popen, word: str) -> None:
    assert p.stdin is not None
    p.stdin.write(word + "\n")
    p.stdin.flush()


def _end(p: subprocess.Popen, urn: str) -> None:
    """Close the conversation: the helper puts everything back and exits."""
    try:
        _, err = p.communicate(timeout=END_S)
    except subprocess.TimeoutExpired:
        err = "still putting them back"
    except (OSError, ValueError) as e:
        err = str(e)
    if (err or "").strip():
        print(f"note: {urn}'s sockets: {' '.join(err.split())[:300]}", file=sys.stderr, flush=True)


def _up_again(urn: str) -> bool:
    """Runtipi starts the app again at the end of its `copying` phase; until then all its containers are stopped."""
    from .cli import _app_container_states
    try:
        return "running" in _app_container_states(urn)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return False


class Watch:
    """Follows Runtipi's job on the app and tells the helper when the copy begins and ends."""

    def __init__(self, rt, urn: str):
        self.rt, self.urn = rt, urn
        self.early = False      # from the job's start: a second try, its images are downloaded already
        self.copied = None      # the job whose copy is over
        self.parked = False

    def step(self, helper) -> None:
        from .cli import JOB_ENDED
        from .runtipi import RuntipiError
        try:
            job = (self.rt.req("GET", f"/app-lifecycle/{self.urn}/job") or {}).get("job")
        except (RuntipiError, OSError, ValueError, AttributeError):
            return              # a busy Runtipi missed one answer: ask again
        job = job if isinstance(job, dict) else {}
        active, phase = bool(job) and job.get("status") not in JOB_ENDED, job.get("phase")
        copying = active and job.get("requestId") != self.copied and \
            (phase in COPY_PHASES or (self.early and phase == "preparing"))
        if self.parked and copying and phase == "copying" and _up_again(self.urn):
            copying = False
        if copying and not self.parked:
            _say(helper, "park")
            self.parked = True
        elif self.parked and not copying:
            _say(helper, "back")
            self.parked, self.copied = False, job.get("requestId")


def _lock(home: Path, urn: str, done: threading.Event):
    """One helper per app: another update's helper must not put back what this one moved. None when `done` first."""
    home.mkdir(parents=True, exist_ok=True)
    f = open(home / f"app-sockets-{urn.replace(':', '-')}.lock", "a")
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except BlockingIOError:
            if done.wait(POLL_S):
                f.close()
                return None


def _run(watch: Watch, home: Path, done: threading.Event) -> None:
    lock = _lock(home, watch.urn, done)
    if lock is None:
        return
    with lock:
        while not done.is_set():
            helper = _start(watch.urn)
            try:
                while helper.poll() is None and not done.wait(POLL_S):
                    watch.step(helper)
            except OSError:
                pass            # the helper went away (Runtipi restarted): a new one puts back what it left
            finally:
                _end(helper, watch.urn)
            watch.parked = False
            done.wait(RETRY_S)


@contextlib.contextmanager
def aside(c, rt, urn: str, backup: bool = True):
    """Around an update on stock Runtipi: keeps the app's sockets out of Runtipi's copy. Yields the Watch, or None
    where nothing needs it (the App Manager fork, an update without a backup). Never fails the update by itself."""
    from . import stock_runtipi
    home = getattr(c, "home", None)
    if not backup or home is None or not stock_runtipi.on(home):
        yield None
        return
    watch, done = Watch(rt, urn), threading.Event()

    def run() -> None:
        try:
            _run(watch, Path(home), done)
        except Exception as e:  # noqa: BLE001 - the update itself says whether the copy worked
            print(f"note: {urn}'s sockets were not kept out of the backup ({str(e)[:160]})", file=sys.stderr)
    t = threading.Thread(target=run, name=f"sockets-{urn}", daemon=True)
    t.start()
    try:
        yield watch
    finally:
        done.set()
        t.join(END_S + RETRY_S)


def copy_failed(message) -> bool:
    """Runtipi could not copy the app's data and kept the installed version: a socket or file came or went under it."""
    text = str(message or "")
    return COPY_FAILED in text and "recovery failed" not in text.lower()
