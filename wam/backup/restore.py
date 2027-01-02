"""`wam backup verify|import|undo|activate`: restore or move a Wizard onto this box (docs/BACKUP.md, "Import").

Order of work, and what each step may touch:
 1. unlock     header + key slot. A wrong key or changed header stops here; nothing on the box is touched.
 2. stage      the whole stream is decrypted, every member checked (bundle.scan) and written into staging on the same
               filesystem as its destination: <wizard home>/restores/<stamp>/stage, and <files>/.wizard-restore/<stamp>/
               stage for the owner's files (that folder may be a mount point, so staging stays inside it). Any failure
               removes the staging and leaves the box exactly as it was.
 3. plan       manifest against this box: apps to install, apps to replace, apps left alone, agents, architecture.
 4. set aside  the undo snapshot. Wizard home entries, agent home entries and the owner's files are renamed into
               before/ (same filesystem, instant). App data belongs to the app containers (root), so each app the
               restore replaces is stopped and archived as root first (appdata.py), and so is every named volume the
               restore will overwrite, and the data a removed app left behind (`wam uninstall` keeps it) when the
               restore installs that app again. Every step is written to journal.json before the next, so `undo`
               also works after a crash half way.
 5. apply      install missing apps from the bundled package, put app data back as root (this box keeps its own
               user-config/ for apps it already had, and the Agent Service keeps its agents folder), import
               each agent with stock `hermes import --force` (keeping this box's Wizard wiring), move the Wizard home
               items and files in. This box's identity (api-token, mcp-token, runtipi-operator.json, agent-runtime/,
               alongside.json, linked.json, app-manager.json) is never replaced.
 6. one copy   messaging off (tokens kept), cron paused, scheduled backups copied but off with a new box id.
 7. start      regenerate apps.json/skills, start what ran at export, health-check, write receipt.json.

`undo` stops, moves the restored entries aside, moves before/ back, uninstalls apps the restore installed, puts the
replaced apps and volumes back from their snapshots, starts, and compares the digest with the one taken before.
`activate --old-is-off` turns on exactly the messaging platforms, cron jobs and backup schedule that were on at export.
"""
from __future__ import annotations

import errno
import json
import os
import shutil
import time
import uuid
import zipfile
from .filesystem import Path
from . import filesystem as datafs

from .. import restore_lock, slots
from . import agents as agentlib, bundle, fmt, host_schedules, undo_again, versions, wiring
from .appdata import ROOTS as APP_ROOTS, AppDataError
from .box import (MAIN_AGENT, MAIN_APP, PER_MACHINE, RESTORE_DIR, STORE, Agent, Box, HermesError, RuntipiError, SpaceError,
                  box_digest, digest_differences, human, log, need_space, need_spaces, root_runtime_digest_path, skip_home_entry,
                  tree_digest)

MARGIN = 256 << 20


class RestoreError(RuntimeError):
    pass


def _now_stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]


def _mkdir_durable(path: Path) -> None:
    missing = []
    cursor = path
    while not cursor.exists():
        missing.append(cursor)
        cursor = cursor.parent
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    for directory in reversed(missing):
        _sync_dir(directory)
        _sync_dir(directory.parent)


def _write_json(path: Path, obj: dict) -> None:
    _mkdir_durable(path.parent)
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f, indent=2, sort_keys=True)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    _sync_dir(path.parent)


def _sync_dir(path: Path) -> None:
    datafs.sync_dir(path)


def _move(src: Path, dst: Path) -> None:
    _mkdir_durable(dst.parent)
    if dst.exists() or dst.is_symlink():
        raise RestoreError(f"refusing to overwrite {dst}")
    try:
        datafs.rename(src, dst)
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
        # A copy+delete fallback is not an atomic set-aside. Refuse without
        # touching the original rather than leave an ambiguous partial copy.
        raise RestoreError(f"cannot atomically move {src} to {dst}: different filesystems") from e


def _journal_move(j: dict, save, kind: str, area: str, src: Path, dst: Path) -> None:
    """Write intent durably before rename; reconcile a crash after rename on retry."""
    row = next((s for s in j["steps"] if s["kind"] == kind and s.get("src") == str(src)
                and s.get("dst") == str(dst)), None)
    if row is None:
        row = {"kind": kind, "area": area, "src": str(src), "dst": str(dst), "state": "pending"}
        j["steps"].append(row)
        save()
    if row["state"] == "done":
        return
    source = src.exists() or src.is_symlink()
    dest = dst.exists() or dst.is_symlink()
    if source and not dest:
        _move(src, dst)
    elif source or not dest:
        raise RestoreError(f"cannot reconcile {kind}: {src} -> {dst}; recovery copies kept")
    _sync_dir(src.parent)
    _sync_dir(dst.parent)
    row["state"] = "done"
    save()


def _aside(r: _Restore, area: str, src: Path, dst: Path) -> None:
    _journal_move(r.journal, r.save, "set_aside_entry", area, src, dst)


def _undo_journaled_trees(box: Box, root: Path, j: dict, targets: dict, files_root: Path, froot: Path) -> None:
    """Freeze the undo move plan once. Retrying never sets aside an already restored original."""
    save = lambda: _write_json(root / "journal.json", j)

    def coordination_move(row):
        # Old journals may contain lock inodes. Never replace the current
        # Service's lock with a saved copy, including an already frozen plan.
        if row.get('area') != 'agents-root' or not j.get('agents_root'):
            return False
        live = Path(row['dst'] if row['kind'] == 'undo_restore' else row['src'])
        return live.parent == Path(j['agents_root']) and agentlib.root_runtime_file(live.name)

    if "undo_moves" not in j:
        complete = {s["area"] for s in j["steps"] if s["kind"] == "set_aside"}
        originals = [s for s in j["steps"] if s["kind"] == "set_aside_entry" and not coordination_move(s)
                     and (Path(s["dst"]).exists() or Path(s["dst"]).is_symlink())]
        current = []
        if "wizard-os" in complete:
            current += [("wizard-os", box.home / n, root / "undone/wizard-os" / n)
                        for n in _home_entries(box.home)]
        for k, a in targets.items():
            if f"agent:{k}" in complete:
                current += [(f"agent:{k}", a.home / n, root / "undone/agents" / k / "home" / n)
                            for n in agentlib.movable_entries(a.home)]
                if a.folder and (a.folder / "agent.json").is_file():
                    current.append((f"agent:{k}", a.folder / "agent.json",
                                    root / "undone/agents" / k / "agent.json"))
        if "agents-root" in complete and j.get("agents_root"):
            ar = Path(j["agents_root"])
            current += [("agents-root", ar / n, root / "undone/agents-root" / n) for n in agentlib.root_files(ar)]
        if "files" in complete:
            current += [("files", files_root / n, froot / "undone" / n) for n in _files_entries(files_root)]
        # An interrupted set-aside has not started applying: untouched entries
        # must stay in place. Only an original actually held needs restoring.
        known = {str(src) for _, src, _ in current}
        for s in originals:
            src = Path(s["src"])
            if str(src) not in known and (src.exists() or src.is_symlink()):
                raise RestoreError(f"both original and set-aside copy exist: {src}; recovery copies kept")
        j["undo_moves"] = [dict(kind="undo_stash", area=a, src=str(s), dst=str(d)) for a, s, d in current]
        j["undo_moves"] += [dict(kind="undo_restore", area=s["area"], src=s["dst"], dst=s["src"])
                            for s in originals]
        save()
    for s in j["undo_moves"]:
        if not coordination_move(s):
            _journal_move(j, save, s["kind"], s["area"], Path(s["src"]), Path(s["dst"]))


def _rm(p: Path) -> None:
    if p.is_symlink() or p.is_file():
        p.unlink(missing_ok=True)
    elif p.exists():
        datafs.rmtree(p)


# ---------------------------------------------------------------- open, verify

def _open(path: Path, keys: fmt.Keys):
    f = datafs.open(path, "rb")
    try:
        header, signed, mac = fmt.read_header(f)
        file_key = fmt.unlock(header, signed, mac, keys)
        return f, fmt.Reader(f, header, mac, file_key)
    except BaseException:
        f.close()
        raise


@datafs.with_access
def verify(box: Box, path: Path, keys: fmt.Keys) -> dict:
    """Decrypt and check everything, write nothing."""
    t0 = time.time()
    f, reader = _open(path, keys)
    with f:
        res = bundle.scan(reader, None, progress=log)
    m = res["manifest"]
    return {"ok": True, "file": str(path), "bytes": datafs.stat(path).st_size, "entries": res["entries"],
            "content_bytes": res["bytes"], "seconds": round(time.time() - t0, 1), "manifest": summary(m),
            "plan": plan(box, m, probe=False)}


def verify_stream(stream, keys: fmt.Keys) -> dict:
    """Verify a backup read from any stream (the scheduled run's read-back from S3)."""
    header, signed, mac = fmt.read_header(stream)
    file_key = fmt.unlock(header, signed, mac, keys)
    reader = fmt.Reader(stream, header, mac, file_key)
    res = bundle.scan(reader, None)
    return {"ok": True, "entries": res["entries"], "content_bytes": res["bytes"],
            "manifest": summary(res["manifest"]), "cipher_bytes": reader.cipher_bytes}


def summary(m: dict) -> dict:
    return {"created_at": m.get("created_at"), "name": m.get("name"), "source": m.get("source"),
            "agents": [a.get("id") for a in m.get("agents", [])],
            "apps": [{"id": a.get("id"), "version": a.get("version"), "commit": a.get("commit")} for a in m.get("apps", [])],
            "files": m.get("files"),
            "active": {"agents": {k: agentlib.active_counts(v)
                                  for k, v in (m.get("active", {}).get("agents") or {}).items()},
                       "schedule": (m.get("active") or {}).get("schedule")},
            # what the backup left out when it was made (#885: a host Hermes main agent): verify and import say so
            **({"warnings": list(m["warnings"])} if m.get("warnings") else {})}


# ---------------------------------------------------------------- plan

SYSTEM_SLOTS = {"shell", "agent-service"}


def _app_slots(a: dict) -> set[str]:
    # Old registries/archives can predate `provides`; known default ids still fill their slots.
    fallback = {"wizard-ux": ("shell",), "wizard-agent-service": ("agent-service",)}
    return set(a.get("provides") or ()) | set(slots.BUNDLE_FILLS.get(a["id"], ())) | set(fallback.get(a["id"], ()))


def _here_apps(box: Box, installed: dict, extra=()) -> list[dict]:
    rows = box.registry_rows()
    for a in [*extra, *installed.values()]:
        previous = rows.get(a["id"], {})
        rows[a["id"]] = {**previous, **a,
                          "provides": sorted(_app_slots(previous) | _app_slots(a)) if previous else sorted(_app_slots(a))}
    return [{**rows[a["id"]], **a, "provides": rows[a["id"]]["provides"]} for a in installed.values()]


def _one_agent_service(apps: list[dict]) -> None:
    providers = sorted({a["urn"] for a in apps if "agent-service" in _app_slots(a)})
    if len(providers) > 1:
        raise RestoreError("more than one Agent Service would be installed: " + ", ".join(providers) +
                           "; keep one provider before restoring or activating")


def _here_release(box: Box, urn: str, installed_here: bool) -> dict | None:
    """The release of an app this box runs (installed package, else its apps.json row) or would install (its store
    package). None: not known until Runtipi installs it (a public app is fetched from the App Index then)."""
    app_id, store = urn.split(":")[0], urn.split(":")[1]
    if installed_here or box.app_package(store, app_id).is_dir():
        rel = versions.package_release(box.app_package(store, app_id))
        row = box.registry_rows().get(app_id) or {}
        if row.get("urn", urn) == urn:
            rel = {"version": (rel or {}).get("version") or (str(row["version"]) if row.get("version") else None),
                   "commit": (rel or {}).get("commit") or row.get("commit") or None}
        return rel or {"version": None, "commit": None}
    return versions.package_release(box.store_package(store, app_id))


