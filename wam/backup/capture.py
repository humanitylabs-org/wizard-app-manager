"""`wam backup export`: write this whole Wizard into one encrypted `.wizardbackup` file (docs/BACKUP.md).

The file is encrypted as it is written (straight into `<out>.part`, renamed when complete), so nothing readable ever
lands on disk outside the box's own folders. What goes in, in order:

  manifest.json             what is inside (no secrets): source, agents, apps, files totals, the `active` record
  wizard-os/...             the Wizard home, without per-machine identity, regenerated state and agent homes
  agents/<id>/agent.json    each agent; `hermes-backup.zip` from stock `hermes backup`; extra agents also carry
  agents/<id>/folder/...    their small Wizard files (runtime.key, gateway.key, service-state.json, package/)
  apps/<id>/app.json        the app's apps.json row, Runtipi urn/version/status and install form
  apps/<id>/package/...     the exact Runtipi package installed (runtipi/apps/<store>/<id>)
  apps/<id>/data.tar.gz     the app's data (app-data + installed package + user-config, plus the named Docker volumes
                            its compose file declares under volumes/<name>/), archived as root with the app stopped and
                            started again after (appdata.py: Runtipi's own per-app backup loses data on a real box)
  files/...                 the owner's files (Runtipi media/), one opaque tree
  checksums.json            sha256 and size of every entry

Export never changes the box beyond the brief per-app stop and start (Runtipi regenerates app.env and opens up
the app folder's permissions whenever it starts an app); the app archives and agent zips are written to a work
folder and deleted again once they are in the file.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import socket
import stat
import tempfile
import time
import zipfile
from .filesystem import Path
from . import filesystem as datafs

from . import EXT, agents as agentlib, bundle, crypto, fmt, keys as keylib
from .appdata import AppDataError, ArchiveTimeout
from .box import (DEFER_DB_MARK, DEFER_FILE_MARK, DEFER_FILES_MIN, MAIN_AGENT, Agent, Box, HermesError, RuntipiError,
                  SpaceError, _existing_parent, human, log, main_agent_warning, need_space, need_spaces,
                  skip_home_entry)

MARGIN = 256 << 20
INDEX_ENTRY = 400      # bytes a named (not copied) file takes in the streamed run's zip: headers and its home path


class ExportError(RuntimeError):
    pass


def box_name(box: Box) -> str:
    for f in ("settings.json", "launcher.json"):
        try:
            d = json.loads((box.home / f).read_text())
            n = d.get("name") or d.get("box_name") or (d.get("box") or {}).get("name")
            if n:
                return _slug(str(n))
        except (OSError, ValueError, AttributeError):
            pass
    return _slug(socket.gethostname().split(".")[0] or "wizard")


def _slug(s: str) -> str:
    out = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in s.lower()).strip("-")
    return (out or "wizard")[:40]


def default_output(box: Box, folder: Path | None = None) -> Path:
    return Path(folder or Path.cwd()) / f"{box_name(box)}-{time.strftime('%Y%m%d-%H%M%S')}{EXT}"


def schedule_on(box: Box) -> bool:
    try:
        return bool(json.loads((box.home / "backup.json").read_text()).get("enabled"))
    except (OSError, ValueError, AttributeError):
        return False


class _TimedOut(Exception):
    """An app's archive ran out of its stop budget (#1567); the app was started again."""

    def __init__(self, app_id: str, message: str, budget: float) -> None:
        super().__init__(message)
        self.app_id, self.message, self.budget = app_id, message, budget


class _WouldNotRestart(Exception):
    """The app's own images are gone from this box: stopping it for a backup would leave it down."""


def _lookup_ref(ref: str) -> str:
    """The form `docker image inspect` resolves: repo:tag@sha256:… becomes repo@sha256:… (a digest-pulled image
    has no tag, only its digest reference)."""
    if "@" not in ref:
        return ref
    name, digest = ref.split("@", 1)
    head, _, last = name.rpartition("/")
    last = last.split(":", 1)[0]
    return f"{head}/{last}@{digest}" if head else f"{last}@{digest}"


