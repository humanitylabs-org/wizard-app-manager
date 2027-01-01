"""This box, as the backup engine sees it: paths, mode, apps, agents, stock Hermes, free space and tree digests.

Everything that touches the outside world goes through a `Box`, so tests swap in a fake Runtipi client, fake
`docker`/`hermes` executables on PATH, a fake `systemctl` and a fake free-space probe, and point HOME,
WIZARD_OS_HOME, RUNTIPI_ROOT and HERMES_HOME at a temp folder.

Agents (wizard-os spec/AGENTS.md):
- the main agent `hermes` is the Runtipi app `hermes-agent` (home: runtipi/app-data/wizardapps/hermes-agent/data, at
  /opt/data in its container) on a full install, or the host's own Hermes in alongside mode (alongside.json);
- extra agents live in <wizard home>/agents/<id>/ (agent.json schema 1, home/ bind-mounted at /opt/data) and run as
  the Runtipi app `agent-<id>`.
Their homes are only ever read and written with stock `hermes backup` and `hermes import --force`, run from the
agent's own container image with the home bind-mounted (container agents) or from the host `hermes` with HERMES_HOME
(the alongside host agent). Stock Hermes is never modified.
"""
from __future__ import annotations
from .dockercli import docker

import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from .filesystem import Path
from . import filesystem as datafs

from .. import alongside, registry
from ..runtipi import Runtipi, RuntipiError, read_env

STORE = "wizardapps"
MAIN_AGENT = "hermes"
MAIN_APP = "hermes-agent"
AGENT_SERVICE_APP = "wizard-agent-service"
AGENT_ID = re.compile(r"^[a-z][a-z0-9-]{0,30}$")
APP_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
RESTORE_DIR = ".wizard-restore"

# Wizard home entries that never travel and are never replaced by an import:
# per-machine identity and wiring (this box's tokens, operator login, runtime helper, mode and links to its own
# Hermes, its App Manager config and GitHub login), regenerated state, and the backup engine's own working state.
PER_MACHINE = {"api-token", "mcp-token", "runtipi-operator.json", "agent-runtime", "alongside.json",
               "alongside-off.json", "alongside-host.json", "linked.json",
               # Runtipi's own CLI key here; `wam serve` writes it again within a minute, also in the middle of an import
               "runtipi-cli-key",
               # how full this box's own disk is, written every few minutes (disk_space.py)
               "disk-space.json", "disk-space-state.json", "disk-space.lock",
               # the drive in this box's own USB port and what was copied to it (external_drive.py)
               "external-drive.json", "external-drive-job.json", "external-drive-copies", "external-drive.lock",
               # the phones on this box's own tailnet, written by `wam serve` (tailnet_phones.py)
               "tailnet-phones.json",
               # the owner's time zone for apps and scripts, written again by `wam serve` (owner_clock.py)
               "owner-clock.json",
               "app-manager.json", "github-token", "github-login", "host-dashboard.env",
               # this box's own install: the Wizard Builder release the agents mount, the wam shim, and the record of
               # which Wizard release/pins were installed here (a restore must not replace them with another box's)
               "builder", "bin", "release.json", "release-pins.json", "install-outcome.json",
               # the agent's ssh key for a terminal on this box (Wizard for Mac), authorised only here
               "agent-ssh"}
# Four users (opt-in, only with the root-owned layout file): the private copy of this box's Runtipi CLI key
# (runtipi_key.py) is per machine too: re-read from the runtipi container, and rewritten by the running wam API while
# a restore is under way ("refusing to overwrite"). Other boxes capture it as before.
from ..agent_user import four_users_box as _four_users_box   # noqa: E402
if _four_users_box():
    PER_MACHINE = PER_MACHINE | {"runtipi-cli-key"}
REGENERATED = {"apps.json", "skills", "system-skills", "cache", "dev", "staged-apps"}
ENGINE = {"restores", "backup-work", "backup-status.json", "backup.lock", "agents"}
NEVER_CAPTURE = PER_MACHINE | REGENERATED | ENGINE


def skip_home_entry(rel: str, is_dir: bool) -> bool:
    """Capture rule for the Wizard home (relative paths). `agents/` is captured per agent."""
    top = rel.split("/", 1)[0]
    if top in NEVER_CAPTURE:
        return True
    name = rel.rsplit("/", 1)[-1]
    return ".bak" in name or name.endswith((".tmp", ".lock", ".pid")) or ".tmp-" in name


@dataclass
class Agent:
    id: str
    main: bool
    home: Path
    runtime: str                     # "container" | "host"
    urn: str | None = None           # the Runtipi app for a container agent
    folder: Path | None = None       # extra agents: <wizard home>/agents/<id>
    meta: dict = field(default_factory=dict)

    def __post_init__(self):
        self.home = Path(self.home)
        if self.folder is not None:
            self.folder = Path(self.folder)

    def describe(self) -> dict:
        return {"id": self.id, "main": self.main, "runtime": self.runtime, "app": (self.urn or "").split(":")[0] or None,
                "label": self.meta.get("label") or ("Main agent" if self.main else self.id)}


def log(msg: str) -> None:
    print(f"wam backup: {msg}", file=sys.stderr, flush=True)


# Secrets the engine itself reads from its environment (keys.py, capture.py, schedule.py). They stay in Box.env for
# the engine and are removed from every child process environment (docker, hermes, restic builds its own).
ENGINE_SECRET_ENV = ("WIZARD_BACKUP_KEY", "WIZARD_BACKUP_PASSPHRASE")
ENGINE_SECRET_PREFIXES = ("WIZARD_S3_",)


def child_env(env: dict) -> dict:
    """`env` without the backup engine's own secrets: for subprocesses (hermes import, gateway start, docker)."""
    return {k: v for k, v in env.items() if k not in ENGINE_SECRET_ENV and not k.startswith(ENGINE_SECRET_PREFIXES)}


def is_test_env(env=os.environ) -> bool:
    return bool(env.get("PYTEST_CURRENT_TEST") or env.get("WAM_BACKUP_TEST"))