def _version_check(box: Box, a: dict, installed_here: bool, stage: Path | None) -> dict:
    have = versions.backed_up(a, stage / "apps" / a["id"] / "package" if stage else None)
    return versions.check(a, have, _here_release(box, a["urn"], installed_here))


def _data_missing(a: dict, stage: Path | None) -> dict:
    """The manifest promised this app's data, but its archive ran out of time during the backup (#1567): the bundle
    holds apps/<id>/data-missing.json instead. Treated like data "missing" (capture.py)."""
    mark = stage / "apps" / a["id"] / "data-missing.json" if stage else None
    if a.get("data") != "archive" or mark is None or not mark.is_file():
        return a
    try:
        reason = str(json.loads(mark.read_text()).get("reason") or "")[:300]
    except (OSError, ValueError, AttributeError):
        reason = ""
    return {**a, "data": "missing", "data_missing": reason or "its backup ran out of time"}


def _active_from_archives(m: dict, stage: Path) -> dict:
    """The manifest's `active` record. Scheduled backups made before #1854 say nothing was on in any agent: an agent
    with an empty record gets the one its staged archive shows (also empty when really nothing was on). Backups made
    before #2079 never name what was on in a named profile: that comes from the archive too."""
    active = m.get("active") or {}
    agents = dict(active.get("agents") or {})
    for a in m.get("agents") or []:
        got = agents.get(a["id"]) or {}
        if "profiles" not in got:
            shown = agentlib.active_from_zip(stage / "agents" / a["id"] / "hermes-backup.zip")
            agents[a["id"]] = {**shown, **got} if got.get("messaging") or got.get("cron") else shown
    return {**active, "agents": agents}


def plan(box: Box, m: dict, probe: bool = True, stage: Path | None = None) -> dict:
    """What a restore of manifest `m` does on this box. An app whose backup is newer than this box's release is
    `refused` (wizard-os#91): not installed, its data not put back, this box's copy left as it is."""
    out = {"mode_here": None, "mode_bundle": (m.get("source") or {}).get("mode"), "install": [], "replace": [],
           "leave": [], "agents": [], "warnings": [f"this backup: {w}" for w in m.get("warnings") or []],
           "kept_here": [], "refused": [], "agents_skipped": []}
    try:
        out["mode_here"] = box.mode()
        here = box.installed() if probe else {}
    except (RuntipiError, OSError) as e:
        if probe:
            raise RestoreError(f"cannot reach Runtipi on this box: {e}") from None
        here = {}
    here_apps = _here_apps(box, here)
    have = {s: sorted({a["id"] for a in here_apps if s in _app_slots(a)}) for s in SYSTEM_SLOTS}
    want = {}
    for a in m.get("apps", []):
        a = _data_missing(a, stage)
        provided = _app_slots(a)
        kept = set()
        for s in sorted(provided & SYSTEM_SLOTS):
            if have[s] and a["id"] not in have[s]:
                dest = have[s][0]
                out["kept_here"].append({"slot": s, "here": dest, "bundle": a["id"]})
                out["warnings"].append(f"keeping this box's {dest} for {s} instead of the backup's {a['id']}")
                kept.add(s)
        if a.get("data") == "missing":
            # the backup holds no data for this app (its image was missing when it was made, capture.py): keep this
            # box's copy untouched, or install it empty and say so; never present it as restored
            if a["urn"] in here:
                out["warnings"].append(f"{a['id']}: the backup has no data for it; this box's copy is left as it is")
                continue
            out["warnings"].append(f"{a['id']}: the backup has no data for it; it is installed empty "
                                   f"({a.get('data_missing') or 'its image was missing when the backup was made'})")
        if not provided or not provided <= kept:
            want[a["urn"]] = a
    for urn, a in sorted(want.items()):
        v = _version_check(box, a, urn in here, stage)
        if v["verdict"] == "refuse":
            out["refused"].append(v)
            continue
        if v["verdict"] == "warn" and v["here"] is not None:
            out["warnings"].append(v["message"])
        (out["replace"] if urn in here else out["install"]).append(a["id"])
    mapped = {k["here"] for k in out["kept_here"] if k["slot"] == "agent-service"}
    out["leave"] = sorted(info["id"] for urn, info in here.items() if urn not in want and info["id"] not in mapped)
    for dest in sorted(mapped):
        out["warnings"].append(f"the backup's Agent Service data will go into {dest}; it stays stopped until activate")
    refused = {x["id"] for x in out["refused"]}
    out["agents"] = [a.get("id") for a in m.get("agents", []) if a.get("app") not in refused]
    out["agents_skipped"] = [a.get("id") for a in m.get("agents", []) if a.get("app") in refused]
    arch = (m.get("source") or {}).get("arch")
    import platform as _p
    if arch and arch != _p.machine():
        out["warnings"].append(f"the backup was made on {arch}, this box is {_p.machine()}: apps must publish images for both")
    if out["mode_bundle"] and out["mode_here"] and out["mode_bundle"] != out["mode_here"]:
        out["warnings"].append(f"the backup is from a {out['mode_bundle']} install and this box is {out['mode_here']}: "
                               "the main agent is imported into this box's main agent")
    return out


# ---------------------------------------------------------------- import

class _Restore:
    def __init__(self, box: Box, stamp: str | None = None) -> None:
        self.box = box
        self.stamp = stamp or _now_stamp()
        self.root = box.home / "restores" / self.stamp
        self.files_root = box.files_root()
        self.froot = self.files_root / RESTORE_DIR / self.stamp
        self.journal: dict = {"stamp": self.stamp, "status": "staging", "steps": []}

    def save(self) -> None:
        _write_json(self.root / "journal.json", self.journal)

    def step(self, **kw) -> None:
        self.journal["steps"].append(kw)
        self.save()


def _left_behind(box: Box, m: dict, p: dict, installed: dict) -> list[dict]:
    """Apps the restore installs that this box had before and removed: their kept data is still in the app's folders,
    where the install and the backup's data go, and where Runtipi's uninstall deletes it during undo (#1849)."""
    return [a for a in m.get("apps", []) if a["id"] in p["install"] + p["replace"] and a["urn"] not in installed
            and box.appdata.left_behind(*reversed(a["urn"].split(":")))]


def _folder_bytes(box: Box, a: dict) -> int:
    size = 0
    for path in box.appdata.paths(*reversed(a["urn"].split(":"))).values():
        tree = bundle.tree_size(Path(path))
        size += tree["bytes"] + tree["count"] * 1024
    return size


def _undo_bytes(box: Box, m: dict, p: dict) -> int:
    """Uncompressed upper estimate for retained app Undo archives, not just app-data.

    Wizard/agent/Files originals use renames, so their sizes are not copied again.
    Count shared volumes in each retained archive; the margin covers compression overhead.
    Cross-provider Agent Service restore snapshots the destination, not the source app.
    """
    installed = box.installed()
    apps = [a for a in m.get("apps", []) if a["id"] in p["install"] + p["replace"]
            and a.get("data") in DATA_KINDS]
    replaced = {a["urn"]: a for a in apps if a["urn"] in installed}
    here = _here_apps(box, installed)
    for kept in p["kept_here"]:
        if kept["slot"] == "agent-service":
            for dest in here:
                if dest["id"] == kept["here"]:
                    replaced[dest["urn"]] = dest
    size, orphan_volumes = 0, set()
    for a in _left_behind(box, m, p, installed):
        size += _folder_bytes(box, a)
    for a in replaced.values():
        size += _folder_bytes(box, a)
        # Each app gets its own archive, even if two apps share a named volume.
        size += box.appdata.volume_bytes(box.appdata.volumes(a["store"], a["id"]))
    for a in apps:
        if a["urn"] not in installed:
            orphan_volumes.update(v for v in a.get("volumes") or [] if box.appdata.volume_exists(v))
    return size + box.appdata.volume_bytes(sorted(orphan_volumes))


def _budget(box: Box, wants: list[tuple[Path, int, str]]) -> None:
    try:
        need_spaces(box, wants)
    except SpaceError as e:
        raise SpaceError(f"{e}. Nothing was changed. Free some space and try again.") from None


def _space_check(box: Box, r: _Restore, m: dict) -> None:
    # Before writing staging: allow both the outer bundle's contents and their
    # expanded app/agent data, PLUS all Undo snapshots retained until Undo/cleanup.
    # The encrypted input is already on disk and reflected in disk_free.
    files = (m.get("files") or {}).get("bytes", 0) if (m.get("files") or {}).get("included") else 0
    rest = max(int(m.get("estimate_bytes") or 0) - files, 0)
    undo = _undo_bytes(box, m, plan(box, m, probe=False))
    _budget(box, [(box.home, rest + undo + MARGIN, "backup staging and undo copies"),
                  (box.runtipi_root, rest + MARGIN, "expanded restore data"),
                  (r.files_root, files + MARGIN, "this backup's files")])


def _space_after_stage(box: Box, r: _Restore, p: dict) -> None:
    """Recheck exact expanded archive sizes before stopping anything or publishing last.json.

    Staging is already charged against free space. Never trust a manifest estimate
    to bound highly compressed inner tar/ZIP payloads (including old bundles).
    """
    from .appdata import check_archive
    m = r.journal["manifest"]
    undo = _undo_bytes(box, m, p)
    expanded = 0
    for a in m.get("apps", []):
        if a["id"] not in p["install"] + p["replace"] + [k["bundle"] for k in p["kept_here"]]:
            continue
        archive = r.root / "stage/apps" / a["id"] / "data.tar.gz"
        if archive.is_file():
            with datafs.open(archive, "rb") as f:
                report = check_archive(f)
            expanded += report["bytes"] + report["entries"] * 1024
    # Existing kept-in-place app data can be copied into swap staging as well.
    wants = [(box.home, undo + MARGIN, "undo copies"),
             (box.runtipi_root, expanded + undo + MARGIN, "expanded app data and kept folders")]
    existing = {a.id: a for a in box.agents()}
    refused = {a["id"] for a in p.get("refused") or []}
    for a in m.get("agents", []):
        if a.get("app") in refused:
            continue
        archive = r.root / "stage/agents" / a["id"] / "hermes-backup.zip"
        with datafs.open(archive, "rb") as f, zipfile.ZipFile(f) as z:
            size = sum(i.file_size + 1024 for i in z.infolist())
        wants.append((_target_agent(box, a, existing).home, size + MARGIN, "expanded agent data"))
    _budget(box, wants)
    # Existing named volumes may be on a different filesystem from Runtipi.
    # Conservatively charge all incoming app bytes per volume filesystem, plus
    # any host-side writes on that same device. Do not create absent volumes.
    names = {v for a in m.get("apps", [])
             if a["id"] in p["install"] + p["replace"]
             for v in a.get("volumes") or [] if box.appdata.volume_exists(v)}
    by_dev = {}
    for row in box.appdata.volume_usage(sorted(names)):
        by_dev.setdefault(row["device"], []).append(row)
    for dev, rows in by_dev.items():
        host_need = sum(n for path, n, _ in wants if os.stat(_existing(path)).st_dev == dev)
        need = host_need + expanded + MARGIN
        free = min(row["free"] for row in rows)
        if free < need:
            raise SpaceError(f"not enough free space for restoring this backup's named volumes: "
                             f"need {human(need)}, {human(free)} free. Nothing was changed. "
                             "Free some space and try again.")


def _existing(p: Path) -> Path:
    p = Path(p)
    while not p.exists() and p != p.parent:
        p = p.parent
    return p


def stage(box: Box, path: Path, keys: fmt.Keys, stamp: str | None = None) -> tuple[_Restore, dict]:
    """Unlock, verify and stage. On any failure everything this created is removed again."""
    f, reader = _open(path, keys)     # wrong key: raises here, nothing created yet
    with f:
        return stage_stream(box, reader, stamp)