def _missing_images(box: Box, urn: str) -> list[str]:
    """Image refs the app's containers were created from that this box no longer has (e.g. pruned by hand).
    Runtipi recreates containers on start, so a missing one means the app cannot start again."""
    import subprocess
    from .dockercli import docker
    env = box.child_env
    try:
        p = subprocess.run([*docker(env), "ps", "-a", "--filter", f"label=runtipi.appurn={urn}", "--format",
                            "{{.ID}}"], capture_output=True, text=True, timeout=60, env=env, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return []                      # cannot tell: behave as before
    if p.returncode or not p.stdout.split():
        return []
    # `docker ps` prints the image without its digest (repo:tag), and an image pulled as repo:tag@sha256:… carries
    # no tag, so inspecting the ps column reports every digest-pinned app as missing (#291). Ask each container for
    # the exact reference it was created from instead: that is what Runtipi recreates it from.
    try:
        c = subprocess.run([*docker(env), "container", "inspect", "--format", "{{.Config.Image}}", *p.stdout.split()],
                           capture_output=True, text=True, timeout=60, env=env, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return []
    if c.returncode:
        return []
    missing = []
    for ref in sorted(set(c.stdout.split())):
        if ref.startswith("sha256:"):
            continue                   # an image id: the container itself pins it
        try:
            q = subprocess.run([*docker(env), "image", "inspect", "--format", "{{.Id}}", _lookup_ref(ref)],
                               capture_output=True, text=True, timeout=60, env=env, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            continue
        if q.returncode:
            missing.append(ref)
    return missing


# #1567: written instead of apps/<id>/data.tar(.gz) when an app's archive ran out of its stop budget
DATA_MISSING = "data-missing.json"

# #1567: the longest an app may stay stopped for its backup: 2 min per GB of its data, at least 30 min
STOP_BUDGET_PER_GB = 120.0
STOP_BUDGET_FLOOR = 1800.0


def stop_budget(nbytes: int) -> float:
    return max(STOP_BUDGET_FLOOR, STOP_BUDGET_PER_GB * nbytes / 1e9)


def _app_bytes(box: Box, store: str, app_id: str, volumes: list[str]) -> int:
    n = _du(box.runtipi_root / "app-data" / store / app_id) + _du(box.runtipi_root / "user-config" / store / app_id)
    if volumes:
        try:
            n += box.appdata.volume_bytes(volumes)
        except Exception:  # noqa: BLE001 - a size estimate only sets the budget (the floor still holds)
            pass
    return n


def _app_archive(box: Box, urn: str, info: dict, work: Path, volumes: list[str]) -> tuple[Path, dict]:
    """Stop the app through Runtipi, archive its folders and named volumes as root (appdata.AppData), start it again
    if it was running: as soon as its data is read, and at the latest when its stop budget runs out (#1567: the
    archive is then stopped and ArchiveTimeout raised). Returns (archive path, report)."""
    store, app_id = info["store"], info["id"]
    was_running = info.get("status") == "running"
    if was_running:
        gone = _missing_images(box, urn)
        if gone:                       # checked before the manifest too; this catches an image pruned since then
            raise _WouldNotRestart(", ".join(gone))
    out = work / f"app-{app_id}.tar.gz"
    budget = stop_budget(_app_bytes(box, store, app_id, volumes))
    t0 = time.monotonic()
    started = {"done": not was_running, "at": None}

    def start_again() -> None:
        if started["done"]:
            return
        started["done"] = True
        try:
            try:
                box.rt.start(urn)
            except RuntipiError:
                raise
            except BaseException:     # the run is being stopped (time limit, low disk, SIGTERM; each comes once)
                box.rt.start(urn)
                raise
            started["at"] = time.monotonic()
            if box.wait_status(urn, {"running"}, timeout=900) != "running":
                log(f"note: {app_id} did not report running again after its backup")
        except RuntipiError as e:
            log(f"note: could not start {app_id} again after its backup: {e}")
    try:
        if was_running:
            box.rt.stop(urn)
            st = box.wait_status(urn, {"stopped"}, timeout=600)
            if st != "stopped":
                raise ExportError(f"{app_id} did not stop for its backup (status {st})")
        left = budget - (time.monotonic() - t0)
        if left <= 0:
            raise ArchiveTimeout("stopping it took the whole budget")
        rep = box.appdata.archive(store, app_id, out, volumes=volumes, budget=left, on_read=start_again)
    except ArchiveTimeout:
        msg = (f"saving its data took longer than {max(1, round(budget / 60))} min, the most an app may stay "
               "stopped for its backup")
        log(f"warning: app {app_id}: {msg}; starting it again")
        raise _TimedOut(app_id, msg, budget) from None
    except AppDataError as e:
        raise ExportError(f"app {app_id}: {e}") from None
    finally:
        start_again()
    for n in rep.get("notes") or []:
        log(f"note: app {app_id}: {n}")
    return out, rep


def _shared_volume_warnings(app_id: str, vols: list[str], declared: dict[str, list[str]]) -> list[str]:
    """Named volumes go into the first app that declares them: when that app's archive timed out (#1567), the other
    apps declaring them are backed up without them. Say so (the run's warnings, status `warnings`)."""
    out = []
    for other, theirs in sorted(declared.items()):
        shared = [v for v in theirs if v in vols]
        if other != app_id and shared:
            out.append(f"{other}: its volume {', '.join(shared)} is not in this backup (it is shared with {app_id}, "
                       "whose backup ran out of time)")
    for w in out:
        log("warning: " + w)
    return out


def _emit_app_archive(box: Box, bw, app_id: str, urn: str, info: dict, vols: list[str] | None, work: Path,
                      plain: bool, skipped: list[str], timed_out: list[dict] | None = None) -> None:
    """Archive one app (stopped and started again around it), put it into the bundle, delete it. A plain (restic)
    stream gets it decompressed as apps/<id>/data.tar, the file as apps/<id>/data.tar.gz. vols=None: an agent app,
    only its user-config/ (static: no stop). An archive that ran out of its stop budget (#1567) puts
    apps/<id>/data-missing.json in instead (restore: no data for this app) and is added to `timed_out`."""
    if vols is None:
        path = work / f"app-{app_id}.tar.gz"
        try:
            rep = box.appdata.archive(info["store"], app_id, path, volumes=[], parts=("user-config",))
        except AppDataError as e:
            raise ExportError(f"app {app_id}: {e}") from None
    else:
        log(f"app {app_id}: archiving its data")
        try:
            path, rep = _app_archive(box, urn, info, work, vols)
        except _WouldNotRestart as e:
            # the manifest already promised this app's data: fail the backup rather than publish one without it
            raise ExportError(f"app {app_id}: its image {e} went missing during the backup; it was left running "
                              "and the backup was stopped (update or reinstall the app, then back up again)") from None
        except _TimedOut as e:
            # one stuck app never costs the whole backup: the bundle says it holds no data for it, the rest goes on
            reason = f"{app_id}: not backed up this run: {e.message}; it was started again"
            bw.add_json(f"apps/{app_id}/{DATA_MISSING}", {"reason": reason})
            if timed_out is not None:
                timed_out.append({"app": app_id, "minutes": round(e.budget / 60), "reason": reason})
            return
    try:
        if plain:
            bw.add_gunzipped(f"apps/{app_id}/data.tar", path)
        else:
            bw.add_file(f"apps/{app_id}/data.tar.gz", path)
    finally:
        path.unlink(missing_ok=True)
    skipped += [f"{app_id}: {x}" for x in rep["skipped"]]


def _deferred_dbs(a: Agent, infos: list) -> dict[str, tuple[str, str]]:
    """{member: (its path in the agent's runtime, stream name)} for the databases `hermes backup` only named."""
    deferred: dict[str, tuple[str, str]] = {}
    for i in infos:
        if i.comment.startswith(DEFER_DB_MARK) and not i.is_dir():
            src = i.comment[len(DEFER_DB_MARK):].decode("utf-8", "surrogateescape")
            if not src.endswith(".db"):
                raise ExportError(f"agent {a.id}: unexpected database entry {i.filename[:120]}")
            deferred[i.filename] = (src, f"db{len(deferred)}")
    return deferred


def _kept_infos(z: Path, zin: zipfile.ZipFile) -> list:
    drop = agentlib.export_drop(z)
    return [i for i in zin.infolist() if not (drop and drop(i.filename))]


def _check_agent_zip(box: Box, a: Agent, z: Path, work: Path) -> None:
    """Open what `_stream_agent_zip` will read later (the archive, each database) while the manifest can still leave
    this agent out: once its entries are in the stream, a failure costs the whole backup (wizard-backup#7)."""
    with zipfile.ZipFile(z) as zin:
        dbs = _deferred_dbs(a, _kept_infos(z, zin))
    if dbs:
        box.runner.stream_dbs(a, list(dbs.values()), work).close()


def _active_of_named(a: Agent, z: Path) -> dict:
    """What was on in an agent whose `hermes backup` only named its files (#1854): those are empty in the archive, so
    each is read where `_stream_agent_zip` will read it. A file that is there but cannot be read raises: a record that
    silently says nothing was on would leave messaging off and every job paused after a restore."""
    def read(zin: zipfile.ZipFile, rel: str) -> bytes | None:
        i = agentlib.zip_member(zin, rel)
        if i is None or not i.comment.startswith(DEFER_FILE_MARK):
            return zin.read(i) if i else None
        p = _home_file(a, i.comment[len(DEFER_FILE_MARK):].decode("utf-8", "surrogateescape"))
        try:
            if not stat.S_ISREG(datafs.lstat(p).st_mode):
                return None                        # a link: the backup leaves it out too
            with datafs.open(p, "rb") as f:
                return f.read()
        except FileNotFoundError:
            return None                            # deleted since `hermes backup` listed it
    with zipfile.ZipFile(z) as zin:
        return agentlib.active_of_home(lambda rel: read(zin, rel), agentlib.zip_profiles(zin))


def _stream_agent_zip(box: Box, bw, a: Agent, z: Path, work: Path) -> None:
    """Stream one agent's archive into the bundle as a stored zip, without its per-machine entries, built while it
    streams (#771). `hermes backup` only named its files and databases (#960, #1492): each file is read from the
    agent's home and each database straight from the agent's own Hermes Python (one read transaction each, no copy
    on disk) when the stream reaches it. Order: rollback-journal databases first (their writers wait for the read
    lock), then the small files (read soon after their size is taken), the WAL databases, the big files."""
    zin = zipfile.ZipFile(z)
    dbs = None
    try:
        infos = _kept_infos(z, zin)
        deferred = _deferred_dbs(a, infos)
        if deferred:
            log(f"agent {a.id}: reading {len(deferred)} database(s) straight into the backup")
            try:
                dbs = box.runner.stream_dbs(a, list(deferred.values()), work)
            except HermesError as e:
                raise ExportError(f"agent {a.id}: {e}") from None
        entries = []
        for i in infos:
            e = bundle.ZipEntry(i.filename, i.date_time, i.external_attr, i.create_system)
            rank = 1
            if i.comment.startswith(DEFER_FILE_MARK) and not i.is_dir():
                # a file `hermes backup` only named (#960, #1492): read from the agent's home as it streams
                p = _home_file(a, i.comment[len(DEFER_FILE_MARK):].decode("utf-8", "surrogateescape"))
                try:
                    st = datafs.lstat(p)
                except FileNotFoundError:
                    continue                       # deleted since `hermes backup` listed it: nothing to keep
                if not stat.S_ISREG(st.st_mode):
                    bw.skipped.append(f"agents/{a.id}/{i.filename}")
                    continue
                name = f"agents/{a.id}/hermes-backup.zip:{i.filename}"
                e.size, e.open = st.st_size, (lambda p=p, n=st.st_size, name=name: _Exactly(p, n, bw.changed, name))
                rank = 1 if st.st_size < DEFER_FILES_MIN else 3
            elif i.filename in deferred:
                name = deferred[i.filename][1]
                got = dbs.sizes.get(name)
                if got == "gone":
                    continue                       # deleted since `hermes backup` listed it: nothing to keep
                if not isinstance(got, dict):
                    raise ExportError(f"agent {a.id}: no snapshot of {i.filename[:120]}")
                e.size, e.open = int(got["size"]), (lambda name=name: dbs.open(name))
                rank = 2 if got.get("wal") else 0
            elif not i.is_dir():
                e.size, e.open = i.file_size, (lambda i=i: zin.open(i))
            entries.append((rank, e))
        entries.sort(key=lambda x: x[0])           # stable: Hermes' own order within each group
        try:
            bw.add_stored_zip(f"agents/{a.id}/hermes-backup.zip", [e for _r, e in entries])
        except (ValueError, zipfile.BadZipFile, HermesError) as e:
            raise ExportError(f"agent {a.id}: {e}") from None
    finally:
        zin.close()
        if dbs is not None:
            dbs.close()
        z.unlink(missing_ok=True)


def _home_file(a: Agent, src: str) -> Path:
    """The path in the agent's home of a file its `hermes backup` named (the host's own path for the host Hermes,
    /opt/data/... inside the agent's container). Anything outside the home is refused."""
    roots = [str(a.home), str(Path(a.home).absolute().resolve())] + (["/opt/data"] if a.runtime != "host" else [])
    for r in roots:
        if src.startswith(r.rstrip("/") + "/"):
            rel = src[len(r.rstrip("/")) + 1:]
            parts = rel.split("/")
            if rel and not any(x in ("", ".", "..") for x in parts):
                return Path(a.home).joinpath(*parts)
    raise ExportError(f"agent {a.id}: unexpected file entry {src[:120]}")


class _Exactly:
    """Exactly `n` bytes of the file at `p`, read as the zip streams. A file that changed size since it was planned
    is cut or padded with zeros (the zip stays the planned size) and noted, as for the Wizard home's files."""

    def __init__(self, p: Path, n: int, changed: list, name: str) -> None:
        self.left, self.changed, self.name, self.noted = n, changed, name, False
        try:
            st = datafs.lstat(p)
            self.f = datafs.open(p, "rb") if stat.S_ISREG(st.st_mode) else io.BytesIO()
        except FileNotFoundError:
            self.f = io.BytesIO()

    def _note(self) -> None:
        if not self.noted:
            self.noted = True
            self.changed.append(self.name)

    def read(self, k: int = -1) -> bytes:
        if self.left <= 0:
            return b""
        k = self.left if k is None or k < 0 else min(k, self.left)
        b = self.f.read(k)
        if len(b) < k:
            self._note()
            b += bytes(k - len(b))
        self.left -= len(b)
        return b

    def close(self) -> None:
        try:
            if self.f.read(1):
                self._note()
        except OSError:
            pass
        self.f.close()


def _agent_sizes(home: Path) -> dict:
    """One walk of what `hermes backup` reads in an agent home; the folders it skips (__pycache__, .git, ...) are
    never entered, and an entry that cannot be looked at is passed over (an estimate, #960). raw: all of it;
    kept: what the backup keeps of it (no per-machine entries); dbs: its SQLite databases and their WAL files;
    wal: the WAL files alone (a streamed run may spill one agent's into the work folder); index: the zip a streamed
    run writes to the work folder, which names every file and holds none (#1492)."""
    out = dict.fromkeys(("raw", "kept", "dbs", "wal", "index"), 0)
    home = Path(home)
    if not home.is_dir():
        return out
    for dirpath, dirnames, filenames in datafs.walk(home, skip_denied=True):
        dp = Path(dirpath)
        rel_dir = dp.relative_to(home).as_posix()
        rel_of = (lambda n: n) if rel_dir == "." else (lambda n: f"{rel_dir}/{n}")
        dirnames[:] = [d for d in dirnames if not _hermes_skip(rel_of(d), True) and not (dp / d).is_symlink()]
        for fn in filenames:
            rel = rel_of(fn)
            try:
                st = datafs.lstat(dp / fn)
            except (FileNotFoundError, PermissionError):
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            n = st.st_size
            out["raw"] += n
            out["index"] += INDEX_ENTRY + 3 * len(rel.encode("utf-8", "surrogateescape"))
            if not _agent_skip(rel, False):
                out["kept"] += n
            if rel.endswith((".db", ".db-wal")):
                out["dbs"] += n
            if rel.endswith(".db-wal"):
                out["wal"] += n
    return out


def _du(path: Path, skip=None) -> int:
    # a space estimate: a folder that cannot be listed must not abort the backup (the capture itself decides)
    return bundle.tree_size(path, skip, skip_denied=True)["bytes"] if path.is_dir() else 0


def _agent_skip(rel: str, is_dir: bool) -> bool:
    # per-machine entries (cache/, logs/, ...): dropped from the agent zip below. A SQLite -wal file is never archived
    # either, but its pages are: Hermes snapshots each database with the SQLite backup API, so it is counted.
    return agentlib.keep_in_place(rel) and (is_dir or not rel.endswith("-wal"))


# What stock `hermes backup` itself never archives (hermes_cli/backup.py: _EXCLUDED_DIRS anywhere, the code checkout
# at the top, and cache/ but for the media and citation folders). Only to bound the size of the zip it writes before
# the per-machine entries are dropped from it; leaving out less than Hermes does only makes the bound safer.
_HERMES_SKIP_DIRS = {"node_modules", ".venv", "venv", "site-packages", "__pycache__", ".git", "backups",
                     "state-snapshots", "checkpoints", ".cache"}
_HERMES_CACHE_KEPT = {"images", "audio", "videos", "documents", "screenshots", "citations", "generated"}


def _hermes_skip(rel: str, is_dir: bool) -> bool:
    if not is_dir:
        return False
    if rel == "hermes-agent" or rel.rsplit("/", 1)[-1] in _HERMES_SKIP_DIRS:
        return True
    parts = rel.split("/")
    return len(parts) == 2 and parts[0] == "cache" and parts[1] not in _HERMES_CACHE_KEPT


@datafs.with_access
def export(box: Box, out: Path | None = None, *, keys: fmt.Keys | None = None, passphrase: str | None = None,
           include_files: bool = True, key_file: str | None = None, scrypt_n: int = crypto.SCRYPT_N,
           plain_stream=None) -> dict:
    """With `plain_stream` (a writable stream; the scheduled run's pipe into `restic backup --stdin`) the same
    entries go into it as a plain tar, in a dedupe-friendly form: agent archives rewritten with stored members and
    Runtipi's app archives as `apps/<id>/data.tar` (decompressed); restic encrypts it. No file is written."""
    t0 = time.time()
    if plain_stream is not None:
        keys = keys or fmt.Keys()
    elif keys is None:
        keys = fmt.Keys()
        if key_file:
            keylib.parse_secret(Path(key_file).expanduser().read_text(), keys)
        if box.env.get("WIZARD_BACKUP_KEY"):
            keys.recovery.append(crypto.decode_recovery_key(box.env["WIZARD_BACKUP_KEY"]))
        stored = keylib.stored_key(box.home)
        if stored and stored not in keys.recovery:
            keys.recovery.append(stored)
    if passphrase:
        keys.passphrases.append(passphrase)
    if plain_stream is None and not keys.recovery and not keys.passphrases:
        raise ExportError("no backup key on this box: run `wam backup key new` (or give --passphrase)")
    if plain_stream is None:
        out = Path(out) if out else default_output(box)
        if out.is_dir():
            out = default_output(box, out)
        out = out.expanduser().absolute()
        if out.exists():
            raise ExportError(f"{out} already exists")
        out.parent.mkdir(parents=True, exist_ok=True)
    rows = box.registry_rows()
    found = box.installed()
    agents = box.agents(found)
    # an agent's runtime urn is what its restore looks for, so that copy wins over any other (Codex P1 on #827)
    installed, leftover_copies = one_copy_per_app(found, rows, prefer={a.urn for a in agents if a.urn})
    for msg in leftover_copies:
        log("warning: " + msg)
    agent_urns = {a.urn for a in agents if a.urn}
    # a box whose main agent is the host Hermes without alongside.json: never leave it out silently (#885)
    warnings = []
    left_out = box.main_agent_left_out(agents)
    if left_out:
        warnings.append(main_agent_warning(left_out))
        log("warning: " + warnings[-1])
    files_root = box.files_root()
    files_size = bundle.tree_size(files_root, _files_skip) if include_files else {"count": 0, "bytes": 0}
    home_size = bundle.tree_size(box.home, skip_home_entry)
    est = files_size["bytes"] + home_size["bytes"]
    sizes = {a.id: _agent_sizes(a.home) for a in agents}
    app_sizes = _app_sizes(box, installed, agent_urns)
    if plain_stream is not None:
        room = _room(box, agents, sizes, app_sizes)
        if room["host_left_out"]:
            # the host Hermes (alongside) is too big for this disk: back up everything else rather than nothing
            for a in agents:
                if a.runtime == "host":
                    warnings.append(no_room_warning(str(a.home), room["need"], room["free"]))
                    log("warning: " + warnings[-1])
            agents = [a for a in agents if a.runtime != "host"]
    agents_bytes = sum(sizes[a.id]["kept"] for a in agents)       # what the backup keeps of each agent
    # the zip `hermes backup` writes first: one agent's at a time (rewritten and removed before the next agent)
    agents_raw = max((sizes[a.id]["raw"] for a in agents), default=0)
    est += agents_bytes + sum(app_sizes)
    if plain_stream is None:
        # the work folder holds every agent's kept zip, plus, while one is rewritten, the zip `hermes backup` wrote
        # (it also holds per-machine entries such as logs/; only the largest counts, they never coexist), and ONE
        # app archive at a time; the output and the work folder may share a disk, so the needs are added per
        # filesystem
        work_need = agents_bytes + agents_raw + max(app_sizes, default=0) + MARGIN
    else:
        work_need = _stream_need(agents, sizes, app_sizes)
    if plain_stream is None:
        need_spaces(box, [(out.parent, est + MARGIN, "the backup file"), (box.work_dir(), work_need, "the work folder")])
    else:
        need_space(box, box.work_dir(), work_need, "the work folder")
    log(f"about {human(est)} to back up")
    work = Path(tempfile.mkdtemp(prefix="export-", dir=box.work_dir()))

    temps: list[Path] = []
    part = out.with_name(out.name + ".part") if plain_stream is None else None
    try:
        # 1) agents: stock `hermes backup` into the work folder (the manifest needs their active record)
        agent_rows, agent_zips, agents_failed = [], {}, {}
        for a in agents:
            z = work / f"agent-{a.id}.zip"
            log(f"agent {a.id}: hermes backup")
            temps.append(z)
            try:
                # a stream names the databases and files here and reads them when the agent streams (#771, #1492)
                if plain_stream is not None:
                    box.runner.backup(a, z, defer_dbs=True, defer_files=0)   # every file named, none copied
                    _check_agent_zip(box, a, z, work)
                    active = _active_of_named(a, z)
                else:
                    box.runner.backup(a, z)
            except (HermesError, ExportError, PermissionError, zipfile.BadZipFile) as e:
                if plain_stream is None:
                    raise ExportError(f"agent {a.id}: {e}") from None
                # one agent never costs a scheduled run everything else (wizard-backup#7)
                warnings.append(agent_failed_warning(a, e))
                agents_failed[a.urn] = warnings[-1]
                log("warning: " + warnings[-1])
                continue
            # stock Hermes also archives per-machine entries (logs/, bin/, *.lock, ...); the size check counted the
            # agent without them and an import leaves them out, so the backup never carries them. A stream gets
            # every member stored (dedupe-friendly) as it streams, with no rewritten copy on disk (#771).
            if plain_stream is not None:
                agent_zips[a.id] = z
                agent_rows.append({**a.describe(), "bytes": None, "active": active})
                continue
            drop = agentlib.export_drop(z)
            if drop:
                kept = work / f"agent-{a.id}-kept.zip"
                bundle.zip_rewrite(z, kept, drop, stored=False)
                temps.append(kept)
                z.unlink()
                z = kept
            agent_zips[a.id] = z
            agent_rows.append({**a.describe(), "bytes": z.stat().st_size, "active": agentlib.active_from_zip(z)})

        agents = [a for a in agents if a.id in agent_zips]

        # 2) apps: each app's folders and volumes (agent apps carry no data here: their home is the agent above)
        app_rows, app_files, app_skipped, volumes_taken, apps_without_data = [], {}, [], set(), []
        timed_out: list[dict] = []
        declared: dict[str, list[str]] = {}     # every named volume each app declares (one archive takes a shared one)
        for urn in sorted(installed):
            info = installed[urn]
            app_id, store = info["id"], info["store"]
            row = rows.get(app_id) if (rows.get(app_id) or {}).get("urn", urn) == urn else None
            pkg = box.app_package(store, app_id)
            is_agent = urn in agent_urns or box.is_agent_app(app_id, row)
            rec = {"id": app_id, "urn": urn, "store": store, "name": (row or {}).get("name") or app_id,
                   "type": (row or {}).get("type"), "version": (row or {}).get("version"),
                   "commit": (row or {}).get("commit"), "repo": (row or {}).get("repo"),
                   "tipi_version": info.get("version"), "status": info.get("status"),
                   "provides": (row or {}).get("provides") or [], "package": pkg.is_dir(),
                   "data": "agent" if is_agent else "archive"}
            if urn in agents_failed:       # a restore never presents this agent's app as restored
                rec["data"], rec["data_missing"] = "missing", agents_failed[urn]
            try:
                full = box.rt.app(urn) or {}
            except RuntipiError:
                full = {}
            form = ((full.get("app") or {}).get("config")) or {}
            uc_dir = box.runtipi_root / "user-config" / store / app_id
            if is_agent and uc_dir.is_dir() and any(uc_dir.iterdir()):
                # an agent app's home travels as the agent; its user-config/ (compose override: the home mount)
                # travels as a small archive, put in place before Runtipi installs the app on the new box
                rec["user_config"] = True
                app_files[app_id] = (urn, info, None)
            gone = _missing_images(box, urn) if not is_agent and info.get("status") == "running" else []
            if gone:
                # Runtipi could not start it again after a stop (Messenger, Oct 2026): leave it running, and say in
                # the manifest that this backup holds no data for it, so a restore never treats it as restored data
                reason = (f"{app_id}: not backed up this run and left running: its image {', '.join(gone)} is missing "
                          "on this box, so it could not start again after a stop (update or reinstall the app)")
                log("warning: " + reason)
                rec["data"] = "missing"
                rec["data_missing"] = reason
                apps_without_data.append(reason)
            elif not is_agent:
                # each app is archived just in time, while the file reaches it, and deleted right after: at most one
                # app archive is on disk at a time. Its named volumes are known now (the manifest comes first).
                declared[app_id] = box.appdata.volumes(store, app_id)
                vols = [v for v in declared[app_id] if v not in volumes_taken]
                volumes_taken.update(vols)
                rec["bytes"] = None
                rec["volumes"] = vols
                app_files[app_id] = (urn, info, vols)
            app_rows.append(rec)
            rec["_form"] = form
            rec["_row"] = row

        manifest = {
            "format": 1, "created_at": int(t0), "name": box_name(box), "source": box.source(),
            "agents": [{k: v for k, v in r.items() if k != "active"} for r in agent_rows],
            "apps": [{k: v for k, v in r.items() if not k.startswith("_")} for r in app_rows],
            "files": {"included": include_files, "count": files_size["count"], "bytes": files_size["bytes"]},
            "wizard_os": home_size,
            "active": {"agents": {r["id"]: r["active"] for r in agent_rows}, "schedule": schedule_on(box)},
            "estimate_bytes": est,
            **({"warnings": warnings} if warnings else {}),
        }

        # 3) the file: encrypted straight into <out>.part
        if plain_stream is None:
            fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with (os.fdopen(fd, "wb") if plain_stream is None else contextlib.nullcontext(plain_stream)) as raw:
            w = fmt.Writer(raw, keys, scrypt_n=scrypt_n) if plain_stream is None else None
            bw = bundle.BundleWriter(w if w is not None else raw)
            bw.add_json(bundle.MANIFEST, manifest)
            log("wizard home")
            bw.add_dir("wizard-os")
            bw.add_tree("wizard-os", box.home, skip_home_entry)
            for a in agents:
                bw.add_dir(f"agents/{a.id}")
                if a.folder and (a.folder / "agent.json").is_file():
                    bw.add_file(f"agents/{a.id}/agent.json", a.folder / "agent.json")
                else:
                    bw.add_json(f"agents/{a.id}/agent.json", {"schema": 1, "id": a.id, "main": a.main,
                                                               "runtime": {"kind": a.runtime, "app_id": (a.urn or ":").split(":")[0] or None}})
                if plain_stream is not None:
                    _stream_agent_zip(box, bw, a, agent_zips[a.id], work)
                else:
                    bw.add_file(f"agents/{a.id}/hermes-backup.zip", agent_zips[a.id])
                if a.folder:
                    bw.add_dir(f"agents/{a.id}/folder")
                    bw.add_tree(f"agents/{a.id}/folder", a.folder,
                                lambda rel, d: rel.split("/")[0] in ("home", "upload-staging", "agent.json"))
            shared = agentlib.root_files(box.agents_root())
            if shared:
                # the Agent Service's files beside the agent folders: agent-data grants, the main agent's app
                # choices, the apps already offered to agents
                bw.add_dir("agents-root")
                for n in shared:
                    bw.add_file(f"agents-root/{n}", box.agents_root() / n)
            for rec in app_rows:
                app_id = rec["id"]
                bw.add_dir(f"apps/{app_id}")
                bw.add_json(f"apps/{app_id}/app.json", {"urn": rec["urn"], "store": rec["store"],
                                                         "row": rec["_row"], "form": rec["_form"],
                                                         "tipi_version": rec["tipi_version"], "status": rec["status"],
                                                         "data": rec["data"]})
                pkg = box.app_package(rec["store"], app_id)
                if pkg.is_dir():
                    bw.add_dir(f"apps/{app_id}/package")
                    bw.add_tree(f"apps/{app_id}/package", pkg)
                if app_id in app_files:
                    lost = len(timed_out)
                    _emit_app_archive(box, bw, app_id, *app_files[app_id], work, plain_stream is not None,
                                      app_skipped, timed_out)
                    if len(timed_out) > lost:
                        warnings += _shared_volume_warnings(app_id, app_files[app_id][2] or [], declared)
            if include_files and files_root.is_dir():
                log(f"files: {files_size['count']} files, {human(files_size['bytes'])}")
                bw.add_dir("files")
                bw.add_tree("files", files_root, _files_skip, progress=log)
            sums = bw.finish()
            if w is not None:
                w.close()
                raw.flush()
                os.fsync(raw.fileno())
            else:
                raw.flush()
        if plain_stream is None:
            os.replace(part, out)
    except BaseException:
        if part is not None:
            part.unlink(missing_ok=True)
        raise
    finally:
        for p in temps:
            p.unlink(missing_ok=True)
        shutil.rmtree(work, ignore_errors=True)
        try:   # the work folder's parent, when this run made it and left nothing else in it
            box.work_dir().rmdir()
        except OSError:
            pass
    size = out.stat().st_size if plain_stream is None else sums["bytes"]
    res = {"ok": True, "file": str(out) if plain_stream is None else None, "bytes": size, "size": human(size),
           "seconds": round(time.time() - t0, 1),
           "key_ids": w.key_ids if w is not None else [], "slots": w.slot_kinds if w is not None else [],
           "entries": sums["count"], "content_bytes": sums["bytes"],
           "agents": [a["id"] for a in manifest["agents"]], "apps": [a["id"] for a in manifest["apps"]],
           "files": manifest["files"], "changed_while_reading": bw.changed[:20], "skipped_links": bw.skipped[:20],
           "skipped_in_apps": app_skipped[:50], "skipped_in_apps_count": len(app_skipped),
           "apps_without_data": apps_without_data + [t["reason"] for t in timed_out],
           "archive_timeouts": timed_out, "skipped_app_copies": leftover_copies, "warnings": warnings}
    if bw.changed:
        log(f"note: {len(bw.changed)} files changed while being read (their new size was cut/padded)")
    if bw.skipped:
        log(f"note: {len(bw.skipped)} links were left out (a backup holds no links outside app data): "
            + ", ".join(bw.skipped[:5]))
    if app_skipped:
        log(f"note: {len(app_skipped)} entries in app data were left out (sockets, devices, links leaving their "
            "folder): " + ", ".join(app_skipped[:5]))
    return res


def _app_sizes(box: Box, installed: dict, agent_urns: set) -> list[int]:
    return [_du(box.runtipi_root / "app-data" / info["store"] / info["id"])
            + _du(box.runtipi_root / "user-config" / info["store"] / info["id"])
            for urn, info in installed.items() if urn not in agent_urns]


def _stream_need(agents: list[Agent], sizes: dict, app_sizes: list[int]) -> int:
    """Work folder a streamed run needs (#771, #960, #1492): every agent's zip that names its files, then, one agent
    at a time, at most its WAL files (frames past what the stream helper keeps in memory; the databases and files
    themselves are read straight into the stream); the app archives come after, one at a time."""
    return (sum(sizes[a.id]["index"] for a in agents)
            + max(max((sizes[a.id]["wal"] for a in agents), default=0), max(app_sizes, default=0)) + MARGIN)


def _room(box: Box, agents: list[Agent], sizes: dict, app_sizes: list[int]) -> dict:
    p = _existing_parent(box.work_dir())
    free = box.disk_free(p)
    need = _stream_need(agents, sizes, app_sizes)
    others = [a for a in agents if a.runtime != "host"]
    host = len(others) < len(agents)
    return {"need": need, "free": free, "path": str(p), "fits": need <= free,
            "host_left_out": host and need > free and _stream_need(others, sizes, app_sizes) <= free}


@datafs.with_access
def stream_room(box: Box, host_home: Path | None = None) -> dict:
    """The scheduled backup's work-space estimate for this box as it is now, the same one a streamed run makes
    first (`wam alongside` shows it before the host Hermes joins the backup, #960). `host_home`: count that host
    Hermes in as the main agent, as alongside mode would (Resources' Include it asks before it turns it on)."""
    rows = box.registry_rows()
    found = box.installed()
    agents = box.agents(found)
    if host_home is not None and not any(a.runtime == "host" for a in agents):
        agents = [Agent(MAIN_AGENT, True, Path(host_home), "host"), *(a for a in agents if not a.main)]
    installed, _ = one_copy_per_app(found, rows, prefer={a.urn for a in agents if a.urn})
    sizes = {a.id: _agent_sizes(a.home) for a in agents}
    return _room(box, agents, sizes, _app_sizes(box, installed, {a.urn for a in agents if a.urn}))


MAIN_AGENT_NO_ROOM = "main agent not in this backup (not enough disk): "
MAIN_AGENT_FAILED = "main agent not in this backup (it could not be saved): "


def agent_failed_warning(a: Agent, e: Exception) -> str:
    """The warning a streamed backup carries when one agent could not be exported (wizard-backup#7)."""
    why = " ".join(str(e).split())[:200]
    if a.main:
        return f"{MAIN_AGENT_FAILED}{a.home}: {why}"
    name = (a.meta or {}).get("label") or a.id
    return f"agent {name} ({a.id}) not in this backup: it could not be saved; the rest of the backup went on. {why}"


def no_room_warning(path: str, need: int, free: int) -> str:
    """The warning a streamed backup carries when it left the host Hermes out for lack of work space (#960)."""
    return (f"{MAIN_AGENT_NO_ROOM}{path} needs about {human(need)} of free disk for the backup's work folder and "
            f"{human(free)} is free, so this backup leaves it out and keeps everything else. Free up disk space "
            "and the next backup includes it again")


def one_copy_per_app(installed: dict[str, dict], rows: dict[str, dict],
                     prefer: set[str] | frozenset = frozenset()) -> tuple[dict[str, dict], list[str]]:
    """A backup holds one copy of each app id (`apps/<id>/`). When Runtipi lists the same id under two stores (a
    leftover copy from an old store after the app's store or repo moved, #826), keep the one an agent runs in
    (`prefer`), else the one the Wizard registry (apps.json) names, else the running one, else the first by urn; the others are left out with a warning instead
    of failing the whole run on a duplicate bundle entry."""
    by_id: dict[str, list[str]] = {}
    for urn in sorted(installed):
        by_id.setdefault(installed[urn]["id"], []).append(urn)
    keep, skipped = {}, []
    for app_id, urns in by_id.items():
        pick = urns[0]
        if len(urns) > 1:
            named = (rows.get(app_id) or {}).get("urn")
            running = [u for u in urns if installed[u].get("status") == "running"]
            agent = [u for u in urns if u in prefer]
            pick = agent[0] if agent else named if named in urns else (running[0] if running else urns[0])
            for u in urns:
                if u != pick:
                    skipped.append(f"{app_id}: left out the copy in store {installed[u]['store']} ({u}); "
                                   f"backed up the installed one, {pick}. Uninstall or remove the leftover copy "
                                   "if you no longer need it")
        keep[pick] = installed[pick]
    return keep, skipped


def _files_skip(rel: str, is_dir: bool) -> bool:
    return rel.split("/", 1)[0] == ".wizard-restore"


__all__ = ["export", "ExportError", "SpaceError", "default_output", "Agent", "MAIN_AGENT"]