class Box:
    def __init__(self, home: Path | None = None, runtipi_root: Path | None = None, *, rt=None, env=None,
                 runner=None, systemctl=None, disk_free=None, after_restore=None, sleep=None) -> None:
        self.env = dict(os.environ if env is None else env)
        self.home = Path(home or self.env.get("WIZARD_OS_HOME") or Path.home() / ".wizard-os").expanduser()
        cfg = {}
        try:
            cfg = json.loads((self.home / "app-manager.json").read_text())
        except (OSError, ValueError):
            pass
        self.runtipi_root = Path(runtipi_root or self.env.get("RUNTIPI_ROOT") or cfg.get("runtipi_root")
                                 or Path.home() / "runtipi").expanduser()
        self._rt = rt
        self._runner = runner
        self._appdata = None
        self.systemctl = systemctl
        self.disk_free = disk_free or (lambda p: shutil.disk_usage(p).free)
        self.after_restore = after_restore
        self.sleep = sleep or time.sleep

    @property
    def child_env(self) -> dict:
        """The environment for child processes: Box.env without WIZARD_BACKUP_KEY/PASSPHRASE or WIZARD_S3_*."""
        return child_env(self.env)

    # ------------------------------------------------------------ Runtipi
    @property
    def rt(self) -> Runtipi:
        if self._rt is None:
            rt = Runtipi.from_install(self.runtipi_root)
            rt.ensure_operator(self.home / "runtipi-operator.json")
            self._rt = rt
        return self._rt

    @property
    def runner(self) -> "HermesRunner":
        if self._runner is None:
            self._runner = HermesRunner(self)
        return self._runner

    def installed(self) -> dict[str, dict]:
        """urn -> {urn, id, store, status, version (Runtipi tipi_version)} for every installed app (every store)."""
        out = {}
        for row in self.rt.installed():
            info, app = row.get("info") or {}, row.get("app") or {}
            urn = info.get("urn") or ""
            if ":" not in urn:
                continue
            app_id, store = urn.split(":", 1)
            out[urn] = {"urn": urn, "id": app_id, "store": store, "status": app.get("status"),
                        "version": app.get("version")}
        return out

    def app_status(self, urn: str) -> str:
        try:
            return ((self.rt.app(urn) or {}).get("app") or {}).get("status") or "missing"
        except RuntipiError:
            return "missing"

    def wait_status(self, urn: str, want: set[str], timeout: float = 900, not_in: set[str] | None = None) -> str:
        deadline = time.monotonic() + timeout
        st = "unknown"
        while True:
            st = self.app_status(urn)
            if (st in want) if not not_in else (st not in not_in):
                return st
            if time.monotonic() > deadline:
                return st
            self.sleep(2)

    # ------------------------------------------------------------ paths and facts
    def mode(self) -> str:
        return "alongside" if alongside.load(self.home) else "full"

    def files_root(self) -> Path:
        """The owner's files: Runtipi's media/ folder (the Files app and agents see it); one opaque tree."""
        if self.env.get("WIZARD_FILES_ROOT"):
            return Path(self.env["WIZARD_FILES_ROOT"]).expanduser()
        envf = self.runtipi_root / ".env"
        try:
            mp = (read_env(envf).get("RUNTIPI_MEDIA_PATH") or "").strip() if envf.is_file() else ""
        except OSError:
            mp = ""
        if mp and mp.startswith("/"):
            return Path(mp) / "media"
        return self.runtipi_root / "media"

    @datafs.with_access
    def agents_root(self) -> Path:
        """Where extra agents' folders live: the Agent Service keeps them in its own app data (its /state volume:
        app-data/<store>/wizard-agent-service/data/wizard-os/agents, or the same path under the pre-split bundle).
        Older layouts used the Wizard home or a shared app-data/wizard-os. The first that exists wins; on a box
        with none yet, use the provider whose data folder exists."""
        from ..slots import BUNDLE_FILLS
        service = self.runtipi_root / "app-data" / STORE / AGENT_SERVICE_APP / "data" / "wizard-os" / "agents"
        bundled = [self.runtipi_root / "app-data" / STORE / app / "data" / "wizard-os" / "agents"
                   for app, fills in BUNDLE_FILLS.items() if "agent-service" in fills]
        providers = [service, *bundled]
        own = self.home / "agents"
        stock = self.runtipi_root / "app-data" / "wizard-os" / "agents"
        for p in (*providers, own, stock):
            if p.is_dir():
                return p
        return next((p for p in providers if p.parent.parent.is_dir()), own)

    @property
    def appdata(self):
        if self._appdata is None:
            from .appdata import AppData
            self._appdata = AppData(self)
        return self._appdata

    def operation(self):
        return datafs.operation(self)

    def work_dir(self) -> Path:
        d = Path(self.env.get("WAM_BACKUP_WORK") or self.home / "backup-work")
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        return d

    def versions(self) -> dict:
        out = {"wam": _git_head(Path(__file__).resolve().parents[2])}
        try:
            out["runtipi"] = (self.runtipi_root / "VERSION").read_text().strip()[:40]
        except OSError:
            out["runtipi"] = None
        return out

    def source(self) -> dict:
        return {"arch": platform.machine(), "os": platform.system().lower(), "mode": self.mode(),
                "versions": self.versions(),
                # where this box keeps things: an import rewrites them in carried compose overrides (user-config/)
                "paths": {"agents_root": str(self.agents_root()), "runtipi_root": str(self.runtipi_root),
                          "wizard_home": str(self.home), "home": str(self.home.parent)}}

    def registry_rows(self) -> dict[str, dict]:
        try:
            reg = json.loads((self.home / "apps.json").read_text())
            return {a["id"]: a for a in reg.get("apps", []) if isinstance(a, dict) and a.get("id")}
        except (OSError, ValueError, KeyError):
            return {}

    def app_package(self, store: str, app_id: str) -> Path:
        return self.runtipi_root / "apps" / store / app_id

    def store_package(self, store: str, app_id: str) -> Path:
        return self.runtipi_root / "repos" / store / "apps" / app_id

    def is_agent_app(self, app_id: str, row: dict | None = None) -> bool:
        row = row or {}
        return app_id == MAIN_APP or app_id.startswith("agent-") or row.get("type") == "agent" \
            or "agent" in (row.get("provides") or [])

    def wiring_apps(self) -> set[str]:
        """Apps whose user-config is this box's wiring (alongside overrides for the shell, Agent Service, bundle)."""
        from .. import slots
        out = {alongside.LEGACY_BUNDLE}
        for s, d in slots.load_defaults().items():
            if s in (alongside.SHELL_SLOT, alongside.SERVICE_SLOT, alongside.AGENT_SLOT):
                if d.get("app"):
                    out.add(d["app"])
        for app_id, row in self.registry_rows().items():
            if set(row.get("provides") or []) & {"shell", "agent-service", "agent"}:
                out.add(app_id)
        return out

    # ------------------------------------------------------------ agents
    @datafs.with_access
    def agents(self, installed: dict[str, dict] | None = None) -> list[Agent]:
        out: list[Agent] = []
        st = alongside.load(self.home)
        if st and (st.get("agent") or {}).get("hermes_home"):
            out.append(Agent(MAIN_AGENT, True, Path(st["agent"]["hermes_home"]), "host"))
        else:
            urn = f"{MAIN_APP}:{STORE}"
            if installed is None or urn in installed:
                home = self.runtipi_root / "app-data" / STORE / MAIN_APP / "data"
                # Four users (opt-in): the app's data folder is a symlink to the agent account's own home. The
                # no-follow backup helper refuses to walk through it (ENOTDIR on .../data), so use the real folder.
                try:
                    if _four_users_box() and home.is_symlink():
                        home = home.resolve(strict=True)
                except OSError:
                    pass
                if installed is not None or home.is_dir():
                    out.append(Agent(MAIN_AGENT, True, home, "container", urn))
        root = self.agents_root()
        if root.is_dir():
            for d in sorted(root.iterdir()):
                meta = read_agent_json(d)
                if not meta or meta["id"] == MAIN_AGENT:
                    continue
                rtm = meta.get("runtime") or {}
                if rtm.get("kind", "container") != "container":
                    continue
                app_id = rtm.get("app_id") or f"agent-{meta['id']}"
                out.append(Agent(meta["id"], False, d / "home", "container", f"{app_id}:{STORE}", d, meta))
        return out

    def main_agent(self) -> Agent | None:
        for a in self.agents():
            if a.main:
                return a
        return None

    def main_agent_left_out(self, agents: list[Agent]) -> str | None:
        """The host Hermes home a backup of `agents` leaves out although it is this box's main agent (#885): no
        main agent among them (no `hermes-agent` app, no alongside.json) while the host has a Hermes home. A box
        that predates alongside mode runs its Wizard on the host Hermes that way, and its backup must say so."""
        if any(a.main for a in agents) or alongside.load(self.home):
            return None
        return host_main_agent_home(self.env)