def stage_stream(box: Box, stream, stamp: str | None = None) -> tuple[_Restore, dict]:
    """Verify and stage a plain bundle stream (the decrypted file, or a snapshot read back from the restic
    repository). On any failure everything this created is removed again."""
    r = _Restore(box, stamp)
    created = [p for p in (box.home / "restores", r.files_root / RESTORE_DIR, r.files_root) if not p.exists()]
    try:
        def on_manifest(m):
            _space_check(box, r, m)
            r.root.mkdir(parents=True, mode=0o700)
            r.froot.mkdir(parents=True, mode=0o700)
        sink = bundle.StageSink(r.root / "stage", r.froot / "stage")
        res = bundle.scan(stream, sink, on_manifest=on_manifest, progress=log)
        r.journal["manifest"] = res["manifest"]
        return r, res
    except BaseException:
        datafs.rmtree(r.root, ignore_errors=True)
        datafs.rmtree(r.froot, ignore_errors=True)
        for p in created:   # deepest first: only folders this run made
            try:
                p.rmdir()
            except OSError:
                pass
        raise


def _home_entries(home: Path) -> list[str]:
    try:
        return sorted(n for n in datafs.listdir(home) if not skip_home_entry(n, (home / n).is_dir()))
    except FileNotFoundError:
        return []


def _files_entries(root: Path) -> list[str]:
    try:
        return sorted(n for n in datafs.listdir(root) if n != RESTORE_DIR)
    except FileNotFoundError:
        return []


def _bundle_agents(r: _Restore) -> list[dict]:
    return list(r.journal["manifest"].get("agents") or [])


def _target_agent(box: Box, a: dict, existing: dict[str, Agent]) -> Agent:
    """Where a bundled agent goes on this box: the main agent into this box's main agent (whatever its kind),
    an extra agent into <agents root>/<id> as Runtipi app agent-<id>."""
    if a.get("main") or a["id"] == MAIN_AGENT:
        if MAIN_AGENT in existing:
            return existing[MAIN_AGENT]
        home = box.runtipi_root / "app-data" / STORE / "hermes-agent" / "data"
        return Agent(MAIN_AGENT, True, home, "container", f"hermes-agent:{STORE}")
    if a["id"] in existing:
        return existing[a["id"]]
    folder = box.agents_root() / a["id"]
    return Agent(a["id"], False, folder / "home", "container", f"{a.get('app') or 'agent-' + a['id']}:{STORE}", folder)


# A new import may start only when the last one ended in one of these: anything else (setting-aside, applying,
# failed, undo-failed, or an undo that stopped part way) leaves the box half restored, and a second import would set
# that half-restored state aside as its "before" and point restores/last.json away from the real original.
SETTLED = {"restored", "undone"}
NEVER_STARTED = {"staging"}   # nothing was set aside yet (`undo` refuses it as "never changed anything")


def check_can_import(box: Box) -> None:
    if not (box.home / "restores" / "last.json").exists():
        return
    try:
        _, j = last_restore(box)
    except RestoreError:
        raise RestoreError("restores/last.json names a restore whose journal cannot be read; refusing to import over "
                           "it (the previous Wizard may still be set aside there)") from None
    st = j.get("status")
    if st in NEVER_STARTED:
        return
    if st not in SETTLED or (st != "undone" and j.get("undo_error")):
        why = f"its undo stopped part way ({j['undo_error']})" if st in SETTLED else f"it is {st}"
        raise RestoreError(f"the last restore ({j.get('stamp')}) did not finish: {why}. Nothing was changed. Run "
                           f"`wam backup undo` to put the previous Wizard back first; a new import now would set the "
                           f"half-restored box aside instead of the original")


@datafs.with_access
def import_bundle(box: Box, path: Path, keys: fmt.Keys | None, *, yes: bool = False, confirm=None,
                  stager=None) -> dict:
    """`stager()` (optional) replaces the file's unlock+stage with another verified source (a restic snapshot:
    wam/backup/snapshot.py); everything after staging is the same path."""
    t0 = time.time()
    check_can_import(box)
    before_digest_agents = box.agents()
    log("checking the whole file before changing anything")
    r, res = stager() if stager is not None else stage(box, path, keys)
    # every later step (plan, apply, provider mappings) reads the journal's manifest: an app whose archive ran out of
    # time during the backup (#1567) is "missing" there too, never an archive that isn't in the bundle
    m = r.journal["manifest"] = {**r.journal["manifest"], "apps": [
        _data_missing(a, r.root / "stage") for a in r.journal["manifest"].get("apps") or []],
        "active": _active_from_archives(r.journal["manifest"], r.root / "stage")}
    try:
        p = plan(box, m, stage=r.root / "stage")
        _space_after_stage(box, r, p)
    except BaseException:
        discard(r)
        raise
    if not yes:
        ok = confirm(p, m) if confirm else False
        if not ok:
            discard(r)
            return {"ok": False, "verified": True, "applied": False, "plan": p, "manifest": summary(m),
                    "error": "not confirmed: nothing was changed (pass --yes to restore without asking)"}
    try:
        with _replacing(box) as hold:
            return _import_staged(box, r, p, m, path, t0, before_digest_agents, hold)
    except restore_lock.RestoreBusy as e:
        discard(r)
        raise RestoreError(str(e)) from None


def _replacing(box: Box):
    """Nothing else restarts apps or rewrites their overrides and grants while their data is swapped (#1846)."""
    return restore_lock.replacing(box.runtipi_root, log=log, sleep=box.sleep)


def _import_staged(box: Box, r: "_Restore", p: dict, m: dict, path: Path, t0: float, before_digest_agents: list[Agent],
                   hold: restore_lock.Hold) -> dict:
    r.journal.update({"status": "setting-aside", "file": str(path), "plan": p, "started_at": int(t0)})
    r.save()
    # Publish the recovery pointer BEFORE the first mutation, not only in an
    # exception handler (SIGKILL/power loss never runs that handler).
    _write_json(box.home / "restores" / "last.json", {"stamp": r.stamp})
    try:
        _apply(box, r, p, before_digest_agents, hold)
    except BaseException as e:
        r.journal["status"] = "failed"
        r.journal["error"] = str(e)[:500]
        r.save()
        _write_json(box.home / "restores" / "last.json", {"stamp": r.stamp})
        raise RestoreError(f"the restore stopped part way: {e}. The previous Wizard is kept in "
                           f"{r.root / 'before'}; run `wam backup undo` to put it back") from e
    receipt = r.journal["receipt"]
    receipt["seconds"] = round(time.time() - t0, 1)
    if receipt.get("refused"):
        _write_json(r.root / "journal.json", r.journal)
    _write_json(r.root / "receipt.json", receipt)
    return receipt


def discard(r: _Restore) -> None:
    datafs.rmtree(r.root, ignore_errors=True)
    datafs.rmtree(r.froot, ignore_errors=True)
    for p in (r.files_root / RESTORE_DIR, r.box.home / "restores"):
        try:
            p.rmdir()
        except OSError:
            pass


def _stop_agent(box: Box, a: Agent, installed: dict) -> bool:
    if a.runtime == "host":
        if not box.runner.gateway(a, "stop"):
            raise RestoreError(f"agent {a.id} did not stop; nothing of its home was replaced")
        return True
    if a.urn in installed and _settled_status(box, a.urn) in LIVE:
        box.rt.stop(a.urn)
        st = box.wait_status(a.urn, {"stopped"}, timeout=300)
        if st != "stopped":
            raise RestoreError(f"agent {a.id} did not stop (status {st}); nothing of its home was replaced")
        return True
    return False


def _start_agent(box: Box, a: Agent) -> None:
    if a.runtime == "host":
        box.runner.gateway(a, "start")
    else:
        box.rt.start(a.urn)


DATA_KINDS = ("archive", "runtipi-backup")     # "runtipi-backup": bundles made before appdata.py


# An app Runtipi reports in any of these states has containers up (it says "starting" until health checks pass).
LIVE = ("running", "starting", "updating")
# A restart or stop somebody asked for just before: it ends as running or stopped, so wait for that first. Taken for
# stopped, its data would be replaced under containers that are still up (#1846).
PASSING = ("restarting", "stopping")


def _settled_status(box: Box, urn: str) -> str:
    """The app's status once such a restart or stop is over; one that never ends counts as running (it is stopped)."""
    st = box.app_status(urn)
    if st in PASSING:
        st = box.wait_status(urn, set(), timeout=600, not_in=set(PASSING))
    return "running" if st in PASSING else st


def _stop_app(box: Box, urn: str) -> str:
    st = _settled_status(box, urn)
    if st in LIVE:
        box.rt.stop(urn)
        st = box.wait_status(urn, {"stopped"}, timeout=600)
        if st != "stopped":
            raise RestoreError(f"{urn} did not stop (status {st}); nothing of it was replaced")
    return st


def _snapshot_app(box: Box, r: "_Restore", a: dict, *, left_behind: bool = False) -> None:
    """The undo copy of an app this restore replaces: stopped, then its folders and named volumes archived as root
    into before/apps/ (inside the Wizard home, so on the same disk as the restore's other set-aside copies).
    `left_behind`: the app is not installed, only its kept folders are here. Undo uninstalls it again, which deletes
    all of them, so nothing is left out of the copy; its named volumes are _snapshot_volumes' work."""
    store, app_id = a["urn"].split(":")[1], a["urn"].split(":")[0]
    _stop_app(box, a["urn"])
    # its own name: the same app can be installed from another store, and that copy is <id>.tar.gz
    out = r.root / "before" / "apps" / f"{app_id}{'.left-behind' if left_behind else ''}.tar.gz"
    out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        rep = box.appdata.archive(store, app_id, out, volumes=[] if left_behind else None, whole=left_behind)
    except AppDataError as e:
        raise RestoreError(f"could not keep an undo copy of {app_id}: {e}; nothing of it was replaced") from None
    _sync_dir(out.parent.parent)  # persist a newly-created before/apps entry before the journal
    r.step(kind="app_snapshot", urn=a["urn"], archive=str(out), volumes=rep["volumes"], skipped=len(rep["skipped"]),
           **({"left_behind": True} if left_behind else {}))


def _confirm_uninstalled(box: Box, urn: str) -> None:
    """Runtipi's uninstall ends with deleting the app's folder, so what the app had left behind goes back only once
    Runtipi itself says the app is gone (an API error says nothing)."""
    st = _install_status(box, urn)
    if st != "missing":
        raise RestoreError(f"the app is not uninstalled yet (status {st}); the copy is kept, "
                           "run `wam backup undo` again")


def _put_left_behind_back(box: Box, r: "_Restore", urn: str) -> None:
    """The restore installed this app and took it off again, and Runtipi's uninstall deletes its folders: what the
    app had left behind before goes back."""
    for s in r.journal["steps"]:
        if s["kind"] == "app_snapshot" and s["urn"] == urn and s.get("left_behind"):
            _confirm_uninstalled(box, urn)
            _put_back(box, urn, Path(s["archive"]), whole=True)


def _snapshot_volumes(box: Box, r: "_Restore", a: dict, taken: set[str]) -> None:
    """Named volumes an app the restore installs would overwrite, when this box already has them (shared with an
    app it keeps, an AI account login say)."""
    vols = [v for v in (a.get("volumes") or []) if v not in taken and box.appdata.volume_exists(v)]
    if not vols:
        return
    out = r.root / "before" / "volumes" / f"{a['id']}.tar.gz"
    out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        box.appdata.archive_volumes(vols, out)
    except AppDataError as e:
        raise RestoreError(f"could not keep an undo copy of volumes {', '.join(vols)}: {e}") from None
    taken.update(vols)
    _sync_dir(out.parent.parent)  # persist before/volumes as well as the archive's own directory
    r.step(kind="volume_snapshot", urn=a["urn"], archive=str(out), volumes=vols)


