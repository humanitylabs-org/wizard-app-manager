"""Bring an existing box's Runtipi base (runtipi-cli, its docker-compose.yml, VERSION and .env) to a newer Runtipi
release, in place (wizard-app-manager#1918).

The installer picked the base only on a fresh install, so a box installed on Runtipi 4.10 kept 4.10's runtipi-cli and
compose file forever, whatever App Manager image ran on it, and could never move to stock Runtipi (its store runs on
4.12). Every installer run now calls this for a box whose base is older than the Runtipi it is about to run.

Only those four files change. `runtipi-cli start` (what Runtipi's own `update` ends with) is not used: it stops the
whole base, and as root it would talk to another Docker than a rootless box's. `runtipi-cli prepare` of the new release
writes the same files and touches no container; the installer then recreates the `runtipi` container as on every update.
Apps, app-data, user-config, the database and the settings in .env (ports, passwords, paths) stay.

The old files are kept in <Wizard home>/runtipi-base/ and put back when any step fails, so a box is never left between
two releases. A base is never moved to an older release.
"""
from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

RELEASES = "https://github.com/runtipi/runtipi/releases/download"
FILES = (".env", "docker-compose.yml", "VERSION", "runtipi-cli")
READS = (*FILES[:3], "state/settings.json", "state/seed")     # what `prepare` reads or rewrites as the owner
SAVE_DIR = "runtipi-base"
NEW_CLI = "runtipi-cli.new"
# Written by runtipi-cli for the release and machine it runs on; every other .env line is carried over.
CLI_OWNED = ("TIPI_VERSION", "ARCHITECTURE", "RUNTIPI_HOST_MEMORY_TOTAL")
_VERSION = re.compile(r"v(\d+)\.(\d+)\.(\d+)")


class BaseRefused(RuntimeError):
    """The base stays on the release it is on; its files are as they were."""


def _read(p: Path) -> str:
    try:
        return p.read_text()
    except (OSError, UnicodeDecodeError):
        return ""


def parse(version: str) -> tuple[int, ...] | None:
    m = _VERSION.fullmatch((version or "").strip())
    return tuple(int(x) for x in m.groups()) if m else None


def env_lines(text: str) -> dict[str, str]:
    """Runtipi's own reading of .env: KEY=value lines, no quoting."""
    rows = (ln.strip().split("=", 1) for ln in text.splitlines() if "=" in ln and not ln.strip().startswith("#"))
    return {k.strip(): v.strip() for k, v in rows}


def installed(root: Path) -> str:
    return env_lines(_read(Path(root) / ".env")).get("TIPI_VERSION", "").strip("'\"")


def due(root: Path, target: str) -> bool:
    """True when the box's base is a known release older than `target`."""
    here, there = parse(installed(root)), parse(target)
    return bool(here and there and here < there)


def _docker() -> list[str]:
    from .agent_link import _docker as d
    return d()


def _run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=600, **kw)


def fetch_cli(version: str, folder: Path) -> Path:
    """Download that release's runtipi-cli for this machine into `folder`; a dropped connection is tried again."""
    arch = "aarch64" if platform.machine() in ("arm64", "aarch64") else "x86_64"
    name = f"runtipi-cli-linux-{arch}"
    url, tar, p = f"{RELEASES}/{version}/{name}.tar.gz", folder / "cli.tar.gz", None
    for i in range(5):
        time.sleep(i * 3)
        p = _run(["curl", "-fsSL", "--max-time", "300", url, "-o", str(tar)])
        if p.returncode in (0, 22):                 # 22: an answer (404), not a dropped connection
            break
    if p is None or p.returncode:
        raise BaseRefused(f"could not download Runtipi {version} ({url}): {(p.stderr if p else '').strip()[:200]}")
    cli = folder / "runtipi-cli"
    try:
        with tarfile.open(tar) as t:
            src = t.extractfile(name)
            assert src is not None
            cli.write_bytes(src.read())
    except (tarfile.TarError, KeyError, OSError, AssertionError) as e:
        raise BaseRefused(f"the Runtipi {version} download is not a runtipi-cli: {e}") from e
    cli.chmod(0o755)
    return cli


def _own(root: Path) -> None:
    """Files a `sudo runtipi-cli` left to root go back to the box's owner, as the installer does on a fresh box."""
    stuck = [str(root / f) for f in (*READS, "runtipi-cli") if (root / f).exists()
             and not os.access(root / f, os.R_OK | (os.W_OK if f in FILES else 0))]
    stuck += [str(d) for d in (root, root / "state") if d.is_dir() and not os.access(d, os.W_OK | os.X_OK)]
    if stuck:
        p = _run(["sudo", "-n", "chown", f"{os.getuid()}:{os.getgid()}", *stuck])
        if p.returncode:
            raise BaseRefused(f"{', '.join(stuck)} can't be written by this user: {p.stderr.strip()[:200]}")