MAIN_AGENT_LEFT_OUT = "main agent not in backup: "


def host_main_agent_home(env) -> str | None:
    """The host's own Hermes home (HERMES_HOME, else ~/.hermes) when it holds a Hermes (config.yaml), else None."""
    home = Path(env.get("HERMES_HOME") or Path(env.get("HOME") or Path.home()) / ".hermes").expanduser()
    try:
        return str(home) if (home / "config.yaml").is_file() else None
    except OSError:
        return None


def main_agent_warning(path: str) -> str:
    """The one warning a backup without the main agent carries (status, Backup app, `wam doctor`)."""
    return (f"{MAIN_AGENT_LEFT_OUT}{path} (this box's main agent is the host Hermes there, but no alongside.json "
            "selects it, so backups leave it out; `wam alongside` makes it the box's main agent and the next "
            "backup includes it)")


def read_agent_json(d: Path) -> dict | None:
    try:
        meta = json.loads((d / "agent.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict) or meta.get("schema") != 1 or not AGENT_ID.match(str(meta.get("id", ""))) \
            or meta["id"] != d.name:
        return None
    return meta


def _git_head(repo: Path) -> str | None:
    try:
        head = (repo / ".git" / "HEAD").read_text().strip() if (repo / ".git").is_dir() else None
        if head and head.startswith("ref: "):
            ref = repo / ".git" / head[5:]
            if ref.is_file():
                return ref.read_text().strip()
            packed = repo / ".git" / "packed-refs"
            for line in packed.read_text().splitlines() if packed.is_file() else []:
                if line.endswith(" " + head[5:]):
                    return line.split()[0]
            return None
        return head
    except OSError:
        return None


# ---------------------------------------------------------------- stock Hermes

class HermesError(RuntimeError):
    pass



# Two stock `hermes backup` behaviours make a busy, long-lived agent's backup fail every time (seen on a 10 GB
# state.db with the gateway chatting): the SQLite copy runs in 256-page steps with a 0.1 s sleep and restarts from
# the start whenever another connection writes, so it never finishes; and a file deleted between the scan and the
# archive (a rotated log or cron output) marks the whole backup incomplete. Hermes stays stock: this runs it with
# those two functions replaced for the one run. Its own excludes, file list, zip format and import are unchanged.
HERMES_BACKUP_PATCH = r"""
import os as _o, sqlite3 as _sq, sys as _s
from pathlib import Path as _P
_hb = None
try:
    import hermes_cli.backup as _hb
    try:                                   # newer Hermes moved the copy into its own module; v2026.9.24 has it inline
        import hermes_cli.backup_sqlite as _hbs
    except ImportError:
        _hbs = None

    def _one_step_copy(src, dst, *, timeout_seconds=10.0):
        s = d = None
        try:
            fd = _o.open(dst, _o.O_WRONLY | _o.O_CREAT | getattr(_o, "O_NOFOLLOW", 0), 0o600)
            _o.fchmod(fd, 0o600)
            _o.close(fd)
            s = _sq.connect(_P(src).resolve().as_uri() + "?mode=ro", uri=True, timeout=max(timeout_seconds, 60.0))
            d = _sq.connect(str(dst))
            s.backup(d, pages=-1)          # one read transaction: WAL writers carry on, nothing restarts
            return True
        except Exception as e:
            print("wam: SQLite snapshot of %s failed: %s" % (src, e), file=_s.stderr)
            if d is not None:
                d.close()
                d = None
            _P(dst).unlink(missing_ok=True)
            return False
        finally:
            for c in (d, s):
                if c is not None:
                    c.close()

    _orig_entries = _hb._write_zip_entries

    # The zip `hermes backup` writes, but a plain file of at least `least` bytes goes in as an empty member whose
    # comment names it (#960): wam reads it straight into the restic stream when the agent's turn comes, so the
    # agent's big files are never staged in the work folder. Everything else passes through.
    class _DeferFiles:
        def __init__(self, zf, least):
            self._zf, self._least = zf, least

        def __getattr__(self, name):
            return getattr(self._zf, name)

        def write(self, filename, arcname=None, *a, **k):
            import stat as _st, zipfile as _zf
            st = _o.stat(filename)
            if a or k or not _st.S_ISREG(st.st_mode) or st.st_size < self._least or str(filename).endswith(".db"):
                return self._zf.write(filename, arcname, *a, **k)
            _o.close(_o.open(filename, _o.O_RDONLY))      # unreadable: fails here, as the stock write would
            info = _zf.ZipInfo.from_file(filename, arcname)
            info.comment = ("wam-defer-file:" + str(_P(filename).absolute())).encode("utf-8", "surrogateescape")
            self._zf.writestr(info, b"")

    def _entries(zf, *a, on_error=None, **k):
        def _err(rel, exc):
            if isinstance(exc, FileNotFoundError):
                return                     # deleted after the scan: there is nothing left to save
            if on_error:
                on_error(rel, exc)
        least = _o.environ.get("WAM_BACKUP_DEFER_FILES", "")
        if least.isdigit() and _o.environ.get("WAM_BACKUP_DEFER_DBS") == "1":
            zf = _DeferFiles(zf, int(least))
        return _orig_entries(zf, *a, on_error=_err, **k)

    if callable(getattr(_hb, "_safe_copy_db", None)) and callable(_orig_entries):
        _hb._safe_copy_db = _one_step_copy
        if _hbs is not None and callable(getattr(_hbs, "_safe_copy_db", None)):
            _hbs._safe_copy_db = _one_step_copy
        _hb._write_zip_entries = _entries
        # A scheduled run streams the agent into restic (#771): each SQLite database goes into the zip as an empty
        # member that names it, and wam snapshots it just before it streams the agent, so no copy of a big
        # state.db sits in the work folder beside the zip.
        if _o.environ.get("WAM_BACKUP_DEFER_DBS") == "1" and callable(getattr(_hb, "_zip_sqlite_snapshot", None)):
            import zipfile as _zf, time as _t

            def _defer_db(zf, abs_path, rel_path, out_path):
                info = _zf.ZipInfo(str(rel_path), _t.localtime()[:6])
                info.external_attr = 0o100600 << 16
                info.comment = ("wam-defer-db:" + str(_P(abs_path).absolute())).encode("utf-8", "surrogateescape")
                zf.writestr(info, b"")
                return 0
            _hb._zip_sqlite_snapshot = _defer_db
except Exception as _e:                    # a Hermes without these names: run it stock
    print("wam: hermes backup runs stock (%s)" % _e, file=_s.stderr)
# The other half of the deferred run (#771, #1492): with WAM_BACKUP_STREAM_DBS=[[src, name], ...] this run reads
# the databases a deferred backup named straight into wam's stream, with no copy on disk, and exits before Hermes'
# own main. Each database gets one read transaction, opened now and held until its pages are sent, so its size is
# known before the zip starts and its pages are those of one commit. Rollback-journal mode: the shared lock keeps
# the file as it was. WAL mode: the committed WAL frames are read now (checksums checked; past
# WAM_BACKUP_STREAM_MEM bytes they go to an unlinked file in WAM_BACKUP_STREAM_DIR) and every other page comes from
# the database file, which nobody may write while the read lock is held (a checkpoint only copies frames up to the
# oldest reader's, and those pages come from the frames). Prints `wam-stream {name: {"size", "wal"} | "gone"}`, then
# sends each database asked for on stdin (one name per line) as exactly `size` bytes.
if _o.environ.get("WAM_BACKUP_STREAM_DBS"):
    import json as _j, struct as _st, tempfile as _tf
    _out = _s.stdout.buffer
    _s.stdout = _s.stderr                  # nothing else may write into the byte stream
    _mem = int(_o.environ.get("WAM_BACKUP_STREAM_MEM") or (256 << 20))

    class _Pages:
        # WAL pages by page number: the committed ones, and those of the transaction being read (staged until its
        # commit frame). Both share one memory budget; past it, pages go to an unlinked file in the work folder.
        def __init__(self, psz):
            self.psz, self.mem, self.at, self.pmem, self.pat, self.used, self.f = psz, {}, {}, {}, {}, 0, None

        def _drop(self, pg, mem, at):
            old = mem.pop(pg, None)
            self.used -= len(old) if old is not None else 0
            at.pop(pg, None)

        def stage(self, pg, data):
            self._drop(pg, self.pmem, self.pat)
            if self.used + len(data) <= _mem:
                self.pmem[pg] = data
                self.used += len(data)
                return
            if self.f is None:
                self.f = _tf.TemporaryFile(dir=_o.environ.get("WAM_BACKUP_STREAM_DIR") or None)
            self.f.seek(0, 2)
            self.pat[pg] = self.f.tell()
            self.f.write(data)

        def commit(self):
            for pg, d in self.pmem.items():
                self._drop(pg, self.mem, self.at)
                self.mem[pg] = d
            for pg, off in self.pat.items():
                self._drop(pg, self.mem, self.at)
                self.at[pg] = off
            self.pmem, self.pat = {}, {}

        def get(self, pg):
            if pg in self.mem:
                return self.mem[pg]
            if pg in self.at:
                self.f.seek(self.at[pg])
                return self.f.read(self.psz)
            return None

        def close(self):
            if self.f is not None:
                self.f.close()

    def _wal_into(path, psz, pages):
        # the frames of committed transactions, in order; returns the database size in pages after the last one
        try:
            f = open(path, "rb")
        except FileNotFoundError:
            return 0
        with f:
            hdr = f.read(32)
            if len(hdr) < 32:
                return 0
            magic, _v, wpsz, _cp, salt1, salt2, h1, h2 = _st.unpack(">8I", hdr)
            if magic not in (0x377F0682, 0x377F0683) or wpsz != psz:
                return 0
            order = ">" if magic & 1 else "<"

            def _ck(data, a, b):
                w = _st.unpack("%s%dI" % (order, len(data) // 4), data)
                for i in range(0, len(w), 2):
                    a = (a + w[i] + b) & 0xFFFFFFFF
                    b = (b + w[i + 1] + a) & 0xFFFFFFFF
                return a, b
            a, b = _ck(hdr[:24], 0, 0)
            if (a, b) != (h1, h2):
                return 0
            size = 0
            while True:
                fr = f.read(24 + psz)
                if len(fr) < 24 + psz:
                    break
                pg, commit, s1, s2, c1, c2 = _st.unpack(">6I", fr[:24])
                if (s1, s2) != (salt1, salt2) or not pg:
                    break
                a, b = _ck(fr[:8] + fr[24:], a, b)
                if (a, b) != (c1, c2):
                    break
                pages.stage(pg, fr[24:])
                if commit:
                    pages.commit()
                    size = commit
            return size

    class _Snap:
        def __init__(self, src):
            self.src, self.pages = src, None
            self.con = _sq.connect(_P(src).resolve().as_uri() + "?mode=ro", uri=True, timeout=60,
                                   isolation_level=None)
            try:
                self.con.execute("begin")
                self.con.execute("select count(*) from sqlite_master").fetchone()     # the read lock, held from here
                self.wal = str(self.con.execute("pragma journal_mode").fetchone()[0]).lower() == "wal"
                self.psz = int(self.con.execute("pragma page_size").fetchone()[0])
                self.n = int(self.con.execute("pragma page_count").fetchone()[0])
                self.f = open(src, "rb")
                if self.wal:
                    self.pages = _Pages(self.psz)
                    self.n = _wal_into(src + "-wal", self.psz, self.pages) or self.n
            except BaseException:
                self.close()
                raise
            self.size = self.n * self.psz

        def send(self):
            pg = 1
            while pg <= self.n:
                k = min(256, self.n - pg + 1)
                self.f.seek((pg - 1) * self.psz)
                buf = bytearray(self.f.read(k * self.psz))
                have = len(buf) // self.psz
                buf[have * self.psz:] = bytes(k * self.psz - have * self.psz)
                for i in range(k):
                    d = self.pages.get(pg + i) if self.pages is not None else None
                    if d is not None:
                        buf[i * self.psz:(i + 1) * self.psz] = d
                    elif i >= have:
                        raise RuntimeError("page %d of %s is in neither the file nor its WAL" % (pg + i, self.src))
                _out.write(buf)
                pg += k
            _out.flush()

        def close(self):
            for x in (getattr(self, "f", None), self.pages):
                if x is not None:
                    x.close()
            try:
                self.con.rollback()
            finally:
                self.con.close()

    _snaps, _res = {}, {}
    try:
        for _src, _name in _j.loads(_o.environ["WAM_BACKUP_STREAM_DBS"]):
            if not _o.path.exists(_src):
                _res[_name] = "gone"
                continue
            _snaps[_name] = _Snap(_src)
            _res[_name] = {"size": _snaps[_name].size, "wal": _snaps[_name].wal}
        _out.write(b"wam-stream " + _j.dumps(_res).encode() + b"\n")
        _out.flush()
        while True:
            _line = _s.stdin.buffer.readline()
            if not _line:
                break
            _name = _line.decode("utf-8", "surrogateescape").strip()
            _snap = _snaps.pop(_name, None)
            if _snap is None:
                raise RuntimeError("no open database named %r" % _name[:80])
            try:
                _snap.send()
            finally:
                _snap.close()             # a rollback-journal database's writers go on as soon as it is sent
    except BrokenPipeError:
        _s.exit(1)
    except Exception as _e:
        print("wam: streaming the databases failed: %s" % _e, file=_s.stderr)
        _s.exit(1)
    finally:
        for _snap in _snaps.values():
            _snap.close()
    _s.exit(0)
"""
DEFER_DB_MARK = b"wam-defer-db:"          # the comment of a database member HERMES_BACKUP_PATCH deferred
DEFER_FILE_MARK = b"wam-defer-file:"      # ... and of a big plain file it deferred (#960)
DEFER_FILES_MIN = 1 << 20                 # files this big or bigger are read straight into the stream
HERMES_MAIN = "from hermes_cli.main import main\nsys.argv[0] = 'hermes'\nsys.exit(main())\n"


def hermes_backup_argv(launcher: Path, _depth: int = 0) -> list[str] | None:
    """[python, ..., '-c', code] that runs `hermes` with HERMES_BACKUP_PATCH; None when the launcher has an unknown
    shape (the caller then runs it stock). Handles the managed `#!/bin/sh exec <python> -I -c '<code>'` launcher and
    a plain `#!<python>` console script."""
    import shlex
    try:
        text = launcher.read_text(errors="replace")
    except OSError:
        return None
    w = re.fullmatch(r"#!/bin/sh\nexec (/\S+) \"\$@\"\s*", text)
    if w and _depth < 3:                   # a thin `exec <launcher> "$@"` wrapper (~/.local/bin/hermes)
        return hermes_backup_argv(Path(w.group(1)).resolve(), _depth + 1)
    m = re.match(r"#!/bin/sh\nexec (\S+) (-I )?-c (.*) \"\$@\"\s*$", text, re.S)
    if m:
        try:
            code = shlex.split(m.group(3))
        except ValueError:
            return None
        anchor = "from hermes_cli.main import main"
        if len(code) != 1 or code[0].count(anchor) != 1:
            return None
        return [m.group(1), *(["-I"] if m.group(2) else []), "-c",
                code[0].replace(anchor, HERMES_BACKUP_PATCH + "\n" + anchor)]
    first = text.split("\n", 1)[0]
    if first.startswith("#!") and "python" in first and "from hermes_cli.main import main" in text:
        parts = first[2:].split()
        py = parts[1] if parts and Path(parts[0]).name == "env" and len(parts) > 1 else parts[0] if parts else None
        if py:
            return [py, "-c", "import sys\n" + HERMES_BACKUP_PATCH + HERMES_MAIN]
    return None

class DbStream:
    """One agent's databases read by HERMES_BACKUP_PATCH's stream mode (#1492). `sizes`: {name: {"size", "wal"} |
    "gone"}; `open(name)` asks the helper for that database and returns a reader of exactly its size."""

    MARK = b"wam-stream "

    def __init__(self, argv: list[str], env: dict, agent_id: str, done=None, gone=None) -> None:
        import tempfile
        self.agent_id, self.done, self.gone, self.err = agent_id, done, gone, tempfile.TemporaryFile()
        try:
            self.p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.err, env=env)
        except FileNotFoundError:
            self._finish()
            raise HermesError(f"{Path(argv[0]).name} is not installed on this box") from None
        try:
            for _ in range(10000):         # whatever Hermes printed while it loaded comes first
                line = self.p.stdout.readline()
                if not line or line.startswith(self.MARK):
                    break
            if not line.startswith(self.MARK):
                raise HermesError(f"could not read the databases of agent {agent_id}: {self.stderr()}")
            self.sizes = json.loads(line[len(self.MARK):])
        except BaseException:
            self.close()
            raise

    def stderr(self) -> str:
        try:
            self.p.wait(timeout=30)
        except subprocess.TimeoutExpired:
            pass
        self.err.seek(0)
        return (self.err.read().decode(errors="replace").strip()[-400:]) or "no output"

    def open(self, name: str) -> "_Exact":
        got = self.sizes.get(name)
        if not isinstance(got, dict):
            raise HermesError(f"agent {self.agent_id}: no database {name}")
        try:
            self.p.stdin.write(name.encode() + b"\n")
            self.p.stdin.flush()
        except OSError:
            raise HermesError(f"could not read the databases of agent {self.agent_id}: {self.stderr()}") from None
        return _Exact(self, int(got["size"]))

    def close(self) -> None:
        """End the helper: no more requests (it exits), and nothing more is read (one stopped mid-stream gets a
        broken pipe). One that is still there after 30 s is stopped; a container that did not end cleanly is
        removed (killing the docker client alone would leave it running)."""
        try:
            for f in (self.p.stdin, self.p.stdout):
                try:
                    f.close()
                except OSError:
                    pass
            try:
                self.p.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.p.terminate()
                try:
                    self.p.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.p.kill()
                    self.p.wait()
            if self.p.returncode and self.gone:
                try:
                    self.gone()
                except (OSError, subprocess.SubprocessError):
                    pass
        finally:
            self._finish()

    def _finish(self) -> None:
        self.err.close()
        if self.done:
            self.done, done = None, self.done
            done()


class _Exact:
    """Exactly `n` bytes of one database from the helper's stdout. A helper that stops early fails the backup:
    a database is never padded."""

    def __init__(self, s: DbStream, n: int) -> None:
        self.s, self.left = s, n

    def read(self, k: int = -1) -> bytes:
        if self.left <= 0:
            return b""
        k = self.left if k is None or k < 0 else min(k, self.left)
        b = self.s.p.stdout.read(k)
        if len(b) < k:
            raise HermesError(f"reading the databases of agent {self.s.agent_id} stopped: {self.s.stderr()}")
        self.left -= len(b)
        return b

    def close(self) -> None:
        pass


class HermesRunner:
    """Runs stock Hermes for one agent. Container agents: `docker run` of the agent app's own image with the home
    bind-mounted at /opt/data, no network, as the home's owner (adapted from try-wizard wizard-import-hermes).
    The host agent: the host `hermes` with HERMES_HOME. Output never echoes secrets."""

    IMAGE_HERMES = "/opt/hermes/.venv/bin/hermes"
    IMAGE_PYTHON = "/opt/hermes/.venv/bin/python"

    def __init__(self, box: Box) -> None:
        self.box = box

    def _run(self, argv: list[str], *, env=None, stdin: str | None = None, timeout: int = 3600) -> str:
        try:
            p = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=timeout,
                               env=child_env(env or self.box.env), stdin=None if stdin is not None else subprocess.DEVNULL)
        except FileNotFoundError:
            raise HermesError(f"{Path(argv[0]).name} is not installed on this box") from None
        except subprocess.TimeoutExpired:
            raise HermesError(f"{Path(argv[0]).name} {argv[1] if len(argv) > 1 else ''} timed out") from None
        if p.returncode:
            tail = (p.stderr or p.stdout or "").strip()[-400:]
            raise HermesError(f"{Path(argv[0]).name} {' '.join(argv[1:2])} failed: {tail}")
        return p.stdout

    # ---- container agents
    def compose_projects(self, agent: Agent) -> list[str]:
        """Compose projects that may run this agent: Runtipi's `<app>_<store>`, then the restricted-agent runtime's
        bare `<app>` (~/.wizard-os/agent-runtime/restricted-agent names its project after the app id alone)."""
        urn = agent.urn or ""
        out = [urn.replace(":", "_")]
        app_id = urn.split(":", 1)[0]
        if app_id and app_id not in out:
            out.append(app_id)
        return out

    @staticmethod
    def _same_path(a, b) -> bool:
        try:
            return Path(a).resolve() == Path(b).resolve()
        except (OSError, RuntimeError, TypeError):
            return False

    def image(self, agent: Agent) -> str:
        """The agent app's Hermes image: from its container when there is one, else from its installed compose file
        (Runtipi's stop is `compose down`, so a stopped app has no container). A container found under the bare
        restricted-agent project name only counts when it mounts this agent's own home at /opt/data."""
        any_ids = False
        for n, project in enumerate(self.compose_projects(agent)):
            ids = self._run([*docker(self.box.child_env), "ps", "-aq", "--filter",
                             f"label=com.docker.compose.project={project}"]).split()
            if not ids:
                continue
            any_ids = True
            info = json.loads(self._run([*docker(self.box.child_env), "inspect", *ids]) or "[]")
            for c in info:
                for m in c.get("Mounts") or []:
                    if m.get("Destination") != "/opt/data":
                        continue
                    if n == 0 or self._same_path(m.get("Source"), agent.home):
                        return c["Config"]["Image"]
        img = self.compose_image(agent)
        if img:
            return img
        if not any_ids:
            raise HermesError(f"the agent app {agent.urn} has no container and no compose file on this box")
        raise HermesError(f"no container of {agent.urn} mounts an agent home at /opt/data")

    def compose_image(self, agent: Agent) -> str | None:
        if not agent.urn:
            return None
        app_id, store = agent.urn.split(":")
        rt = self.box.runtipi_root
        env = {}
        try:
            for line in (rt / "app-data" / store / app_id / "app.env").read_text().splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip()
        except OSError:
            pass
        docs = []
        # last: the store copy (a restore placed the bundled package there; Runtipi could not install it, #890)
        for f in (rt / "apps" / store / app_id / "docker-compose.generated.yml", rt / "apps" / store / app_id /
                  "docker-compose.yml", rt / "user-config" / store / app_id / "docker-compose.yml",
                  rt / "repos" / store / "apps" / app_id / "docker-compose.yml"):
            try:
                import yaml
                d = yaml.safe_load(f.read_text()) or {}
                if isinstance(d, dict):
                    docs.append(d)
            except Exception:  # noqa: BLE001 - missing or unreadable: that file declares nothing
                continue
        images: dict[str, str] = {}
        homes: set[str] = set()
        for d in docs:
            for name, svc in (d.get("services") or {}).items():
                svc = svc if isinstance(svc, dict) else {}
                if svc.get("image") and name not in images:
                    images[name] = str(svc["image"])
                for v in svc.get("volumes") or []:
                    target = v.get("target") if isinstance(v, dict) else (str(v).split(":")[1] if ":" in str(v) else "")
                    if target == "/opt/data":
                        homes.add(name)
        for name in sorted(homes):
            img = images.get(name)
            if img:
                return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?-([^}]*))?\}",
                              lambda m: env.get(m.group(1)) or m.group(2) or "", img)
        return None

    # ---- rootless Docker: host ids -> the ids a container must run as
    _rootless: bool | None = None

    def rootless(self) -> bool:
        if self._rootless is None:
            try:
                out = self._run([*docker(self.box.child_env), "info", "--format", "{{json .SecurityOptions}}"], timeout=30)
            except HermesError:
                out = ""
            self._rootless = "rootless" in out
        return self._rootless

    def id_map(self, kind: str) -> list[tuple[int, int, int]]:
        """(inside, outside, count) rows of rootless dockerd's user namespace: its own /proc/<pid>/<kind>_map when
        the daemon's pid file is readable, else the owner's /etc/sub<kind> range (inside 0 is the owner)."""
        rows: list[tuple[int, int, int]] = []
        run = self.box.child_env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        try:
            pid = int(Path(run, "docker.pid").read_text().strip())
            for line in Path(f"/proc/{pid}/{kind}_map").read_text().splitlines():
                a, b, c = (int(x) for x in line.split())
                rows.append((a, b, c))
        except (OSError, ValueError):
            rows = []
        if rows:
            return rows
        import pwd
        own = os.getuid() if kind == "uid" else os.getgid()
        try:
            name = pwd.getpwuid(os.getuid()).pw_name
        except KeyError:
            name = None
        rows = [(0, own, 1)]
        try:
            for line in Path(f"/etc/sub{kind}").read_text().splitlines():
                f = line.strip().split(":")
                if len(f) == 3 and f[0] in (name, str(os.getuid())):
                    rows.append((1, int(f[1]), int(f[2])))
                    break
        except (OSError, ValueError):
            pass
        return rows

    @staticmethod
    def _inside(host_id: int, rows: list[tuple[int, int, int]]) -> int | None:
        for inside, outside, count in rows:
            if outside <= host_id < outside + count:
                return inside + host_id - outside
        return None

    def container_owner(self, uid: int, gid: int) -> tuple[int, int]:
        """The `-u` for a one-off container that must act as a home's owner. Rootful Docker: the host ids. Rootless
        Docker: the ids inside its user namespace (a home owned by subuid 109999 is uid 10000 in a container);
        passing the host ids there fails with `setgroups: invalid argument`.

        An id the namespace cannot map is refused before any container starts: reusing the host number inside the
        namespace would run the helper as a different host identity (container uid 500 is host uid 100499 there).
        The /etc/sub{uid,gid} fallback in `id_map` assumes dockerd runs as this process's user, which is how a
        Wizard box runs rootless Docker."""
        if not self.rootless():
            return uid, gid
        u, g = self._inside(uid, self.id_map("uid")), self._inside(gid, self.id_map("gid"))
        bad = [f"{kind} {n}" for kind, n, m in (("uid", uid, u), ("gid", gid, g)) if m is None]
        if bad:
            raise HermesError(f"rootless Docker cannot run as this agent home's owner: host {' and '.join(bad)} "
                              f"is outside the Docker user namespace map, so a container would act as a different "
                              f"host user; give the home an owner inside the map (the owner or their subordinate ids)")
        return u, g

    def _docker_argv(self, agent: Agent, entry: str, args: list[str], mounts: list[tuple[Path, str, bool]],
                     env: dict | None = None, name: str | None = None) -> list[str]:
        st = datafs.stat(agent.home)
        uid, gid = self.container_owner(st.st_uid, st.st_gid)
        # --log-driver none: Docker's default json-file logger would write everything the helper prints (a
        # database's pages, #1492) to /var/lib/docker on the box's disk as well
        cmd = [*docker(self.box.child_env), "run", "--rm", "-i", "--log-driver", "none", "--network", "none",
               "-u", f"{uid}:{gid}", "-e", "HERMES_HOME=/opt/data", "-e", "HOME=/opt/data",
               "-v", f"{agent.home}:/opt/data", *(["--name", name] if name else [])]
        for k, v in (env or {}).items():
            cmd += ["-e", f"{k}={v}"]
        for src, dst, ro in mounts:
            cmd += ["-v", f"{src}:{dst}" + (":ro" if ro else "")]
        return cmd + ["--entrypoint", entry, self.image(agent), *args]

    def _docker(self, agent: Agent, entry: str, args: list[str], mounts: list[tuple[Path, str, bool]],
                stdin: str | None = None, timeout: int = 3600, env: dict | None = None) -> str:
        return self._run(self._docker_argv(agent, entry, args, mounts, env), stdin=stdin, timeout=timeout)

    # ---- host agent
    def host_binary(self) -> str:
        b = self.box.env.get("WIZARD_HERMES_BIN") or shutil.which("hermes", path=self.box.env.get("PATH")) \
            or alongside.hermes_binary()
        if not b:
            raise HermesError("the host `hermes` command was not found (set WIZARD_HERMES_BIN)")
        return b

    def host_python(self) -> str:
        if self.box.env.get("WIZARD_HERMES_PYTHON"):
            return self.box.env["WIZARD_HERMES_PYTHON"]
        b = Path(self.host_binary()).resolve()
        try:
            first = b.open("rb").readline().decode(errors="replace").strip()
        except OSError:
            first = ""
        if first.startswith("#!"):
            parts = first[2:].split()
            if parts and Path(parts[0]).name == "env" and len(parts) > 1:
                return shutil.which(parts[1], path=self.box.env.get("PATH")) or parts[1]
            if parts:
                return parts[0]
        raise HermesError("cannot find the Python that runs the host Hermes (set WIZARD_HERMES_PYTHON)")

    def _host_env(self, agent: Agent) -> dict:
        return {**self.box.child_env, "HERMES_HOME": str(agent.home)}

    # ---- the three operations
    def backup(self, agent: Agent, out_zip: Path, defer_dbs: bool = False, defer_files: int | None = None) -> None:
        """Stock `hermes backup` (SQLite backup API, Hermes' own excludes) into out_zip. defer_dbs: each SQLite
        database becomes an empty member whose comment names it (DEFER_DB_MARK), for `stream_dbs` to read straight
        into the stream (#771, #1492); with defer_files too, so does each other file of at least that many bytes
        (DEFER_FILE_MARK), read from the home as it streams (#960). A Hermes the patch does not fit backs them up
        as usual."""
        out_zip.parent.mkdir(parents=True, exist_ok=True)
        defer = {"WAM_BACKUP_DEFER_DBS": "1"} if defer_dbs else {}
        if defer_dbs and defer_files is not None:
            defer["WAM_BACKUP_DEFER_FILES"] = str(int(defer_files))
        if agent.runtime == "host":
            argv = hermes_backup_argv(Path(self.host_binary()).resolve()) or [self.host_binary()]
            self._run([*argv, "backup", "-o", str(out_zip)], env={**self._host_env(agent), **defer})
        else:
            os.chmod(out_zip.parent, 0o777)   # the one-off container runs as the home's owner
            try:
                if defer_dbs:
                    self._docker(agent, self.IMAGE_PYTHON, ["-c", "import sys\n" + HERMES_BACKUP_PATCH + HERMES_MAIN,
                                                            "backup", "-o", f"/work/{out_zip.name}"],
                                 [(out_zip.parent, "/work", False)], env=defer)
                else:
                    self._docker(agent, self.IMAGE_HERMES, ["backup", "-o", f"/work/{out_zip.name}"],
                                 [(out_zip.parent, "/work", False)])
            finally:
                os.chmod(out_zip.parent, 0o700)
            if _four_users_box():
                self._own(agent, out_zip)
        if not out_zip.is_file():
            raise HermesError(f"hermes backup wrote no archive for agent {agent.id}")
        self._take_over(out_zip)

    def _take_over(self, out_zip: Path) -> None:
        """Hermes writes its archive 0600, and a restricted agent's home (and so the one-off container) belongs to
        its own uid (10000), so this process could not open it (wizard-backup#7). Make it the box user's; its mode
        stays as it is."""
        me = (os.getuid(), os.getgid())
        if datafs.lstat(out_zip).st_uid == me[0]:
            return
        try:
            datafs.chown(out_zip, *me)
        except OSError as e:
            raise HermesError(f"could not take over the archive hermes backup wrote ({e})") from None

    def _own(self, agent: Agent, path: Path) -> None:
        """Four users: the agent home's owner (wizard-private) is not this account, so the archive its one-off
        container wrote (mode 0600) is unreadable here. Hand it to this account with a root one-off container
        (Docker group = root-equivalent already; no sudo). Nothing to do when this account owns the home."""
        try:
            st = os.stat(path)
        except OSError:
            return
        if st.st_uid == os.getuid() or os.access(path, os.R_OK):
            return
        self._run([*docker(self.box.child_env), "run", "--rm", "--log-driver", "none", "--network", "none",
                   "-u", "0:0", "-v", f"{path.parent}:/work", "--entrypoint", "chown", self.image(agent),
                   f"{os.getuid()}:{os.getgid()}", f"/work/{path.name}"], timeout=120)

    def stream_dbs(self, agent: Agent, dbs: list[tuple[str, str]], work: Path) -> "DbStream":
        """Read the databases a deferred backup named ([(path in the agent's runtime, name)]) straight into the
        backup (#1492): the agent's own Hermes Python, as the home's owner, holds one read transaction per database
        and sends its pages when asked. Nothing is copied to disk (a WAL past 256 MB spills into an unlinked file in
        `work`). The returned DbStream gives each database's size (or "gone") and opens it; close() ends it."""
        req = {"WAM_BACKUP_STREAM_DBS": json.dumps([list(d) for d in dbs])}
        if agent.runtime == "host":
            # the same patched launcher as the backup (only that one can have deferred anything)
            argv = hermes_backup_argv(Path(self.host_binary()).resolve())
            if not argv:
                raise HermesError(f"cannot run the host Hermes to read the databases of agent {agent.id}")
            env = child_env({**self._host_env(agent), **req, "WAM_BACKUP_STREAM_DIR": str(work)})
            return DbStream(argv, env, agent.id)
        os.chmod(work, 0o777)                  # the one-off container (the home's owner) may spill a big WAL there
        name = f"wam-backup-dbs-{os.getpid()}-{os.urandom(4).hex()}"

        def done() -> None:
            os.chmod(work, 0o700)
        try:
            code = "import sys\n" + HERMES_BACKUP_PATCH + HERMES_MAIN
            argv = self._docker_argv(agent, self.IMAGE_PYTHON, ["-c", code], [(work, "/work", False)],
                                     env={**req, "WAM_BACKUP_STREAM_DIR": "/work"}, name=name)
            # a helper that did not end by itself (the run stopped mid-stream) is removed, never left reading
            return DbStream(argv, child_env(self.box.env), agent.id, done=done,
                            gone=lambda: subprocess.run([*docker(self.box.child_env), "rm", "-f", name],
                                                        capture_output=True, timeout=60, env=self.box.child_env,
                                                        stdin=subprocess.DEVNULL))
        except BaseException:
            os.chmod(work, 0o700)
            raise

    def import_zip(self, agent: Agent, zip_path: Path) -> None:
        """Stock `hermes import --force` of zip_path into the agent's home."""
        if agent.runtime == "host":
            self._run([self.host_binary(), "import", "--force", str(zip_path)], env=self._host_env(agent))
        else:
            os.chmod(zip_path, 0o644)
            os.chmod(zip_path.parent, 0o711)
            self._docker(agent, self.IMAGE_HERMES, ["import", "--force", f"/import/{zip_path.name}"],
                         [(zip_path.parent, "/import", True)])

    def python(self, agent: Agent, script: str, stdin: str) -> str:
        """Run a short script with stock Hermes' own Python (its config, cron and gateway modules)."""
        if agent.runtime == "host":
            return self._run([self.host_python(), "-c", script], env=self._host_env(agent), stdin=stdin)
        return self._docker(agent, self.IMAGE_PYTHON, ["-c", script], [], stdin=stdin)

    def gateway(self, agent: Agent, verb: str) -> bool:
        """Stop/start the host agent's gateway (stock `hermes gateway stop|start`). Container agents use Runtipi."""
        try:
            self._run([self.host_binary(), "gateway", verb], env=self._host_env(agent), timeout=120)
            return True
        except HermesError as e:
            log(f"note: hermes gateway {verb}: {e}")
            return False