def _path_rewrite(box: Box, m: dict) -> list[tuple[str, str]]:
    """(source path, this box's path) pairs, most specific first, for compose overrides carried in user-config/."""
    src = ((m.get("source") or {}).get("paths")) or {}
    here = {"agents_root": str(box.agents_root()), "runtipi_root": str(box.runtipi_root),
            "wizard_home": str(box.home), "home": str(box.home.parent)}
    pairs = [(src[k], here[k]) for k in ("agents_root", "runtipi_root", "wizard_home", "home")
             if src.get(k) and src[k] != here[k] and len(src[k]) > 1]
    return sorted(pairs, key=lambda p: -len(p[0]))


def _put_back(box: Box, urn: str, archive: Path, parts=APP_ROOTS, rewrite=(), *, data_only=False,
              whole=False, keep_networks=True) -> dict:
    store, app_id = urn.split(":")[1], urn.split(":")[0]
    try:
        return box.appdata.restore(store, app_id, archive, parts=parts, rewrite=rewrite, data_only=data_only,
                                   whole=whole, keep_networks=keep_networks)
    except AppDataError as e:
        raise RestoreError(str(e)) from None


class InstallFailed(RestoreError):
    """One app Runtipi could not install. The restore reports it and goes on with everything else (#890)."""


# Runtipi creates an app's row before its install job runs and deletes it when the job fails (install-app.handler):
# `missing` after the row was seen is a failed install; a row never seen after this many polls (2 s apart) is too.
INSTALL_MISSING_POLLS = 15


def _install_status(box: Box, urn: str) -> str:
    """Runtipi's status for urn: `missing` only when Runtipi says it has no such app (not on an API hiccup)."""
    try:
        return ((box.rt.app(urn) or {}).get("app") or {}).get("status") or "missing"
    except RuntipiError as e:
        return "missing" if "-> 404" in str(e) else "unknown"


def _wait_installed(box: Box, urn: str, timeout: float = 1800) -> str:
    """Wait for an install to end: running/stopped, or `missing` once Runtipi dropped the app (a failed install
    used to be waited on for the whole 30 minutes and then stopped the restore part way, #890)."""
    deadline = time.monotonic() + timeout
    seen, misses, st = False, 0, "unknown"
    while True:
        st = _install_status(box, urn)
        if st in ("running", "stopped"):
            return st
        if st == "missing":
            misses += 1
            if seen or misses >= INSTALL_MISSING_POLLS:
                return st
        elif st != "unknown":
            seen, misses = True, 0
        if time.monotonic() > deadline:
            return st
        box.sleep(2)


def _runtipi_reason(box: Box, app_id: str) -> str:
    """The last error lines Runtipi logged for this app (its compose or pull error), or ''."""
    try:
        from .. import update_strand
        lines = []
        for d in update_strand.log_dirs(box.runtipi_root):
            lines += [x.strip() for x in update_strand.log_text(d).splitlines()
                      if app_id in x and any(w in x.lower() for w in ("error", "fail", "denied", "not found"))]
        return " | ".join(x[-240:] for x in lines[-2:])[-500:]
    except Exception:  # noqa: BLE001 -- the reason is a hint; the failure is reported either way
        return ""


def _install_app(box: Box, r: _Restore, rec: dict) -> str:
    """Install a bundled app that this box doesn't have, from the bundled package at the same version.
    Raises InstallFailed when Runtipi could not install it."""
    urn, app_id, store = rec["urn"], rec["id"], rec["store"]
    stage = r.root / "stage" / "apps" / app_id
    pkg = stage / "package"
    meta = json.loads((stage / "app.json").read_text()) if (stage / "app.json").is_file() else {}
    repo_pkg = box.store_package(store, app_id)
    placed = False
    if pkg.is_dir() and not repo_pkg.exists():
        # Runtipi installs from its store folder (repos/<store>/apps/<id>). A public app is fetched there from the
        # App Index at install time; a private or local app (an extra agent's package) exists only in the bundle.
        # The folder is root's on a fresh box, so the package is placed as root.
        try:
            box.appdata.place_package(store, app_id, pkg)
            placed = True
        except AppDataError as e:
            log(f"note: could not place the bundled package for {app_id}: {e}")
    uc = _highest_missing(box.runtipi_root / "user-config" / store / app_id, box.runtipi_root)
    info = {"user_config_new": str(uc) if uc else None, "package_placed": str(repo_pkg) if placed else None}
    r.step(kind="app_installing", urn=urn, **info)
    arch = stage / "data.tar.gz"
    if arch.is_file():
        # the bundle's user-config/ goes in first: Runtipi's install starts the app with its compose override (an
        # extra agent's home mount, say); without it the first start creates folders at the package's defaults
        _put_back(box, urn, arch, ("user-config",), _path_rewrite(box, r.journal["manifest"]), keep_networks=False)
    rt = box.runtipi_root
    fresh = not any((rt / part / store / app_id).exists() for part in ("app-data", "apps"))
    try:
        box.rt.install(urn, meta.get("form") or {})
    except RuntipiError as e:
        raise InstallFailed(f"installing {app_id} failed: {e}" + _clean_failed_install(box, urn, fresh)) from None
    st = _wait_installed(box, urn)
    if st not in ("running", "stopped"):
        why = _runtipi_reason(box, app_id)
        src = "" if (repo_pkg / "config.json").is_file() else " (this box has no package for it)"
        tidy = _clean_failed_install(box, urn, fresh) if st == "missing" else ""
        raise InstallFailed(f"installing {app_id} did not finish (status {st}){src}" + (f": {why}" if why else "")
                            + tidy)
    r.step(kind="app_installed", urn=urn, **info)
    return st


def _clean_failed_install(box: Box, urn: str, fresh: bool) -> str:
    """Remove what a failed install left behind (its containers, installed copy and generated app-data), so nothing
    untracked keeps running and a later install starts clean (#890). Only when Runtipi confirms it has no such app
    (a successful installed-list read) and the restore's install made those folders; the package and user-config
    the restore placed stay for undo. Returns a note for the report ('' when all went)."""
    app_id, store = urn.split(":")
    if app_id == MAIN_APP or not fresh:
        return "; its leftovers were kept (this box had that app's folders before the restore)" if not fresh else ""
    try:
        if urn in box.installed():
            return "; Runtipi still lists it, so nothing was removed"
        box.appdata.remove_missing_app(store, app_id)
        return ""
    except (RuntipiError, AppDataError, OSError) as e:
        return f"; cleaning up after it failed: {e}"


def _install_failed(r: _Restore, p: dict, rec: dict, e: Exception) -> None:
    """Report one app Runtipi could not install and go on (#890): its data is not put back, an agent's home is."""
    msg = str(e)
    log(f"warning: {msg}; going on with the rest")
    r.journal.setdefault("install_failed", {})[rec["urn"]] = msg
    p.setdefault("not_installed", []).append({"id": rec["id"], "name": rec.get("name") or rec["id"], "message": msg,
                                              "agent": rec.get("data") == "agent"})
    r.step(kind="app_install_failed", urn=rec["urn"], message=msg[:500])
    r.save()


def _standard_owners(box: Box, r: _Restore, m: dict, apps: list[dict]) -> None:
    """A backup made in alongside mode holds the Agent Service's data as the owner's: that is who it ran as there.
    On a standard box it runs as its recipe's user, which can't use files it doesn't own (#1839): hand them over."""
    from .. import alongside, alongside_off
    if (m.get("source") or {}).get("mode") != "alongside" or box.mode() == "alongside":
        return
    for a in apps:
        store = a["urn"].partition(":")[2]
        if alongside.role_of(a["id"], list(_app_slots(a))) not in ("service", "bundle"):
            continue
        try:   # a folder only the service itself makes, so its owner is who the service ran as
            st = datafs.stat(box.runtipi_root / "app-data" / store / a["id"] / "data" / "state")
        except OSError:
            continue
        uid = str(box.runner.container_owner(st.st_uid, st.st_gid)[0])
        part = {"from": uid, "to": alongside_off.recipe_user(box.runtipi_root, store, a["id"], a["id"])
                or alongside_off.STOCK_USER}
        try:
            alongside_off.give_app(box.runtipi_root, store, a["id"], part,
                                   alongside_off.recipe_images(box.runtipi_root, store, a["id"]))
        except (SystemExit, OSError) as e:
            raise RestoreError(str(e)) from None
        r.step(kind="app_owner", urn=a["urn"])


def _files_owner(box: Box, stage: Path) -> str | None:
    """The unpacked files belong to this login, while a standard box's apps run as 1000:1000. Those are two identities
    on rootless Docker (the login is container root) and for an owner whose uid is not 1000: every app could still
    read the restored files, none could save one (#1839). Returns what went wrong, for the receipt's notes."""
    from .. import alongside_off
    if box.mode() == "alongside" or not stage.is_dir():
        return None
    try:
        uid = str(box.runner.container_owner(os.getuid(), os.getgid())[0])
        if uid != alongside_off.STOCK_USER.split(":")[0]:
            alongside_off.give([stage], {"from": uid, "to": alongside_off.STOCK_USER}, [box.appdata.image()],
                               "could not hand the restored files to the apps")
    except (SystemExit, HermesError, AppDataError, OSError) as e:
        return f"the apps may not be able to change the restored files: {e}"[:300]
    return None