def _postgres_major(compose: str) -> str:
    m = re.search(r"image:\s*[\"']?postgres:(\d+)", compose)
    return m.group(1) if m else ""


def _put_back(saved: Path, root: Path) -> None:
    for f in FILES:
        if not (saved / f).exists():
            continue
        if f == "runtipi-cli":
            _place_cli(saved / f, root)
        else:                           # in place: .env and docker-compose.yml are mounted into `runtipi` by inode
            (root / f).write_bytes((saved / f).read_bytes())


def _place_cli(src: Path, root: Path, name: str = "runtipi-cli") -> Path:
    tmp = root / f".{name}.tmp"         # renamed into place: a running runtipi-cli can't be overwritten
    shutil.copyfile(src, tmp)
    tmp.chmod(0o755)
    os.replace(tmp, root / name)
    return root / name


def upgrade(root: Path, home: Path, target: str, fetch=fetch_cli, docker=_docker) -> dict:
    """Move the base to `target` when it is older. {upgraded, from, to}; BaseRefused leaves the box as it was."""
    root, home = Path(root), Path(home)
    saves = home / SAVE_DIR
    if (root / NEW_CLI).exists():       # an earlier run was killed half-way: back to its old files, then all steps again
        old = sorted(saves.glob("v*-*Z"), key=lambda d: d.name.rsplit("-", 1)[1])
        if old:
            _put_back(old[-1], root)
        (root / NEW_CLI).unlink()
    before = installed(root)
    if not parse(target):
        raise BaseRefused(f"'{target}' is not a Runtipi release (vX.Y.Z)")
    if not due(root, target):
        return {"upgraded": False, "from": before, "to": before}
    with tempfile.TemporaryDirectory(prefix="wam-runtipi-base-") as t:
        tmp = Path(t)                                                  # 0700: the settings file below holds passwords
        cli = fetch(target, tmp)
        _own(root)
        saved = saves / f"{before}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
        saved.mkdir(parents=True, exist_ok=True)
        saved.chmod(0o700)
        for f in FILES:
            if (root / f).is_file():
                shutil.copy2(root / f, saved / f)
        new_cli = root / NEW_CLI
        try:
            _place_cli(cli, root, NEW_CLI)          # runtipi-cli works on the folder it lies in
            _prepare(root, tmp, new_cli, target, docker())
            old_pg, new_pg = (_postgres_major(_read(d / "docker-compose.yml")) for d in (saved, root))
            if old_pg != new_pg:                    # a new major can't read the old database files
                raise BaseRefused(f"Runtipi {target} changes the database from Postgres {old_pg} to {new_pg}")
            os.replace(new_cli, root / "runtipi-cli")
        except BaseException as e:
            _put_back(saved, root)
            new_cli.unlink(missing_ok=True)
            shutil.rmtree(saved, ignore_errors=True)
            if isinstance(e, (OSError, subprocess.SubprocessError)):
                raise BaseRefused(f"Runtipi {target} could not be set up: {str(e)[:200]}") from e
            raise
    return {"upgraded": True, "from": before, "to": target, "saved": str(saved)}


def _prepare(root: Path, tmp: Path, cli: Path, target: str, docker: list[str]) -> None:
    """Run the new release's `runtipi-cli prepare` on the box, keeping every setting of its .env. File permissions are
    left alone: Runtipi's step makes user-config and state world-writable, and fails without root on rootless Docker."""
    keep = {k: v for k, v in env_lines(_read(root / ".env")).items() if k not in CLI_OWNED}
    settings = tmp / "settings.env"
    settings.write_text("".join(f"{k}={v}\n" for k, v in keep.items()))
    args = [str(cli), "prepare", "--no-permissions", "--env-file", str(settings)]
    sudo = docker[:-1]                              # [] or ["sudo", "-n"]: the CLI asks Docker for its version
    # ROOT_FOLDER_HOST in the environment would point runtipi-cli at another folder than its own.
    p = _run([*sudo, *args], cwd=root, env={k: v for k, v in os.environ.items() if k != "ROOT_FOLDER_HOST"})
    if sudo:
        _own(root)
    # runtipi-cli exits 0 on its own errors, so what it wrote decides.
    now = env_lines(_read(root / ".env"))
    lost = sorted(k for k, v in keep.items() if now.get(k) != v)
    if p.returncode or now.get("TIPI_VERSION") != target or lost:
        said = "; ".join(ln.split("Error:", 1)[1].strip() for ln in (p.stdout + "\n" + p.stderr).splitlines()
                         if "Error:" in ln) or f"runtipi-cli prepare: {(p.stderr or p.stdout).strip()[-200:]}"
        raise BaseRefused(f"Runtipi {target} could not be set up: "
                          + (f"settings changed: {', '.join(lost)}" if lost else said[:300]))