# ---------------------------------------------------------------- free space, digests

def need_space(box: Box, path: Path, need: int, what: str) -> None:
    need_spaces(box, [(path, need, what)])


def _existing_parent(path: Path) -> Path:
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    return p


def need_spaces(box: Box, wants: list[tuple[Path, int, str]]) -> None:
    """Several writes that happen at the same time: needs on the same filesystem add up (the work folder and the
    output can be one disk or two)."""
    by_dev: dict[int, list] = {}
    for path, need, what in wants:
        p = _existing_parent(path)
        try:
            dev = os.stat(p).st_dev
        except OSError:
            dev = hash(str(p))
        by_dev.setdefault(dev, []).append((p, need, what))
    for items in by_dev.values():
        p = items[0][0]
        need = sum(i[1] for i in items)
        free = box.disk_free(p)
        if free < need:
            what = " and ".join(i[2] for i in items)
            raise SpaceError(f"not enough free space for {what}: need {human(need)}, {human(free)} free at {p}")


class SpaceError(RuntimeError):
    pass


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


DIGEST_HASH_MAX = 4 << 20


def tree_digest(root: Path, skip=None, content: bool = True, modes: bool = True, *, entries=None, owners=True,
                hide=None) -> tuple[str, int]:
    """sha256 over every entry under root: path, type, mode and, for files, the size plus the content hash (always
    with content=True; else only up to 4 MiB, larger files by mtime, which a rename keeps). Links are recorded by
    target, unreadable files as such. `hide(rel)` leaves a folder itself out while still walking what is inside it.
    Returns (hex, entry count)."""
    h = hashlib.sha256()
    n = 0
    root = Path(root)
    if not root.exists():
        return h.hexdigest(), 0
    for dirpath, dirnames, filenames in datafs.walk(root):
        dp = Path(dirpath)
        rel_dir = dp.relative_to(root).as_posix()
        dirnames.sort()
        keep = []
        for d in dirnames:
            rel = d if rel_dir == "." else f"{rel_dir}/{d}"
            if skip and skip(rel, True):
                continue
            keep.append(d)
        dirnames[:] = keep
        for name in sorted(keep + filenames):
            rel = name if rel_dir == "." else f"{rel_dir}/{name}"
            p = dp / name
            if name in filenames and skip and skip(rel, False):
                continue
            if hide and name in keep and hide(rel):
                continue
            try:
                st = datafs.lstat(p)
            except FileNotFoundError:
                continue
            n += 1
            line = f"{rel}\0{stat.S_IFMT(st.st_mode)}\0{stat.S_IMODE(st.st_mode) if modes else ''}"
            if stat.S_ISLNK(st.st_mode):
                line += "\0" + datafs.readlink(p)
            elif stat.S_ISREG(st.st_mode):
                line += f"\0{st.st_size}"
                if content or st.st_size <= DIGEST_HASH_MAX:
                    try:
                        fh = hashlib.sha256()
                        with datafs.open(p, "rb") as f:
                            while b := f.read(1 << 20):
                                fh.update(b)
                        line += "\0" + fh.hexdigest()
                    except OSError:
                        line += "\0unreadable"
                else:
                    line += f"\0{st.st_mtime_ns}"
            # Keep field-level fingerprints, never file bodies, for an actionable undo report.
            if entries is not None:
                fields = line.split("\0")
                entries[rel] = {"type": fields[1], "mode": fields[2],
                                "owner": f"{st.st_uid}:{st.st_gid}", "content": fields[3:]}
            if owners:
                line += f"\0{st.st_uid}:{st.st_gid}"
            h.update(line.encode("utf-8", "surrogateescape") + b"\n")
    return h.hexdigest(), n