def _apply(box: Box, r: _Restore, p: dict, current_agents: list[Agent], hold: restore_lock.Hold) -> None:
    m = r.journal["manifest"]
    stage = r.root / "stage"
    before = r.root / "before"
    installed = box.installed()
    r.journal["installed_before"] = {u: {"status": i.get("status")} for u, i in installed.items()}
    existing = {a.id: a for a in current_agents}
    refused_ids = {x["id"] for x in p.get("refused") or []}
    # an agent whose app is refused is not imported: its home on this box stays as it is
    targets = {a["id"]: _target_agent(box, a, existing) for a in _bundle_agents(r) if a.get("app") not in refused_ids}
    r.journal["agents"] = {k: {"home": str(a.home), "runtime": a.runtime, "urn": a.urn, "existed": k in existing,
                               "folder": str(a.folder) if a.folder else None, "main": a.main}
                           for k, a in targets.items()}
    apps = [a for a in m.get("apps", []) if a["id"] in p["install"] + p["replace"]]
    here_apps = _here_apps(box, installed)
    # Runtipi install starts containers: reject conflicts BEFORE even the first install, then check again below.
    projected = {a["urn"]: a for a in here_apps}
    projected.update({a["urn"]: a for a in apps})
    _one_agent_service(_here_apps(box, projected, [*here_apps, *apps]))
    mappings = []
    for kept in p["kept_here"]:
        if kept["slot"] != "agent-service":
            continue
        source = next(a for a in m["apps"] if a["id"] == kept["bundle"])
        dest = next(a for a in here_apps if a["id"] == kept["here"])
        if source.get("data") in DATA_KINDS:
            mappings.append((source, dest))
    if len(mappings) > 1:
        raise RestoreError("the backup has multiple Agent Service states; choose one before restoring")
    data_apps = [a for a in apps if a.get("data") in DATA_KINDS]
    replaced = list({a["urn"]: a for a in [
        *[a for a in data_apps if a["urn"] in installed], *[dest for _, dest in mappings]]}.values())
    left = _left_behind(box, m, p, installed)
    if replaced or left:
        need = sum(bundle.tree_size(box.runtipi_root / "app-data" / a["store"] / a["id"])["bytes"]
                   for a in [*replaced, *left])
        need_space(box, r.root, need + MARGIN, "the undo copies of the apps this restore replaces")
    r.save()

    r.journal["move_journal_version"] = 1
    r.save()
    # 4) set aside ------------------------------------------------------------
    # Everything the restore replaces is stopped first and only then digested: a running app keeps rewriting its
    # files (heartbeats; some rewrite their database at every start), so only a stopped box can be compared exactly.
    # undo takes its digest at the same point (put back, not yet started).
    stopped = []
    for k, a in targets.items():
        if k in existing and _stop_agent(box, a, installed):
            stopped.append(k)
    r.journal["stopped_agents"] = stopped
    r.save()
    for a in replaced:
        _stop_app(box, a["urn"])
    detail = {}
    r.journal["digest_before"] = box_digest(box, current_agents, entries=detail)
    _write_json(r.root / "digest-before.json", detail)
    r.save()
    # an app it installs too: one removed earlier can still have its user-config folder here
    alone = sorted({*installed, *(a["urn"] for a in apps)} - {a["urn"] for a in replaced})
    r.step(kind="wiring_kept", files=wiring.keep(box.runtipi_root, alone, before / "wiring"))
    vols_taken: set[str] = set()
    for a in replaced:
        log(f"app {a['id']}: keeping an undo copy")
        _snapshot_app(box, r, a)
        vols_taken.update(r.journal["steps"][-1].get("volumes") or [])
    for a in left:
        log(f"app {a['id']}: keeping an undo copy of the data it left here when it was removed")
        _snapshot_app(box, r, a, left_behind=True)
    for a in data_apps:
        if a["urn"] not in installed:
            _snapshot_volumes(box, r, a, vols_taken)
    for n in _home_entries(box.home):
        _aside(r, "wizard-os", box.home / n, before / "wizard-os" / n)
    r.step(kind="set_aside", area="wizard-os")
    for k, a in targets.items():
        if k not in existing or not a.home.is_dir():
            continue
        for rel in agentlib.movable_entries(a.home):
            _aside(r, f"agent:{k}", a.home / rel, before / "agents" / k / "home" / rel)
        if a.folder and (a.folder / "agent.json").is_file():
            _aside(r, f"agent:{k}", a.folder / "agent.json", before / "agents" / k / "agent.json")
        r.step(kind="set_aside", area=f"agent:{k}")
    if (m.get("files") or {}).get("included"):
        for n in _files_entries(r.files_root):
            _aside(r, "files", r.files_root / n, r.froot / "before" / n)
        r.step(kind="set_aside", area="files")
    aroot = box.agents_root()
    held = agentlib.root_files(aroot)
    if held or (stage / "agents-root").is_dir():
        r.journal["agents_root"] = str(aroot)
        for n in held:
            _aside(r, "agents-root", aroot / n, before / "agents-root" / n)
        r.step(kind="set_aside", area="agents-root")
    r.journal["status"] = "applying"
    r.save()

    # 5) apply ----------------------------------------------------------------
    for k, a in targets.items():
        if k not in existing:
            _prepare_agent_folder(r, k, a)
    late_refused: set[str] = set()
    # agent apps last: their compose can name what other apps bring (the Claude app's shared login volume)
    for a in sorted(apps, key=lambda x: x.get("data") == "agent"):
        if a["urn"] not in installed:
            log(f"app {a['id']}: installing this box's release")
            try:
                _install_app(box, r, a)
            except InstallFailed as e:
                _install_failed(r, p, a, e)
                continue
            # what Runtipi actually installed (the App Index's release can differ from any store copy seen before)
            v = _version_check(box, a, True, stage)
            if v["verdict"] == "refuse":
                # Runtipi installed an older release than the backup's: take it off again (undo cleans up the
                # rest), put none of the backup's data in it, and go on with the other apps
                log(v["message"])
                p["refused"].append(v)
                late_refused.add(a["urn"])
                r.step(kind="app_refused", urn=a["urn"], message=v["message"])
                try:
                    box.rt.uninstall(a["urn"])
                    box.wait_status(a["urn"], {"missing"}, timeout=900)
                    _put_left_behind_back(box, r, a["urn"])
                except RuntipiError as e:
                    p["warnings"].append(f"{a['id']}: could not uninstall the older release it got: {e}")
                except RestoreError as e:
                    p["warnings"].append(f"{a['id']}: could not put back the data it had left here ({e}); "
                                         "`wam backup undo` puts it back")
            elif v["verdict"] == "warn":
                p["warnings"].append(v["message"])
    for a in data_apps:
        if a["urn"] in late_refused or a["urn"] in r.journal.get("install_failed", {}):
            continue
        arch = stage / "apps" / a["id"] / "data.tar.gz"
        if arch.is_file():
            # user-config/ of an app this box already had is this box's wiring (alongside overrides, trusted
            # origins, ports): it stays. app/ is the installed package (compose file, config.json, wizard.md): this
            # box's release stays, so a restore never puts an older build back over it (wizard-os#91)
            parts = [x for x in APP_ROOTS if x != "app" and not (x == "user-config" and a["urn"] in installed)]
            _stop_app(box, a["urn"])
            log(f"app {a['id']}: putting its data back")
            got = _put_back(box, a["urn"], arch, parts, _path_rewrite(box, m), keep_networks=False)
            r.step(kind="app_restored", urn=a["urn"], entries=got["entries"], volumes=got["volumes"])
            arch.unlink(missing_ok=True)

    for source, dest in mappings:
        arch = stage / "apps" / source["id"] / "data.tar.gz"
        if not arch.is_file():
            raise RestoreError(f"missing Agent Service state for {source['id']}")
        _stop_app(box, dest["urn"])
        got = _put_back(box, dest["urn"], arch, ("app-data",), data_only=True)
        r.step(kind="app_data_mapped", urn=dest["urn"], source=source["id"], entries=got["entries"])
        arch.unlink(missing_ok=True)

    _standard_owners(box, r, m, [*(a for a in data_apps if a["urn"] not in late_refused), *(d for _, d in mappings)])

    # Wizard home (identity entries never come from a bundle, and the box keeps its own)
    src = stage / "wizard-os"
    if src.is_dir():
        for n in sorted(datafs.listdir(src)):
            if n in PER_MACHINE or skip_home_entry(n, (src / n).is_dir()):
                continue
            _move(src / n, box.home / n)
    _merge_back(before / "wizard-os", box.home)
    _keep_refused_secrets(before / "wizard-os", box.home, [x["id"] for x in p.get("refused") or []])
    _schedule_off_after_restore(box)
    r.step(kind="placed", area="wizard-os")

    # agents
    src = stage / "agents-root"
    if src.is_dir():
        aroot = Path(r.journal.get("agents_root") or box.agents_root())
        aroot.mkdir(parents=True, exist_ok=True, mode=0o700)
        for n in agentlib.root_files(src):
            _move(src / n, aroot / n)
        r.step(kind="placed", area="agents-root")
    agent_reports = {}
    for k, a in list(targets.items()):
        if a.urn in late_refused:
            p["agents_skipped"].append(k)
            p["agents"] = [x for x in p["agents"] if x != k]
            # only an app this box did not have is refused here, so this agent is new: nothing of it was set aside
            targets.pop(k)
            continue
        agent_reports[k] = _import_agent(box, r, k, a, existing, installed)

    notes = []
    if (m.get("files") or {}).get("included"):
        fs = r.froot / "stage"
        if why := _files_owner(box, fs):
            notes.append(why)
        for n in sorted(datafs.listdir(fs)) if fs.is_dir() else []:
            _move(fs / n, r.files_root / n)
        r.step(kind="placed", area="files")

    # 7) start and check -----------------------------------------------------
    hold.release()      # the data is in place: the watches give the started apps their networks again
    _one_agent_service(_here_apps(box, box.installed(), [*here_apps, *apps]))
    if box.after_restore is not None:
        try:
            box.after_restore(box)
        except Exception as e:  # noqa: BLE001
            notes.append(f"regenerating apps.json/skills failed: {e}")
    else:
        notes += _regenerate(box)
    health = {dest["id"]: box.app_status(dest["urn"]) for _, dest in mappings}
    failed = r.journal.get("install_failed", {})
    for a in apps:
        if a["urn"] in late_refused:
            continue
        if a["urn"] in failed:
            health[a["id"]] = "not installed"
            continue
        want_running = a.get("status") == "running"
        st = box.app_status(a["urn"])
        if want_running and st != "running":
            try:
                box.rt.start(a["urn"])
            except RuntipiError as e:
                notes.append(f"{a['id']}: start failed: {e}")
            st = box.wait_status(a["urn"], {"running"}, timeout=600)
        elif a.get("status") == "stopped" and st == "running" and a.get("data") != "agent":
            try:   # the owner had it stopped at export: keep it that way
                box.rt.stop(a["urn"])
            except RuntipiError as e:
                notes.append(f"{a['id']}: stop failed: {e}")
            st = box.wait_status(a["urn"], {"stopped"}, timeout=300)
        health[a["id"]] = st
    for k, a in targets.items():
        if a.runtime == "container" and a.urn in failed:
            notes.append(f"agent {k}: its home is {'kept, not imported' if agent_reports.get(k, {}).get('not_imported') else 'restored'}; its app {a.urn.split(':')[0]} is not installed, so it "
                         "is not started (start it again from the Agents app)")
            continue
        try:
            _start_agent(box, a)
        except (RuntipiError, HermesError) as e:
            notes.append(f"agent {k}: start failed: {e}")
    notes += [n for rep in agent_reports.values() for n in rep.get("notes") or []]
    datafs.rmtree(stage, ignore_errors=True)
    datafs.rmtree(r.froot / "stage", ignore_errors=True)
    kept = sorted(n for n in PER_MACHINE if (box.home / n).exists())
    refused = list(p.get("refused") or [])
    not_installed = list(p.get("not_installed") or [])
    not_imported = list(p.get("not_imported") or [])
    unimported = {x.get("app") for x in not_imported}
    receipt = {"ok": not refused and not not_installed and not not_imported,
               "partial": bool(refused or not_installed or not_imported), "stamp": r.stamp, "file": r.journal.get("file"), "restored_at": int(time.time()),
               "manifest": summary(m), "plan": p, "apps": health, "agents": agent_reports,
               "installed_by_restore": [s["urn"] for s in r.journal["steps"] if s["kind"] == "app_installed"],
               "kept_identity": kept, "active_at_export": m.get("active") or {},
               "schedule": "copied, off", "notes": notes, "undo": "wam backup undo",
               "activate": "wam backup activate --old-is-off",
               "refused": [{"id": x["id"], "name": x["name"], "message": x["message"], "backup": x["backup"],
                            "here": x["here"]} for x in refused],
               "not_installed": not_installed,
               "not_restored": [x["message"] for x in refused] + [
                   x["message"] + ("; its data is not put back" if not x.get("agent") else
                                   "; its agent's home is kept, not imported" if x["id"] in unimported else
                                   "; its agent's home is restored")
                   for x in not_installed] + [x["message"] for x in not_imported],
               "not_imported": not_imported}
    if refused or not_installed or not_imported:
        receipt["error"] = "partly restored: " + " ".join(receipt["not_restored"])
    r.journal["receipt"] = receipt
    r.journal["status"] = "restored"
    r.save()
    _write_json(box.home / "restores" / "last.json", {"stamp": r.stamp})


MERGE_DIRS = ("secrets", "app-tokens")


def _merge_back(held: Path, home: Path) -> None:
    """Per-app secrets and tokens of apps the backup doesn't carry (apps this box keeps) stay usable: entries of
    secrets/ and app-tokens/ missing from the bundle are copied back from the set-aside copy (copied, so the
    undo snapshot stays whole)."""
    for d in MERGE_DIRS:
        src = held / d
        if not src.is_dir():
            continue
        dst = home / d
        dst.mkdir(parents=True, exist_ok=True, mode=0o700)
        for n in sorted(datafs.listdir(src)):
            if not (dst / n).exists() and (src / n).is_file() and not (src / n).is_symlink():
                shutil.copy2(src / n, dst / n)


def _keep_refused_secrets(held: Path, home: Path, refused: list[str]) -> None:
    """A refused app keeps this box's data, so it keeps this box's secrets and app token too (a bundled DB password
    would not open this box's database): secrets/<id>[.*] and app-tokens/<id>[.*] are made what they were here."""
    for app_id in refused:
        for d in MERGE_DIRS:
            def mine(n: str) -> bool:
                return n == app_id or n.startswith(app_id + ".")
            dst = home / d
            for n in sorted(datafs.listdir(dst)) if dst.is_dir() else []:
                if mine(n) and not (held / d / n).exists():
                    _rm(dst / n)
            src = held / d
            for n in sorted(datafs.listdir(src)) if src.is_dir() else []:
                if mine(n) and (src / n).is_file() and not (src / n).is_symlink():
                    dst.mkdir(parents=True, exist_ok=True, mode=0o700)
                    _rm(dst / n)
                    shutil.copy2(src / n, dst / n)


def _schedule_off_after_restore(box: Box) -> None:
    from . import schedule
    schedule.after_restore(box)
    _maintenance_health_after_restore(box)


def _maintenance_health_after_restore(box: Box) -> None:
    """The restored maintenance/health.json describes the source box; recompute it here (wizard-os#425)."""
    try:
        import pathlib
        from .. import maintain
        maintain.refresh_health(pathlib.Path(str(box.home)))
    except Exception:  # noqa: BLE001 -- Health catches up on the next nightly run
        pass


def _regenerate(box: Box) -> list[str]:
    try:
        from .. import cli
        cli.write_registry(cli.Config(), box.rt)
        return []
    except (Exception, SystemExit) as e:  # noqa: BLE001
        return [f"regenerating apps.json/skills failed: {e}; run `wam apps`"]


def _highest_missing(path: Path, stop: Path) -> Path | None:
    """The outermost folder of `path` (below `stop`) that doesn't exist yet: what creating `path` adds."""
    path, stop = Path(path), Path(stop)
    if path.exists():
        return None
    top = path
    while top.parent != stop and top.parent != top.parent.parent and not top.parent.exists():
        top = top.parent
    return top


def _prepare_agent_folder(r: _Restore, k: str, a: Agent) -> None:
    """A new extra agent: its folder and home exist before its app is installed (so the bind mount is the owner's),
    and its small files come from the bundle (runtime.key etc. match the imported .env)."""
    if not a.folder:
        if not a.home.exists():
            a.home.mkdir(parents=True)
            r.step(kind="agent_folder_created", agent=k, path=str(a.home))
        return
    if not a.folder.exists():
        top = _highest_missing(a.folder, r.box.home)
        a.folder.mkdir(parents=True, mode=0o700)
        r.step(kind="agent_folder_created", agent=k, path=str(top or a.folder))
    fsrc = r.root / "stage" / "agents" / k / "folder"
    for n in sorted(datafs.listdir(fsrc)) if fsrc.is_dir() else []:
        if not (a.folder / n).exists():
            _move(fsrc / n, a.folder / n)
    a.home.mkdir(parents=True, exist_ok=True)


def _import_agent(box: Box, r: _Restore, k: str, a: Agent, existing: dict, installed: dict) -> dict:
    stage = r.root / "stage" / "agents" / k
    zip_in = stage / "hermes-backup.zip"
    rep: dict = {"target": a.runtime, "app": (a.urn or ":").split(":")[0] or None}
    if a.folder and (stage / "agent.json").is_file():
        meta = json.loads((stage / "agent.json").read_text())
        if isinstance(meta, dict) and meta.get("id") == k:
            _move(stage / "agent.json", a.folder / "agent.json")
    a.home.mkdir(parents=True, exist_ok=True)
    if a.runtime == "container" and a.urn and a.urn not in installed and a.urn not in \
            [s.get("urn") for s in r.journal["steps"] if s["kind"] == "app_installed"]:
        rec = next((x for x in r.journal["manifest"].get("apps", []) if x["urn"] == a.urn), None)
        if not rec:
            raise RestoreError(f"agent {k}: its app {a.urn} is neither on this box nor in the backup")
        if a.urn not in r.journal.get("install_failed", {}):
            try:
                _install_app(box, r, rec)
            except InstallFailed as e:
                _install_failed(r, r.journal["plan"], rec, e)
    if a.urn and a.urn in r.journal.get("install_failed", {}):
        rep["app_not_installed"] = r.journal["install_failed"][a.urn]
    if a.runtime == "container" and _settled_status(box, a.urn) in LIVE:
        box.rt.stop(a.urn)
        st = box.wait_status(a.urn, {"stopped"}, timeout=300)
        if st != "stopped":
            raise RestoreError(f"agent {k} did not stop (status {st}); import refused")
    # wiring: what this box's own agent home had (read from the set-aside copy)
    held = r.root / "before" / "agents" / k / "home"
    wiring = agentlib.wizard_wiring(held) if k in existing else {"present": False}
    env_lines = agentlib.wizard_env_lines(held) if k in existing else []
    filtered = r.root / "stage" / f"agent-{k}.zip"
    rep["archive"] = agentlib.check_and_filter(zip_in, filtered)
    zip_in.unlink()
    log(f"agent {k}: hermes import")
    try:
        box.runner.import_zip(a, filtered)
    except (HermesError, OSError) as e:
        if not rep.get("app_not_installed"):
            raise
        # its app did not install, so its Hermes image may not be on this box either (a failed pull): keep the
        # archive instead of stopping the whole restore part way (#890)
        return _agent_not_imported(r, k, filtered, rep, e)
    filtered.unlink(missing_ok=True)      # the archive is deleted after import
    if wiring.get("present"):
        rep["replaced_env_keys"] = agentlib.env_merge(a.home, env_lines)
    try:
        done = agentlib.in_every_home(box.runner, a, agentlib.POST_IMPORT, wiring)
    except (HermesError, OSError) as e:
        if not rep.get("app_not_installed"):
            raise
        rep["post_import_error"] = str(e)[:500]
        r.journal["plan"].setdefault("warnings", []).append(
            f"agent {k}: its home is restored, but this box's Wizard settings were not applied to it yet ({e})"[:600])
        r.step(kind="agent_imported", agent=k)
        return rep
    rep.update(done)
    rep["notes"] = agentlib.profile_notes(k, rep, agentlib.NOT_PAUSED)
    rep["wiring_kept"] = bool(wiring.get("present"))
    r.step(kind="agent_imported", agent=k)
    return rep


def _agent_not_imported(r: _Restore, k: str, archive: Path, rep: dict, e: Exception) -> dict:
    """An agent whose app did not install and whose Hermes could not run here: keep its checked archive in the
    restore folder and report it, so the rest of the restore finishes and nothing of the agent is lost (#890)."""
    kept = r.root / "not-imported" / k / "hermes-backup.zip"
    kept.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    shutil.move(str(archive), str(kept))
    msg = (f"agent {k}: its home was not imported, because its app is not installed and its Hermes could not run "
           f"here ({str(e)[:300]}); the checked archive is kept at {kept}")
    log(f"warning: {msg}")
    rep.update({"not_imported": msg, "archive_kept": str(kept)})
    r.journal["plan"].setdefault("not_imported", []).append({"agent": k, "app": rep.get("app"), "message": msg,
                                                            "archive": str(kept)})
    r.step(kind="agent_not_imported", agent=k, archive=str(kept))
    r.save()
    return rep


# ---------------------------------------------------------------- undo

def last_restore(box: Box) -> tuple[Path, dict]:
    try:
        stamp = json.loads((box.home / "restores" / "last.json").read_text())["stamp"]
        root = box.home / "restores" / stamp
        return root, json.loads((root / "journal.json").read_text())
    except (OSError, ValueError, KeyError):
        raise RestoreError("there is no restore to undo or activate on this box") from None


@datafs.with_access
def undo(box: Box) -> dict:
    try:
        with _replacing(box) as hold:
            return _undo(box, hold)
    except restore_lock.RestoreBusy as e:
        raise RestoreError(str(e)) from None
    except Exception as e:
        # Undo that stops part way leaves the box mixed: say why in the journal, which status shows.
        try:
            root, j = last_restore(box)
            if j.get("status") != "undone":
                j["undo_error"] = f"{type(e).__name__}: {e}"[:500]
                j["undo_failed_at"] = int(time.time())
                _write_json(root / "journal.json", j)
        except Exception:  # noqa: BLE001 - the original error is the one to raise
            pass
        raise


def agent_digest(a: Agent, entries: dict, only: undo_again.Scope | None = None) -> dict:
    """What moving the host Hermes into the main agent (move_agent.py) may change: that agent's home, nothing else."""
    key = f"agent/{a.id}"
    entries[key] = {}

    def skip(rel: str, is_dir: bool) -> bool:
        return agentlib.keep_in_place(rel) or only is not None and only.skips(key, rel, is_dir)
    return {key: tree_digest(a.home, skip, modes=False, entries=entries[key], hide=agentlib._keep_parent)[0]}


def _left_running(j: dict, targets: dict[str, Agent]) -> set[str]:
    """`<store>/<id>/` of the apps neither the import nor this undo stopped: they ran on and kept writing their own
    data, which no step touched, so only their connection files are compared."""
    ours = {s["urn"] for s in j.get("steps", []) if s.get("urn")} | {a.urn for a in targets.values()}
    return {"{1}/{0}/".format(*urn.split(":")) for urn, info in (j.get("installed_before") or {}).items()
            if info.get("status") in LIVE and urn not in ours}


def _comparable(box, before_detail, detail, left_running=frozenset()):
    """Both sides of a comparison without what it leaves out on purpose."""
    # Older restores fingerprinted Service lock databases. Preserve the original
    # evidence, but compare only the stable state if that is the ONLY difference.
    # No arbitrary SQLite journal or other tree is exempted.
    # The data of an app that ran on through the import and the undo (_left_running) is left out on both sides.
    def live(tree, p):
        return tree == 'runtipi/app-data' and any(p.startswith(app) and p[len(app):] not in wiring.GRANTS
                                                  for app in left_running)

    stable_before, stable = dict(before_detail), dict(detail)
    for tree in ('wizard-os', 'runtipi/app-data'):
        old, new = before_detail.get(tree, {}), detail.get(tree, {})
        stable_before[tree] = {p: v for p, v in old.items()
                               if not root_runtime_digest_path(box, p, tree) and not live(tree, p)}
        stable[tree] = {p: v for p, v in new.items() if not live(tree, p)}
    return stable_before, stable


def _undo_comparison(box, want, after, before_detail, detail, left_running=frozenset()):
    mismatch = sorted(k for k in set(want) | set(after) if want.get(k) != after.get(k))
    if before_detail is None:
        return mismatch, None
    stable_before, stable = _comparable(box, before_detail, detail, left_running)
    for tree in ('wizard-os', 'runtipi/app-data'):
        old, new = before_detail.get(tree, {}), detail.get(tree, {})
        ignored = len(stable_before[tree]) < len(old) or len(stable[tree]) < len(new)
        if ignored and tree in mismatch and tree in detail and stable_before[tree] == stable[tree]:
            mismatch.remove(tree)
    return mismatch, digest_differences(stable_before, stable)


UNDO_APP_STEPS = ("app_snapshot", "app_installing", "app_installed")