def root_runtime_digest_path(box: Box, rel: str, tree: str = 'runtipi/app-data') -> bool:
    """Only coordination files immediately in this box's known agents root."""
    from .agents import root_runtime_file
    if not root_runtime_file(rel.rsplit('/', 1)[-1]):
        return False
    base = box.home if tree == 'wizard-os' else box.runtipi_root / 'app-data'
    try:
        prefix = box.agents_root().relative_to(base).as_posix() + '/'
    except ValueError:
        return False
    return rel.startswith(prefix) and root_runtime_file(rel[len(prefix):])


@datafs.with_access
def box_digest(box: Box, agents: list[Agent] | None = None, *, entries=None, owners=True, only=None) -> dict:
    """What an import may change, as digests: the Wizard home (owner state), Runtipi app-data/user-config/apps, the
    owner's files and each agent home. Regenerated and engine-owned entries are left out. `only` (undo_again.Scope)
    reads just that part of the box."""
    def home_skip(rel, is_dir):
        if not is_dir and root_runtime_digest_path(box, rel, 'wizard-os'):
            return True
        top = rel.split("/", 1)[0]
        return top in (REGENERATED | {"restores", "backup-work", "backup.lock", "backup-status.json"}) \
            or rel.endswith(".lock")

    from .agents import keep_in_place
    agent_list = agents if agents is not None else box.agents()
    # Container agents' homes live in app-data. Their per-machine entries (logs/, backups/, runtime/, caches, *.pid,
    # SQLite -wal/-shm, gateway_state.json: agents.keep_in_place) are never captured, set aside or put back, and the
    # agent rewrites them whenever it runs, so they are no part of what import and undo promise to keep.
    app_data = box.runtipi_root / "app-data"
    homes = []
    for a in agent_list:
        if a.runtime != "host":
            try:
                homes.append(Path(a.home).relative_to(app_data).as_posix() + "/")
            except ValueError:
                pass

    def rt_skip(rel, is_dir):   # app-data/wizard-os is regenerated, except an agents/ folder there
        if not is_dir and root_runtime_digest_path(box, rel):
            return True
        if rel.startswith("wizard-os/") and not (rel == "wizard-os/agents" or rel.startswith("wizard-os/agents/")):
            return True
        return any(rel.startswith(h) and keep_in_place(rel[len(h):]) for h in homes)

    from .agents import _keep_parent

    def rt_hide(rel):   # an agent home's plugins/ folder holds this machine's Wizard plugin: only its contents count
        return any(rel.startswith(h) and _keep_parent(rel[len(h):]) for h in homes)

    def digest(name, root, skip=None, **kw):
        detail = {} if entries is not None else None
        whole = skip
        if only is not None:
            def skip(rel, is_dir):
                return bool(whole and whole(rel, is_dir)) or only.skips(name, rel, is_dir)
        result = tree_digest(root, skip, entries=detail, owners=owners, **kw)[0]
        if entries is not None:
            entries[name] = detail
        return result

    out = {"wizard-os": digest("wizard-os", box.home, home_skip)}
    # Runtipi runs `chmod -Rf a+rwx` on an app's data folder every time it starts the app, so permission bits there
    # are not state an import or undo can keep: app-data is compared without them.
    for part in ("app-data", "user-config", "apps"):
        out[f"runtipi/{part}"] = digest(f"runtipi/{part}", box.runtipi_root / part,
                                        rt_skip if part == "app-data" else None, modes=part != "app-data",
                                        hide=rt_hide if part == "app-data" else None)
    out["files"] = digest("files", box.files_root(),
                          lambda rel, d: rel == RESTORE_DIR or rel.startswith(RESTORE_DIR + "/"), content=False)
    for a in agent_list:
        if a.runtime == "host":
            out[f"agent/{a.id}"] = digest(f"agent/{a.id}", a.home, lambda rel, d: keep_in_place(rel),
                                            hide=_keep_parent)
    return out


def digest_differences(before: dict, after: dict, limit: int = 50) -> dict:
    """First N changed relative paths with kinds, and how many changed per app or part of the Wizard (`where`, all of
    them); no file contents or link targets in the result."""
    changed = []
    where: dict[str, int] = {}
    total = 0
    for tree in sorted(set(before) | set(after)):
        a, b = before.get(tree, {}), after.get(tree, {})
        for path in sorted(set(a) | set(b)):
            kinds = (["extra"] if path not in a else ["missing"] if path not in b else
                     [kind for field, kind in (("type", "content"), ("content", "content"),
                                               ("mode", "mode"), ("owner", "owner"))
                      if a[path].get(field) != b[path].get(field)])
            if kinds:
                total += 1
                owner = digest_owner(tree, path)
                where[owner] = where.get(owner, 0) + 1
                if len(changed) < limit:
                    changed.append({"tree": tree, "path": path, "kinds": sorted(set(kinds))})
    return {"paths": changed, "total": total, "truncated": total > len(changed), "where": where}


def digest_owner(tree: str, path: str) -> str:
    """Whose entry a digest path is: `app:<id>` for Runtipi's <store>/<id>/... trees, else the tree's own name."""
    parts = path.split("/")
    return f"app:{parts[1]}" if tree.startswith("runtipi/") and parts[0] != "wizard-os" and len(parts) > 1 else tree