class _Again:
    """An undo that ended as `undo-failed` is run again (#1858): only what its comparison reported, and apps whose
    step did not finish, are looked at. The rest was right, and may have been used since."""

    def __init__(self, box: Box, root: Path, j: dict, targets: dict[str, Agent], before: dict, after: dict) -> None:
        self.box, self.root, self.j, self.targets, self.before = box, root, j, targets, before
        self.left_running = _left_running(j, targets)
        self.reported = undo_again.changed(*_comparable(box, before, after, self.left_running))
        self.kept: dict[str, Path] = {}         # urn -> what was in the app before this undo, kept
        steps = j.get("steps", [])
        self.left_behind = {s["urn"] for s in steps if s.get("left_behind")}
        if not j.get("undo_steps_marked"):
            undo_again.unfinished_from_notes(steps, j.get("undo_notes") or [])
            j["undo_steps_marked"] = True
        scope = undo_again.Scope(self.reported)
        self.still = undo_again.changed(before, scope.onto(before, self._digest(scope))) & self.reported
        urns = {undo_again.app_of(*x) for x in self.still} - {None}
        whole = undo_again.Scope(set(), {urn: self._stays(urn) for urn in urns})
        apps = {undo_again.app_of(*x) for x in self.still if whole.in_app(*x)}
        installed = box.installed()
        for s in steps:
            # its data goes back from the undo copy once more; an app the restore had installed is cleaned up again
            # (and gets back what it had left behind), unless the owner has installed it since
            if s.get("urn") in apps and (s["kind"] == "app_snapshot" and s.get("archive") and not s.get("left_behind")
                                         or (s.get("left_behind") or s["kind"] in ("app_installing", "app_installed"))
                                         and s["urn"] not in installed):
                s.pop("undone", None)
        self.apps = {s["urn"] for s in steps if s["kind"] in UNDO_APP_STEPS and not s.get("undone")}
        self.scope = undo_again.Scope(self.reported, {urn: self._stays(urn) for urn in self.apps})
        self.wiring_failed: set[str] = set()

    def _digest(self, scope: undo_again.Scope) -> dict:
        detail: dict = {}
        _undo_digest(self.box, self.j, self.targets, detail, only=scope)
        return detail

    def _stays(self, urn: str) -> list[str]:
        """What putting this app back leaves alone, relative to its app-data folder: agents' homes and files.
        What an app had left behind when it was removed goes back whole."""
        if urn in self.left_behind:
            return []
        app_id, store = urn.split(":")
        data = self.box.appdata.paths(store, app_id)["app-data"]
        homes = [a.home.relative_to(data).as_posix() for a in self.targets.values() if a.home.is_relative_to(data)]
        return [*self.box.appdata.keep_in_place(store, app_id), *homes]

    def put_wiring_back(self, rows: list[dict]) -> list[str]:
        """The connection files reported and still different; the others follow the apps installed by now."""
        notes = wiring.put_back(self.box.runtipi_root, [r for r in rows if self._entry(r["path"]) in self.still])
        self.wiring_failed |= {n.split(": ", 1)[0] for n in notes}
        return notes

    @staticmethod
    def _entry(path: str) -> tuple[str, str]:
        part, rel = path.split("/", 1)
        return f"runtipi/{part}", rel

    def agents_to_stop(self) -> dict[str, Agent]:
        """The agents whose home lies in the folder of an app that is put back."""
        folders = [self.box.appdata.paths(urn.split(":")[1], urn.split(":")[0])["app-data"] for urn in self.apps]
        return {k: a for k, a in self.targets.items() if any(a.home.is_relative_to(f) for f in folders)}

    def keep(self, s: dict, notes: list[str]) -> None:
        """Before an app (stopped) or volume is put back or removed: an archive of what is there now, named in the
        output, since the owner may have used it after the last undo."""
        urn = s["urn"]
        app_id, store = urn.split(":")
        data = self.box.appdata
        only_volumes = s["kind"] == "volume_snapshot"
        if urn in self.kept or not only_volumes and not any(p.is_dir() for p in data.paths(store, app_id).values()):
            return
        out = self.root / "since-undo" / f"{app_id}-{_now_stamp()}.tar.gz"
        try:
            # also the volumes an undo copy brings back that the app's compose file no longer names
            named = {v for x in self.j["steps"] if x.get("urn") == urn for v in x.get("volumes") or []}
            volumes = sorted({v for v in named if data.volume_exists(v)}
                             | set([] if only_volumes else data.volumes(store, app_id)))
            if only_volumes and not volumes:
                return
            need = data.volume_bytes(volumes) + (0 if only_volumes else bundle.tree_size(
                data.paths(store, app_id)["app-data"])["bytes"])
            need_space(self.box, self.root, need + MARGIN, f"a copy of what is in {app_id} now")
            _mkdir_durable(out.parent)
            if only_volumes:
                data.archive_volumes(volumes, out)
            else:
                data.archive(store, app_id, out, volumes=volumes, whole=urn in self.left_behind)
        except (AppDataError, SpaceError) as e:
            raise RestoreError(f"nothing of it was replaced, because what is in it now could not be kept: {e}") from None
        self.kept[urn] = out
        notes.append(f"{app_id}: what was in it since the last undo was replaced; a copy is kept in {out}")

    def compare(self, notes: list[str]) -> dict:
        """The state before the import with everything still open as it is now. A reported difference that no copy
        can put back (the original itself was moved into place), or in an app the owner has installed again since, is
        told and then left as it is."""
        now = self.scope.onto(self.before, self._digest(self.scope))
        left: dict[str, dict] = {}
        wiring_failed = {self._entry(p) for p in self.wiring_failed}
        for tree, path in undo_again.changed(*_comparable(self.box, self.before, now, self.left_running)):
            if self.scope.in_app(tree, path) or (tree, path) in wiring_failed:
                continue
            left.setdefault(tree, {})[path] = now[tree].pop(path, None)
            if path in self.before.get(tree, {}):
                now[tree][path] = self.before[tree][path]
        if left:
            was = {t: {p: self.before[t][p] for p in ps if p in self.before.get(t, {})} for t, ps in left.items()}
            is_now = {t: {p: v for p, v in ps.items() if v is not None} for t, ps in left.items()}
            found = digest_differences(was, is_now)
            self.j["undo_left_as_is"] = found
            notes.append("left as they are now (there is no copy to put back, or the app was installed again since): "
                         + ", ".join(_difference_rows(self.box, found["where"])))
        return now


def _undo(box: Box, hold: restore_lock.Hold | None = None) -> dict:
    root, j = last_restore(box)
    if j.get("status") == "undone":
        raise RestoreError(f"the last restore ({j['stamp']}) was already undone")
    if j.get("status") == "staging":
        raise RestoreError("the last restore never changed anything")
    stamp = j["stamp"]
    files_root = box.files_root()
    froot = files_root / RESTORE_DIR / stamp
    before, undone = root / "before", root / "undone"
    steps = j.get("steps", [])
    areas = {s["area"] for s in steps if s["kind"] == "set_aside"}
    notes = []
    targets = {k: Agent(k, v.get("main", False), Path(v["home"]), v["runtime"], v.get("urn"),
                        Path(v["folder"]) if v.get("folder") else None) for k, v in (j.get("agents") or {}).items()}
    again = None
    if j.get("status") == "undo-failed":
        reports = [root / "digest-before.json", root / "digest-after.json"]
        if all(p.is_file() for p in reports):       # restores older than these files are undone from the start again
            again = _Again(box, root, j, targets, *(json.loads(p.read_text()) for p in reports))
    j["undo_steps_marked"] = True

    def finished(*done: dict) -> None:
        for step in done:
            step["undone"] = True
        _write_json(root / "journal.json", j)

    # stop the restored agents
    stopping = targets if again is None else again.agents_to_stop()
    for k, a in stopping.items():
        try:
            if a.runtime == "host":
                if not box.runner.gateway(a, "stop"):
                    raise RestoreError(f"agent {k} did not stop; Undo has not moved any trees")
            elif _settled_status(box, a.urn) in LIVE:
                # a container agent left up keeps writing its home while it is put back, and its restart policy
                # re-creates a removed home: every live state is stopped, "starting" included
                box.rt.stop(a.urn)
                st = box.wait_status(a.urn, {"stopped"}, timeout=300)
                if st != "stopped":
                    raise RestoreError(f"agent {k} did not stop (status {st}); Undo has not moved any trees")
        except (RuntipiError, HermesError) as e:
            raise RestoreError(f"agent {k} did not stop; Undo has not moved any trees: {e}") from e
    # Agent homes can be nested inside kept app data. Recover interrupted app
    # swaps BEFORE tree Undo recreates that live path and masks .wizard-old.
    for s in j["steps"]:
        if s["kind"] == "app_snapshot" and not s.get("undone"):
            app_id, store = s["urn"].split(":")
            try:
                box.appdata.recover_swaps(store, app_id)
            except AppDataError as e:
                raise RestoreError(f"{s['urn']}: interrupted app swap needs recovery before Undo: {e}") from e
    if again is not None:
        pass        # that undo compared the box, so it had moved every tree back; they are in use again since
    elif j.get("move_journal_version") == 1:
        _undo_journaled_trees(box, root, j, targets, files_root, froot)
    else:
        # Wizard home
        if "wizard-os" in areas:
            for n in _home_entries(box.home):
                _move(box.home / n, undone / "wizard-os" / n)
            for n in sorted(datafs.listdir(before / "wizard-os")) if (before / "wizard-os").is_dir() else []:
                _move(before / "wizard-os" / n, box.home / n)
        # agents
        for k, a in targets.items():
            if f"agent:{k}" in areas:
                for rel in agentlib.movable_entries(a.home):
                    _move(a.home / rel, undone / "agents" / k / "home" / rel)
                held = before / "agents" / k / "home"
                for rel in _walk_back(held):
                    _move(held / rel, a.home / rel)
                if (before / "agents" / k / "agent.json").is_file() and a.folder:
                    if (a.folder / "agent.json").exists():
                        _move(a.folder / "agent.json", undone / "agents" / k / "agent.json")
                    _move(before / "agents" / k / "agent.json", a.folder / "agent.json")
        if "agents-root" in areas and j.get("agents_root"):
            aroot = Path(j["agents_root"])
            for n in agentlib.root_files(aroot):
                _move(aroot / n, undone / "agents-root" / n)
            for n in agentlib.root_files(before / "agents-root"):
                _move(before / "agents-root" / n, aroot / n)
        # files
        if "files" in areas:
            for n in _files_entries(files_root):
                _move(files_root / n, froot / "undone" / n)
            fb = froot / "before"
            for n in sorted(datafs.listdir(fb)) if fb.is_dir() else []:
                _move(fb / n, files_root / n)
    # apps: uninstall what the restore installed, put back what it replaced
    done = {s["urn"] for s in steps if s["kind"] == "app_installed"}
    for s in reversed(steps):
        if s["kind"] in ("app_installed", "app_installing") and not s.get("undone") \
                and (s["kind"] == "app_installed" or s["urn"] not in done):
            told = len(notes)
            # app_status also returns "missing" for API errors: require a successful installed-list read
            # before removing an orphan's compose project or folders.
            try:
                missing = s["urn"] not in box.installed()
            except (RuntipiError, OSError) as e:
                notes.append(f"{s['urn']}: cannot confirm Runtipi record; skipped uninstall/cleanup: {e}")
                continue
            if again is not None:
                try:
                    _stop_app(box, s["urn"])
                    again.keep(s, notes)
                except (RuntipiError, RestoreError) as e:
                    notes.append(f"{s['urn']}: not removed: {e}")
                    continue
                told = len(notes)
            if missing:
                notes.append(f"{s['urn']}: missing from Runtipi; skipped uninstall, cleaning restore leftovers")
                told = len(notes)
                try:
                    aid, st = s["urn"].split(":")
                    box.appdata.remove_missing_app(st, aid)
                except AppDataError as e:
                    notes.append(f"{s['urn']}: leftover cleanup failed: {e}")
            else:
                log(f"uninstalling {s['urn']} (installed by the restore)")
                try:
                    box.rt.uninstall(s["urn"])
                    st = box.wait_status(s["urn"], {"missing"}, timeout=900)
                    if st != "missing":
                        notes.append(f"{s['urn']}: uninstall failed: it is still {st}")
                except RuntipiError as e:
                    notes.append(f"{s['urn']}: uninstall failed: {e}")
            # Runtipi's uninstall keeps user-config/; the restore brought it, so it goes too
            uc = Path(s["user_config_new"]) if s.get("user_config_new") else None
            if uc and (uc.exists() or uc.is_symlink()):
                try:
                    box.appdata.remove_runtipi_path(uc)       # put there as root (the bundle's owners)
                except AppDataError as e:
                    notes.append(f"{s['urn']}: could not remove {uc}: {e}")
            if s.get("package_placed"):
                try:
                    st, aid = s["urn"].split(":")[1], s["urn"].split(":")[0]
                    box.appdata.remove_package(st, aid)
                except AppDataError as e:
                    notes.append(f"{s['urn']}: could not remove the package the restore placed: {e}")
            if len(notes) == told:
                finished(*(x for x in steps if x.get("urn") == s["urn"]
                           and x["kind"] in ("app_installing", "app_installed")))
    # folders the restore made for new agents go only after their apps are uninstalled: a container still up
    # would re-create its bind-mounted home as soon as the folder moved
    for s in steps:
        if s["kind"] == "agent_folder_created" and not s.get("undone"):
            if Path(s["path"]).exists() or Path(s["path"]).is_symlink():
                _move(Path(s["path"]), undone / "agent-folders" / s["agent"] / Path(s["path"]).name)
            finished(s)
    for s in steps:
        if s.get("undone"):
            continue        # put back by an undo that then stopped or failed
        if s["kind"] in ("app_snapshot", "volume_snapshot") and s.get("archive"):
            log(f"putting back {s['urn']}" + (" (its volumes)" if s["kind"] == "volume_snapshot" else ""))
            try:
                if s.get("left_behind"):
                    _confirm_uninstalled(box, s["urn"])
                elif s["kind"] == "app_snapshot":
                    _stop_app(box, s["urn"])
                if again is not None:
                    again.keep(s, notes)
                _put_back(box, s["urn"], Path(s["archive"]),
                          APP_ROOTS if s["kind"] == "app_snapshot" else ("volumes",),
                          whole=bool(s.get("left_behind")))
                finished(s)
            except (RuntipiError, RestoreError) as e:
                notes.append(f"{s['urn']}: putting back its undo copy failed: {e}")
        elif s["kind"] == "app_snapshot" and s.get("backup"):   # a journal from before appdata.py
            try:
                box.rt.restore_backup(s["urn"], s["backup"])
                box.wait_status(s["urn"], set(), timeout=3 * 3600, not_in={"restoring"})
                box.rt.delete_backup(s["urn"], s["backup"])
                finished(s)
            except RuntipiError as e:
                notes.append(f"{s['urn']}: restore of the snapshot failed: {e}")
    for s in steps:
        if s["kind"] == "wiring_kept":
            notes += again.put_wiring_back(s["files"]) if again else wiring.put_back(box.runtipi_root, s["files"])
    # compare now, before anything starts again and rewrites its files (import digested at the same point)
    want = j.get("digest_before") or {}
    if again is None:
        detail = {}
        after = _undo_digest(box, j, targets, detail, owners=(root / "digest-before.json").is_file())
    else:
        detail = again.compare(notes)
        after = {**want, **{tree: "changed" for tree, _ in undo_again.changed(again.before, detail)}}
    _write_json(root / "digest-after.json", detail)
    detail_before = root / "digest-before.json"
    mismatch, differences = _undo_comparison(box, want, after,
                                             json.loads(detail_before.read_text()) if detail_before.is_file() else None,
                                             detail, _left_running(j, targets))
    if hold is not None:
        hold.release()
    # start what ran before
    was = j.get("installed_before") or {}
    for urn, info in was.items():
        if info.get("status") == "running" and box.app_status(urn) != "running":
            try:
                box.rt.start(urn)
            except RuntipiError as e:
                notes.append(f"{urn}: start failed: {e}")
    for k in j.get("stopped_agents") or []:
        a = stopping.get(k)
        if a and a.runtime == "host":
            box.runner.gateway(a, "start")
    if box.after_restore is not None:
        try:
            box.after_restore(box)
        except Exception as e:  # noqa: BLE001
            notes.append(f"regenerating apps.json failed: {e}")
    else:
        notes += _regenerate(box)
    j["status"] = "undo-failed" if mismatch else "undone"
    if not mismatch:
        j["undone_at"] = int(time.time())
        try:
            host_schedules.give_back(box, j, lambda: _write_json(root / "journal.json", j))
        except (OSError, ValueError) as e:
            notes.append(f"the schedules of the old Hermes are still paused ({e}); the next nightly maintenance tries again")
    j["undo_digest_match"] = not mismatch
    j["undo_differences"] = differences
    j["undo_notes"] = notes
    _write_json(root / "journal.json", j)
    # A mismatched undo remains retryable, with every recovery copy retained.
    if not mismatch:
        datafs.rmtree(root / "stage", ignore_errors=True)
        datafs.rmtree(froot / "stage", ignore_errors=True)
        datafs.rmtree(undone, ignore_errors=True)
        datafs.rmtree(before, ignore_errors=True)
        datafs.rmtree(froot, ignore_errors=True)
        for p in (files_root / RESTORE_DIR,):
            try:
                p.rmdir()
            except OSError:
                pass
    out = {"ok": not mismatch, "stamp": stamp, "digest_match": not mismatch, "mismatch": mismatch,
           "differences": differences, "notes": notes, "kept": None if not mismatch else str(undone)}
    if mismatch:
        out["error"] = _undo_error(box, mismatch, differences, notes, root)
    return out


def _undo_digest(box: Box, j: dict, targets: dict[str, Agent], entries: dict, *, owners=True, only=None) -> dict:
    """The box as it is now, seen the way this restore's `digest_before` was taken."""
    if j.get("kind") == "agent-move":
        return agent_digest(targets[MAIN_AGENT], entries, only)
    current = [a for a in box.agents() if a.id in targets or a.runtime == "host"]
    return box_digest(box, current, entries=entries, owners=owners, only=only)


def _undo_error(box: Box, mismatch: list[str], differences: dict | None, notes: list[str], root: Path) -> str:
    """What `wam backup undo` says when the box is not exactly as before: which apps differ, and what to do."""
    where = (differences or {}).get("where") or dict.fromkeys(mismatch, 0)     # no per-file record: tree names only
    return "\n".join([
        "the previous Wizard was put back, but it is not exactly as it was before the import. Different in:",
        *("  " + x for x in _difference_rows(box, where)), *("note: " + x for x in notes),
        f"The copies are kept, and {root / 'journal.json'} lists the files. Run `wam backup undo` to try again: it puts "
        "only these back once more, keeps a copy of what is in them by then, and leaves everything else alone."])


def _difference_rows(box: Box, where: dict[str, int]) -> list[str]:
    """`<app or part of the Wizard>: <n> changed`, most changes first."""
    names = {k: v.get("name") or k for k, v in box.registry_rows().items()}
    parts = {"wizard-os": "Wizard's settings", "files": "Files", "runtipi/app-data": "app data",
             "runtipi/user-config": "app settings", "runtipi/apps": "installed apps"}

    def label(key: str) -> str:
        if key.startswith("app:"):
            app_id = key[len("app:"):]
            return f"{names[app_id]} ({app_id})" if names.get(app_id, app_id) != app_id else app_id
        return f"agent {key[len('agent/'):]}" if key.startswith("agent/") else parts.get(key, key)
    return [label(k) + (f": {n} changed" if n else "") for k, n in sorted(where.items(), key=lambda x: (-x[1], x[0]))]


def _walk_back(held: Path) -> list[str]:
    """Entries to move back into an agent home: top-level ones, descending into folders that exist in the home
    because they hold kept per-machine entries (plugins/)."""
    out = []

    def walk(d: Path, prefix: str) -> None:
        for n in sorted(datafs.listdir(d)) if d.is_dir() else []:
            rel = prefix + n
            if agentlib._keep_parent(rel) and (d / n).is_dir():
                walk(d / n, rel + "/")
            else:
                out.append(rel)
    walk(held, "")
    return out


# ---------------------------------------------------------------- activate

def _original_gateway(box: Box, manifest: dict, kind: str | None = None) -> str | None:
    """The host Hermes home this restore's main agent came from, when its gateway still runs on this box."""
    home = None if box.mode() == "alongside" else host_schedules.original_home(box, manifest, kind)
    if not home:
        return None
    try:
        raw = Path(home, "gateway.pid").read_text().strip()
        pid = int(json.loads(raw)["pid"]) if raw.startswith("{") else int(raw)
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
    except (OSError, ValueError, KeyError, TypeError):
        return None   # no pid file, or a process that is gone
    return home if b"hermes" in cmd and b"gateway" in cmd else None


@datafs.with_access
def activate(box: Box, old_is_off: bool) -> dict:
    if not old_is_off:
        raise RestoreError("confirm the old Wizard is off first: run `wam backup activate --old-is-off` "
                           "(both copies answering messages or running jobs would double everything)")
    root, j = last_restore(box)
    if j.get("status") != "restored":
        raise RestoreError(f"the last restore is {j.get('status')}; nothing to activate")
    if j.get("activated_at"):
        raise RestoreError("this restore was already activated")
    original = _original_gateway(box, j.get("manifest") or {}, j.get("kind"))
    if original:
        raise RestoreError(f"the Hermes this Wizard was moved from still runs on this same server ({original}): two "
                           "gateways would answer and run every job twice. Run `wizard unlink`, `hermes gateway stop` "
                           "and `hermes gateway uninstall` (so it stays off after a reboot; its files are kept), then "
                           "`wam backup activate --old-is-off` again")
    _one_agent_service(_here_apps(box, box.installed(), (j.get("manifest") or {}).get("apps", [])))
    active = (j.get("manifest") or {}).get("active") or {}
    out = {"ok": True, "stamp": j["stamp"], "agents": {}, "schedule": False, "notes": []}
    if box.mode() != "alongside":       # before the same schedules start here (wizard-os#2081)
        try:
            out["host_schedules_paused"] = host_schedules.retire(box, j, lambda: _write_json(root / "journal.json", j))
        except (OSError, ValueError) as e:
            raise RestoreError(f"the schedules of the old Hermes could not be paused ({e}), so they could run twice; "
                               "nothing was activated. Run this command again when that is solved") from None
    for k, v in (j.get("agents") or {}).items():
        want = (active.get("agents") or {}).get(k) or {"messaging": [], "cron": []}
        a = Agent(k, v.get("main", False), Path(v["home"]), v["runtime"], v.get("urn"),
                  Path(v["folder"]) if v.get("folder") else None)
        rep = agentlib.in_every_home(box.runner, a, agentlib.ACTIVATE, want)
        out["agents"][k] = rep
        out["notes"] += agentlib.profile_notes(k, rep, "its schedules and messaging were not all turned on")
        try:
            if a.runtime == "host":
                box.runner.gateway(a, "restart")
            else:
                box.rt.restart(a.urn)
        except (RuntipiError, HermesError) as e:
            out["notes"].append(f"agent {k}: restart: {e}")
    for urn in sorted({s["urn"] for s in j.get("steps", []) if s["kind"] == "app_data_mapped"}):
        if box.app_status(urn) != "running":
            box.rt.start(urn)
    if active.get("schedule"):
        from . import schedule
        out["schedule"] = schedule.enable(box)["enabled"]
    j["activated_at"] = int(time.time())
    j["activation"] = out
    _write_json(root / "journal.json", j)
    return out


__all__ = ["verify", "verify_stream", "import_bundle", "check_can_import", "SETTLED", "undo", "activate", "RestoreError", "SpaceError", "human"]
