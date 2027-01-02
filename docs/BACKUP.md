# Wizard backup and move

**Status:** v1 contract; engine `wam backup` in this repo (`wam/backup/`). Tests: `python3 -m pytest tests/test_backup_*.py`.

One encrypted file holds a whole Wizard. The same file backs a Wizard up, restores it onto a fresh install, and moves
it to another machine (VPS ↔ Mac app ↔ home machine). Every Wizard host runs the same Linux stack (the Mac app's VM is
provisioned by the same `os.sh`), so one engine serves all of them; the Mac app only carries the file in and out.

## What the owner sees

- **Back up now / Move this Wizard**: produces `<name>-<YYYYMMDD-HHMMSS>.wizardbackup`. On a Mac: menu
  **Wizard → Back Up This Wizard…** (save panel). On Linux/VPS: `wam backup export` (the Settings panel calls the same).
- **Restore or move a Wizard here**: pick the file, enter the key. The whole file is checked first; nothing changes if
  it is damaged, cut short or the key is wrong. The current Wizard is set aside so **Undo last restore** puts it back.
- **Paused until you switch over**: a restored Wizard arrives with every agent's scheduled jobs paused, messaging
  (Telegram, Slack, ...) off and scheduled backups off, so it never runs alongside the original.
  **Make this my active Wizard** turns back on exactly what was on at export, after the owner confirms the old one
  is off.
- **Scheduled backups**: off-machine into an encrypted restic repository on any S3-compatible storage (Cloudflare R2,
  AWS S3, Backblaze B2, MinIO), an SFTP server or a local/external folder; daily by default; only changes upload
  after the first run; keeps 7 daily, 4 weekly and 6 monthly snapshots; checked after every run and read back
  weekly.
- **Backup health in Home › Resources** (wizard-ux#1743, on for everyone, `wam/backup_health.py`): with
  scheduled backups on, Health has a Backup row built from `backup-status.json` (green: last backup, checked, kept;
  amber: older than 36 h, not checked, or warnings in plain words; red: older than 48 h, failed, or never succeeded;
  7x the ages on a weekly schedule; a run that stopped itself for low disk reads "Last backup 20h ago, stopped for
  low disk on 8 Dec" with the free/kept numbers, green while the last good backup is recent, #1492), read by the shell at `store-install/_backup-health` (owner only). While the last backup left the main agent out (#885), a Main agent row offers **Include it**: the #960 disk
  estimate with the host Hermes counted in, then `wam alongside` only when it fits; otherwise it says how much is
  needed and free. The first run that leaves it out sends one Notifications message (link: `?view=backup-health`);
  it is sent again only after a backup included it in between.

## Interrupted restores and Undo

Before any destructive change, the engine publishes the restore journal pointer. Each Wizard-home, agent-home,
agent metadata, Files and agent-root rename has a durable pending intent and a completion record, with the journal
and rename-parent directories flushed to disk. Undo reconciles a pending move from the actual source/destination
locations, including a process that died between rename and its completion record. An interrupted area restores
only the entries actually moved; it never sets aside untouched entries. Undo's own move plan is persisted once,
so retrying a partial Undo does not set aside already restored originals.

A digest mismatch is **not** a completed Undo: status remains `undo-failed`, `undo_failed` is true, recovery copies
are retained, and `wam backup undo` finishes it when run again. Success alone marks `undone` and removes temporary
recovery data. A cross-filesystem set-aside is refused without copying/deleting the
original: atomically renaming that agent home requires its undo staging to be on the same filesystem.

Regression coverage: `tests/test_backup_move_journal.py` injects failure immediately before and after every move
position across all four areas, interrupts successive Undo moves, bypasses exception handlers with a hard process
exit during the secrets move, and checks retry after a digest mismatch. These are disposable fake-box tests; a
fresh-box Mac/Linux acceptance run is still required before release.

## The key

The owner holds the key; the box never sends anything readable off the machine.

- **Recovery key** (default): 32 random bytes shown once as `WZRK-XXXX-XXXX-…` (base32, with a checksum so a typo is
  reported as a typo, not as a wrong key). The owner saves it (password manager / printed). Scheduled backups need it
  on the box: it is stored 0600 in `~/.wizard-os/secrets/backup-key.json` (the box already holds the data in clear).
- **Passphrase** (optional, e.g. for a one-off move): scrypt-derived (n = 2^17 written; a file asking for more than
  2^18 is refused as damaged before any key-derivation work).
- A file can carry both slots; either opens it. Keys and passphrases are never printed, logged or put on a command
  line; the CLI reads them from a TTY prompt, `--key-file`, or the `WIZARD_BACKUP_KEY` / `WIZARD_BACKUP_PASSPHRASE`
  environment for automation.

## File format v1

```
magic        b"WIZBAK\x00\x01"                       8 bytes
header_len   uint32 big-endian
header       UTF-8 JSON (below)
header_mac   32 bytes HMAC-SHA256(HKDF(file_key, "wizard-backup header"), magic|header_len|header)
chunks       AES-256-GCM, 1 MiB plaintext each; nonce = nonce_prefix(7) | counter uint32 BE | last(1)
             key = HKDF(file_key, salt=nonce_prefix, info="wizard-backup payload")
             the final chunk has last=1 (it may be empty); no bytes may follow it
```

Header (deliberately says nothing about the contents):

```json
{"format": 1, "cipher": "aes-256-gcm-stream", "chunk": 1048576, "nonce_prefix": "<b64>",
 "slots": [{"kind": "recovery", "key_id": "<first 8 hex of sha256(HKDF(key,'id'))>", "salt": "<b64>", "nonce": "<b64>", "wrapped": "<b64>"},
           {"kind": "passphrase", "kdf": "scrypt", "n": 131072, "r": 8, "p": 1, "salt": "<b64>", "nonce": "<b64>", "wrapped": "<b64>"}]}
```

`file_key` is 32 random bytes per file, wrapped per slot with AES-256-GCM (AAD = magic). A wrong key fails the unwrap;
a changed header fails the MAC; a changed, reordered, dropped or appended chunk fails GCM or the last-chunk rule.

Crypto: AES-256-GCM from the system OpenSSL `libcrypto` (always present: Python's `ssl` links it) through `ctypes`, or
`cryptography` when importable; scrypt from `hashlib`. No new dependency.

## What travels / what re-enrols (box moves)

A backup moves owner data, **not another machine's identity**. This table is also
the small-group release's checklist; "paused" is not a blanket guarantee that
every possible background process is fenced.

| State | Travels in the encrypted backup | Arrival / owner action |
| --- | --- | --- |
| Settings, app data, grants and owner Files | Wizard home entries, checked app archives and the opaque Files tree (unless `--no-files`) | Restored; this box keeps its installed release and wiring. Undo retains the pre-import state. External/interpolated Docker volumes and host folders outside captured roots do **not** travel. |
| Bring your Hermes: alongside | Host Hermes home selected by `alongside.json`, through stock `hermes backup`; its main agent maps to this box's main agent | `alongside.json` and `linked.json` do **not** travel. Install/link the destination's own Hermes first if it should remain alongside. Otherwise restore targets its container agent; it does not install a host Hermes binary. |
| Bring your Hermes: linked configuration | Owner config, skills, memory and stock-backup chats; non-Wizard environment values | Destination Wizard config and `API_SERVER_*` / `WIZARD_*` / `HERMES_DASHBOARD*` wiring win. Runtime, code, services, symlinks and external login folders are not a portable host clone. Re-link/re-grant host shares. |
| Hermes cron | `cron/jobs.json` in each stock Hermes archive, the main home's and each named profile's (`profiles/<name>/`) | Imported jobs paused in every profile; `activate --old-is-off` resumes only job IDs active at export, and leaves a one-time job whose time passed meanwhile. Completed/already-paused jobs stay off. When the backup came from a host Hermes on this same box, `activate` first pauses the jobs there; `undo` gives them back (wizard-os#2081). |
| Wizard scheduler / run queue | Default `state/wizard-mobile/schedules.sqlite3` and `run-queue.sqlite3` under the captured Hermes home travel through stock backup (neither `state/` nor `.sqlite3` is excluded). `.sqlite3` files/sidecars are copied as files, not the stock `.db` SQLite snapshot path. | **Known limitation:** no scheduler-specific SQLite checkpoint, occurrence reconciliation or pause-on-arrival. Custom `WIZARD_SCHEDULER_STATE_PATH` / `WIZARD_RUN_QUEUE_STATE_PATH` outside captured roots do not travel. Stop the source Service before export, keep it off, and keep the destination Service stopped/offline until inspecting/recreating schedules. Hermes cron pause does not fence Wizard schedules or pending runs. |
| AI logins / refresh tokens | Logins in a stock Hermes archive or captured app-data / declared non-external named volume | **Known limitation:** agents and ordinary connection apps can start before activation; login refresh is not fenced by `--old-is-off`. Shut down/disconnect the source after export **before import** and leave it off, or keep the destination offline/stopped until exclusive refresh handover. Re-authenticate host/external logins not captured, or if the provider invalidates the transferred session. `activate` is not a refresh-token lock. |
| Scheduled backups | `backup.json`, repository key and stored S3 credentials | Copied **off**, new box ID; enable after the old box is off. Local-path targets need a destination mount; SFTP SSH keys/config and environment-only S3 credentials must be provisioned again. History/status is regenerated. |
| Tailscale / phone access | No host Tailscale node identity or daemon state | Enrol the destination through Setup, re-authorize phone access and use its new URL. Copied settings do not confer tailnet membership. Do not copy `/var/lib/tailscale`. |
| Local Wizard identity / install | No API/MCP token, operator login, agent SSH keys, release pins or link metadata | Kept from the destination installation. GitHub/other host-only credentials and external mounts need fresh authorization. |

For an initial tester moving an existing box: stop its Wizard Service to quiesce
scheduler SQLite, export, power off/disconnect the old box, import on the new box,
inspect data and schedules, re-enrol Tailscale and any external login/share, then
`wam backup activate --old-is-off`. Keep the destination offline during import
if it already has schedules/pending runs. Retain the old box and recovery key
until verification succeeds. For rollback, stop the new copy before starting
the old one. This is **not** an online clone or seamless scheduler/login failover.

## Inside: a tar stream

| Entry | What |
|---|---|
| `manifest.json` (first) | format, created_at, source (`arch`, `os`, `mode`: `full` / `alongside`, Wizard versions: wam commit, Runtipi version, Agent Service/shell version), `agents[]`, `apps[]`, `files` totals, `active` (which cron jobs, messaging platforms and backup schedule were on; an import fills an agent's empty record in from its archive, because scheduled backups made before #1854 recorded nothing). No secrets. |
| `wizard-os/…` | The Wizard home (`~/.wizard-os`): settings, launcher, subjects, routes, app bindings, grants, devices, links/aliases, app secrets. Excluded: caches, `*.bak*`, regenerated `skills/` and `apps.json`, agent homes (captured below), and per-machine identity (`api-token`, `mcp-token`, `runtipi-operator.json`, `agent-runtime/`). |
| `agents/<id>/agent.json`, `agents/<id>/hermes-backup.zip`, `agents/<id>/folder/…` | Every agent. The home is captured with stock `hermes backup` (SQLite backup API, Hermes' own excludes). The main agent is `hermes` whether it is the box's Runtipi `hermes-agent` app (full) or the host Hermes (alongside). Extra agents also carry their small Wizard files (`runtime.key`, `gateway.key`, `service-state.json`, `package/`; not `home/` or `upload-staging/`) so a new agent's keys match its imported `.env`. Credentials stay inside the encrypted file. |
| `agents-root/…` | The Agent Service's own files beside the agent folders: agent-data grants (`.agent-grants.json`), the main agent's app choices (`.main-agent.json`), the apps already offered to agents (`.apps-seen.json`). Plain top-level files only; temporary and lock files stay. Import sets this box's aside and undo puts them back. |
| `apps/<id>/app.json`, `apps/<id>/package/…`, `apps/<id>/data.tar.gz` | Every installed app: its `apps.json` row (repo, commit, version, urn), Runtipi's status/version and install form, the exact Runtipi package installed on the box (`runtipi/apps/<store>/<id>`), and its data (`app-data/` + `app/` + `user-config/`, plus `volumes/<name>/` for each named Docker volume its compose file declares, such as an AI account login), archived as root by a one-off container of the App Manager's own image with the app stopped through Runtipi and started again as soon as its data is read (#1567: never waiting on the `docker run` client, which is stopped when it has not exited 3 minutes after a complete stream). An app stays stopped at most 2 minutes per GB of its data (at least 30 minutes): past that it is started again, the backup holds `apps/<id>/data-missing.json` instead of its data (a restore treats it as "no data in this backup"), the other apps go on, and the owner gets one Notifications note (`archive_timeouts` in the status). Owners, modes, hard links and symlinks that stay inside their folder are kept; sockets and links leaving the folder are skipped and listed in the export result. (Not Runtipi's per-app backup: on a real box it silently drops data after the first socket, skips paths containing `backups`, and its restore refuses archives with symlinks, so an app with a model cache could never come back.) The Agent Service's archive leaves out its `agents/` folder (each agent travels as an agent) and its MCP token (this box's). Agent apps (`hermes-agent`, `agent-<id>`) carry no data archive: their home is the agent's `hermes-backup.zip`. |
| `files/…` | The owner's files (Runtipi `media/`), one opaque tree. No layout is assumed. |
| `checksums.json` (last) | sha256 and size of every entry, entry count, total bytes. |

Tar members must be regular files or directories with relative, `..`-free names; links, devices and FIFOs are
refused.

## Import (restore / move)

1. **Unlock**: read header, unwrap with the key. Wrong key or bad MAC → refused; nothing touched.
2. **Verify and stage**: decrypt the whole stream into a staging folder on the same filesystem as each destination,
   checking members, hashing every file and comparing with `checksums.json`; require the final chunk. Check free space
   from the manifest first. Any failure → staging deleted, refused; the live Wizard was never touched.
3. **Plan**: compare manifest with this box (mode, installed apps, image architectures). Report what will change.
   **Never a downgrade** (wizard-os#91): a restore keeps the owner's data exactly and runs it on this box's current
   release of each app. When an app's backup is from a *newer* release than this box offers, that app is refused:
   it is not installed, its data is not put back and this box's copy (data, wiring, secrets) stays as it is, so the
   owner can update the box and restore again. Every other app goes on. Versions are wizard.md versions compared as
   upstream semver first, then the `-wizardN` patch number (`2.63.23-wizard1` < `-wizard2` < `2.64.0`). An app whose
   version cannot be parsed is the same release when the commit matches; otherwise it is restored with a warning
   (an unknown version never blocks). An app Runtipi installs from the App Index is checked again after install and
   uninstalled if it came in older. The result then has `"partial": true`, `refused[]` and `not_restored[]`
   (e.g. "Files not restored: your backup is from Files 2.64.0, newer than this box's 2.63.23. Update this box, then
   restore again."), and `wam backup import` exits 3.
   **One app that will not install** (wizard-app-manager#890): Runtipi deletes an app's row when its install job
   fails, so `missing` after the install call ends the wait at once (it used to wait 30 minutes and then stop the
   whole restore part way). That app is listed in `not_installed[]` and `not_restored[]` with Runtipi's last error
   line for it, its data is not put back, and everything else goes on (exit 3). An agent app that fails still gets
   its agent's home imported (chats, memory, paused jobs); only its container is missing until the Agents app starts
   it again. If its Hermes can't run here either (the same failed image pull), its checked archive is kept at
   `restores/<stamp>/not-imported/<agent>/hermes-backup.zip` and listed in `not_imported[]`, and the restore still
   finishes. What the failed install left (its containers, installed copy, generated app-data) is removed once
   Runtipi confirms it has no such app. Agent apps install after the other apps, since their compose can use what another app brings (the
   Claude app's shared login volume).
4. **Set aside** (undo snapshot): stop the affected apps and agents and move their current data aside
   (`rename`, same filesystem, exact and instant) into `restores/<stamp>/before/`, with a digest of everything
   moved. Record which apps were installed before. App data belongs to the app containers (root), so each app the
   restore replaces is stopped and archived as root into `before/apps/` (a copy, not a rename), and so are named
   volumes an app the restore installs would overwrite (`before/volumes/`). An app that was removed earlier leaves
   its data behind (`wam uninstall` keeps it); when the restore installs that app again, those folders are archived
   into `before/apps/` too, before the backup's data takes their place. The
   owner's files are set aside inside the files folder itself (`media/.wizard-restore/<stamp>/`): on a Mac it is a
   mounted Mac folder that cannot be renamed. Every step is journaled, so undo also works after a crash half way.
5. **Apply**: install missing apps at this box's release (the bundled package only when the store has none); swap
   app data in (`app-data/`, `user-config/` of apps this box lacked, volumes; never the installed package `app/`, so
   this box's release stays); import each agent
   (main agent into this box's agent home, keeping this box's Wizard wiring, as "Bring My Hermes into Wizard" does);
   swap the Wizard home items and files in. Keep this box's own machine identity (tokens, tailnet name).
6. **One active copy**: every agent's messaging off (tokens kept) and cron paused, in each of its named profiles too (a
   profile that can't be changed is named in a note and stops nothing); scheduled backups off. The manifest's
   `active` record is kept so **Make this my active Wizard** (`wam backup activate`) restores exactly that.
7. **Start and check**: regenerate `apps.json` and skills, republish private links on this box's tailnet, start apps
   and agents, health-check. Write `restores/<stamp>/receipt.json`.

**Undo** (`wam backup undo`): stop, move the restored data aside, move `before/` back, uninstall the apps the restore
installed (what such an app had left behind before the import goes back), start, and compare the digest with the one
taken before the restore. When the comparison fails, the command names the apps (or parts of the Wizard) that differ
and keeps every copy.

**Undo again** after such a failed comparison (`wam/backup/undo_again.py`): the Wizard has been in use since, so only
what was reported, and any app whose step did not finish, is looked at. If that is right by now, undo finishes without
stopping anything. A reported app that still differs is put back from its undo copy once more; what was in it by then
is first archived to `restores/<stamp>/since-undo/`, which the output names (delete it when it is not needed), and
nothing is replaced when that copy cannot be made. A reported difference that has no copy (the original itself was
moved back into place), or is in an app the owner has installed again since, stays as it is and is listed, in the output and as `undo_left_as_is` in the journal.

While an import or undo swaps app data, nothing else starts those apps: it holds a lock (`wam/restore_lock.py`, a
`flock` on the Runtipi folder) that the network, connections and key-file watches of `wam serve` and the hourly app
updates respect. The lock is let go once the data is in place, before the apps start again. An import or undo waits up to
15 minutes for an app restart or update that is already going, then refuses without changing anything.

The old machine is never changed by export: it stays the rollback copy. The new one runs nothing on its own until
the owner switches over.

## Moving between a split and a bundled Wizard shell

Some Wizards use two system apps (`wizard-ux` for the shell and `wizard-agent-service` for agents). Older Mac
Wizards use `wizard-shell`, which does both jobs. Import keeps the destination's providers: it does not install the
other layout beside them or replace the Mac shell that its native bridge needs. The plan lists these decisions in
`kept_here` and explains them in plain-language warnings. Matching providers are restored normally; empty slots still
receive the backup's apps. An app is omitted only when all the slots it provides are already kept here. If a partial
layout would leave two Agent Services installed, import stops rather than start a second one.

Agent Service state travels between layouts: only the archive's `app-data/data/` folder is placed in the destination
provider's `data/` folder. Its package, app environment and user-config stay here, as do its agent homes and MCP token.
The separate shell's data is not copied across. The destination provider is stopped and snapshotted first, so Undo
restores its previous data. It stays stopped after import; `wam backup activate --old-is-off` starts it after checking
there is only one Agent Service provider. Import also checks before installing apps and again before starting them.

Undo records its notes in `restores/<stamp>/journal.json` as `undo_notes`. If a failed install has disappeared from
Runtipi, Undo skips that uninstall and removes only that app's leftover Compose containers and install folders. It
reports the cleanup, continues restoring the snapshots, and still checks the before/after digest.

## Scheduled backups

Scheduled runs store the capture in a **restic repository** on the target, encrypted with this box's recovery key, so
after the first run only changed data is uploaded and every kept day is a full, restorable snapshot. The
`.wizardbackup` file stays the format for export, move and hand-carried copies; both are opened by the same key.

`~/.wizard-os/backup.json` (no secrets) + `~/.wizard-os/secrets/backup-target.json` (0600, S3 keys only):

```json
{"schema": 2, "engine": "restic", "enabled": true, "every": "daily", "at": "03:30",
 "retention": {"daily": 7, "weekly": 4, "monthly": 6}, "verify": {"read_data_subset": "10%", "every_days": 7},
 "prune_by": "box", "box_id": "<12 hex>",
 "target": {"kind": "s3", "endpoint": "https://<account>.r2.cloudflarestorage.com", "bucket": "…",
            "prefix": "wizard/<box-id>/", "region": "auto", "path_style": false, "object_lock": false}}
```

**Targets** (`target.kind`): `s3` (any S3-compatible store: R2, AWS, B2, MinIO; restic `s3:<endpoint>/<bucket>/<prefix>`,
`--region`, `--path-style` for MinIO), `path` (a local or mounted external folder) and `sftp` (`user@host:/path`,
using the box's own ssh config and keys). S3 keys reach restic only as `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` in
restic's own process environment.

**The key.** The repository password is the recovery key's canonical text (`WZRK-…`). restic gets it only through
`RESTIC_PASSWORD_FILE`: a 0600 file in a 0700 folder made for that one command and deleted afterwards; never argv,
never the environment, never a log or the status file. A passphrase cannot open a repository; the recovery key opens
both a repository and a `.wizardbackup` file. Nothing readable leaves the box: restic encrypts and authenticates every
pack, index and snapshot (AES-256-CTR + Poly1305) before upload.

**One run** (`wam backup run`, what the systemd `--user` timer runs with `--scheduled`): lock → restic present →
open (or create) the repository (read without a lock, so a dead prune's exclusive lock cannot stop the run before the
next step) → **stale locks**: a restic lock made on this box by a process that no longer
runs (a crashed earlier run) is removed with `restic unlock`, which only removes stale locks, when this box noted
starting that restic (`~/.cache/wizard-backup/restic-started.jsonl`) or the lock is older than restic's 30-minute
stale limit; a lock held by a live process, made on another machine, or young and not started here (a box with the
same hostname on a shared repository) is left alone and listed in `locks.left` (#870) → **capture**: the same entries as a file export (manifest first, agents via stock
`hermes backup`, apps' packages + data + pins (each app's data archived as for an export), the Wizard home, the files tree,
`checksums.json` last) written as one plain tar straight into `restic backup --stdin` as `/wizard.tar`, restic
host `wizard-<box-id>` → **retention** `restic forget --keep-daily 7 --keep-weekly 4 --keep-monthly 6 --prune`
(`--keep-daily/--keep-weekly/--keep-monthly`; the old `keep: N` / `--keep N` maps onto keep-daily) → `restic check`
→ weekly `restic check --read-data-subset=10%` (time of the last one kept in the status file) → `restic stats --mode
raw-data` → `backup-status.json`. "Verified" means restic checked the repository structure that run and actually read
back a share of the data within the last week. One run at a time; a second run exits at once.

`backup-status.json`: `ok`, `snapshot`, `data_added` (new bytes this run, before restic's compression),
`data_added_packed`, `capture_bytes`, `repository_bytes`, `snapshots`, `retention`, `check`, `read_data`,
`peak_extra_disk_bytes`, `restic_cache_bytes`, `seconds`, `error`, `last_success_at`, `warnings`, `locks`
(`removed` / `left` stale-lock sweep). `warnings` lists
what an `ok` run left out that the owner expects in it: today `main agent not in backup: <path> (…)` when the box
has no `hermes-agent` app and no `alongside.json` but a host Hermes home (a box older than alongside mode, #885); the
file export and its manifest carry the same list, and `wam doctor` shows it as a warning row. `wam alongside` makes
that Hermes the box's main agent, and the next backup includes it. A scheduled run that has no room for the host
Hermes (alongside) leaves it out of that run and keeps everything else, with `main agent not in this backup (not
enough disk): <path> needs about … and … is free …` (#960); with nightly backups on, `wam alongside` prints the same
estimate as `backup` (`need_bytes`, `free_bytes`, `fits`, `main_agent_left_out`, a plain `note`). A scheduled run
also leaves out any one agent whose export fails (its Hermes cannot run, a database cannot be read) and keeps the
rest, with `agent <name> (<id>) not in this backup: …`, or `main agent not in this backup (it could not be saved):
<path>: …` for the main agent (wizard-backup#7); `wam backup export` still stops on it. A low-disk stop records
`ok: false`, `verified: false`, `error: "stopped: free disk below floor"`, `stopped_low_disk: true`, `free_bytes`
(the free space when stopped), `min_free_bytes` (the floor on that filesystem), and a plain `message` saying how to
retry. `last_success_at` still refers to the previous successful run.

**Disk.** No copy of the capture is staged: the tar is streamed into restic, and since #1492 no copy of an agent
is staged either. What a run writes on the box: each agent's `hermes backup` archive with **every file and every
SQLite database replaced by an empty member that names it** (wam's one-run patch of Hermes; Hermes still chooses
what goes in), so it is a few hundred bytes per file. When that agent's turn comes its archive is built while it
streams, a stored zip of the Hermes members (minus per-machine entries): each file is read straight from the agent's
home (one that changed size meanwhile is cut or padded and listed in `changed_while_reading`, #960), and each
database straight from a helper run by the agent's own Hermes Python as the home's owner, which holds one read
transaction per database from before the zip starts until its pages are sent. In WAL mode the helper reads the
committed WAL frames when it starts (checksums checked; past 256 MB they spill into an unlinked file in the work
folder) and every other page from the database file, which no checkpoint may change while that read lock is held,
so the database is the one of a single commit and the agent keeps writing meanwhile. A rollback-journal database is
read under its shared lock, sent first and released as soon as it is sent. Small files come next (their size and
their read are close together), then the WAL databases, then the big files. Each app's data archive (made with the
app stopped, as for an export) follows, one app at a time, deleted right after it is read. So the peak is the
agents' name-only archives plus the larger of one agent's WAL files and the largest single app archive: for James's
box (41.9 GB `state.db`, ~14 GB of small agent files) it was ~56 GB before #1492 and is now well under 1 GB plus the
apps. The start check (`need_space`) counts the same. The size estimate never enters the folders `hermes backup`
skips (`__pycache__`, `.git`, ...) and passes over entries it cannot look at. On a test box whose transcriber app
holds ~0.97 GB of model files the peak was 0.99 GB for a 1.08 GB capture: that one app dominates. The run samples
this and records the peak as `peak_extra_disk_bytes`; restic's local cache (`~/.cache/wizard-backup/restic`,
`restic_cache_bytes`, tens of KB on that box) comes on top. A Hermes the patch does not fit backs its files and
databases up inside its own archive as before (that archive is still streamed without a rewritten copy). The
databases are read a little later than the agent's other files are listed (after the Wizard home is read); each
database is itself consistent. Next step if app archives matter: stream each app's tar straight into the capture
(one counting pass for the tar header's size, one streaming pass, app still stopped).

The capture also checks available space **before starting, every 15 seconds while running, and before closing the
finished stream to restic** on the filesystems holding the work folder (`WAM_BACKUP_WORK`, normally
`~/.wizard-os/backup-work`) and `runtipi/backups` (its nearest existing parent if absent). Below **the larger of
2 GiB or 5% of each filesystem's total capacity**, it interrupts capture, lets its normal cleanup restart any app
it stopped, removes only this run's temporary work/archive files, and stops restic before closing an unfinished
stream. restic gets SIGINT, then SIGTERM after 10 seconds if needed, and is killed after a further 5 seconds if it
still has not exited. An unfinished stream is never published as a snapshot; retention/checks are not run after a
stopped capture. Owner data, earlier work folders/app archives and earlier snapshots are left alone.

To choose an absolute floor instead, add a positive integer `min_free_bytes` to `backup.json` at the top level
(for example `10737418240` for 10 GiB); it applies to both filesystems, contains no secrets and survives
`schedule set`. Omit it or use `null` for the automatic floor. `wam backup run` (manual or scheduled) exits **75**
and says: `Backup stopped to protect your Wizard: only X free, needs Y. Free some space; nothing was changed.`
This guard is not a disk reservation: other writers can use space between polls. It runs on the CLI's main thread
with a scoped real-time alarm so even a blocked archive command is interrupted, not just the next stream write.

**Dedupe-friendly capture.** restic splits the stream into content-defined chunks (512 KiB–8 MiB, about 1 MiB on
average) and stores each chunk once, so compressed members would defeat it. The stream therefore holds agent archives
rebuilt with **stored** (uncompressed) zip members as they stream (stock `hermes backup` has no stored mode; the
rebuild keeps names, dates and modes and writes each member's CRC and sizes after its data, so stock `hermes import`
reads it unchanged) and app data archives **decompressed** to
`apps/<id>/data.tar` (gzip'd back into `data.tar.gz` on restore, then the file import path). restic compresses chunks
itself (zstd). Measured on the test box (1.08 GB capture, two agents, ten apps): run 1 added 573 MB (529 MB packed);
after a new owner file and a new agent session, run 2 added 12.5 MB (6.3 MB packed); bucket 529.1 MB → 535.4 MB.
Tradeoff: restic sees one big file, so each changed spot (a new file, a changed database page, the manifest) costs
about one chunk (~1 MiB) rather than only the changed bytes.

**restic itself** is the official static release (github.com/restic/restic, BSD-2-Clause, see
`THIRD_PARTY_NOTICES.md`), pinned by version and sha256 in `wam/backup/restic.py` (0.19.1, linux amd64/arm64).
`install.sh` installs it (`wam backup restic-install`); `schedule set` and `run` install it themselves when it is
missing (boxes made before), into `~/.local/bin/restic` (or `~/.local/share/wizard-backup/bin/` when the owner has
another restic there). A download whose sha256 differs is refused and nothing is installed.

**Timer.** `~/.config/systemd/user/wizard-backup.{service,timer}` (`Persistent=true`, a randomised delay). A user timer
only fires while the user has a systemd instance, so `schedule set` runs `loginctl enable-linger` for the box user
(skipped under tests).

**Time limits (#1828).** Each phase has its own: capture and upload 24 h (scheduled runs only; none for a run started
by hand), `forget --prune` 12 h, each `restic check` 24 h, everything around them 4 h. The service's
`TimeoutStartSec` is their sum (88 h, `schedule.RUN_LIMIT`), so a phase always ends by its own limit first and systemd
only ends a run that is truly stuck. A daily timer does not start a second run while one is going. No systemd override
is needed on a large repository. `wam backup status --json` gives both limits (`run_limit_seconds`,
`stop_limit_seconds`) to a program that starts `wam backup run` itself.

**Stopping a run.** SIGTERM (systemd, or `kill`) or Ctrl-C on `wam backup run` / `prune` starts an app that was stopped
for its archive again, asks restic to stop so it removes its own lock, and kills it after a minute if it has not
(`TimeoutStopSec` is 20 min, mostly for that app start). The status then says `kind: "Stopped"` and whether the
snapshot was already saved. Never SIGKILL only `wam`: restic would go on and keep the repository locked.

**Existing units.** Every WizardOS update (`install.sh`) and the start of each scheduled run bring an older service file
up to date, and systemd applies the new limit to a run already going. In a file the owner changed, only the old
`TimeoutStartSec=6h` line is corrected; drop-ins (`wizard-backup.service.d/*.conf`) and an existing timer are never
touched (except on a box that switched from alongside to standard: [drop-ins are taken out
there](alongside-to-standard.md#what-is-left-on-the-host)). The nightly maintenance catch-up starts this same service and waits for it at most 2 hours.

**Restore from the repository.** `wam backup import --from-repo [SNAPSHOT|latest]` (target from `backup.json`, or
`--s3/--path/--sftp` plus `--s3-credentials-file` / `WIZARD_S3_*` / a prompt on a new box; key by the usual rules)
reads the snapshot with `restic dump` straight into the **same** verify-and-stage pass as a file import (member
rules, every checksum, free space) and then follows exactly the file path: plan, set aside, apply, paused start, Undo,
`activate`. A new box needs only the recovery key and the target's credentials. `wam backup snapshots` lists them.
After a restore the schedule is copied but **off**, with a new box id (a new S3 prefix; a shared folder repository
keeps boxes apart by restic host).

**Old snapshots a compromised box cannot destroy.** Protection must live in the storage, not on the box:

- *S3 with Object Lock* (preferred). A bucket with versioning + Object Lock and a default retention (GOVERNANCE or
  COMPLIANCE, e.g. 30 days), and a box credential that may read, write and delete objects but may **not**
  `s3:DeleteObjectVersion`, `s3:PutObjectRetention`, `s3:PutObjectLegalHold`, `s3:BypassGovernanceRetention`,
  `s3:PutBucketVersioning`, `s3:PutBucketObjectLockConfiguration`, `s3:PutLifecycleConfiguration`,
  `s3:PutBucketPolicy` or `s3:DeleteBucket`. A delete from the box then only adds a delete marker, an overwrite only
  adds a newer version, and every locked version stays recoverable by the owner. Set `--object-lock` on the schedule:
  the box's prune deletes only completely unused packs (`--max-unused unlimited`, so nothing is rewritten) and a
  delete the storage refuses is recorded as deferred, not as a failed run. Optionally also deny `s3:DeleteObject`
  except on `<prefix>/locks/*` (restic must clear its own lock files): then the box cannot even hide snapshots behind
  delete markers, but it cannot forget any either; use `--prune-by owner` and run `wam backup prune
  --s3-credentials-file <owner credential>` on a slower cadence (only data older than the lock window can go). The
  owner adds a lifecycle rule that expires noncurrent versions some days after the lock window, so deleted data
  eventually leaves the bucket.
- *What was proven* (MinIO, versioned bucket with Object Lock, box policy as above incl. the `DeleteObject` deny): with
  the box's own credential `restic forget <id> --prune`, plain and versioned deletes of snapshot, pack and key
  objects, `--bypass` deletes, recursive deletes, bucket lock/versioning/lifecycle changes were all refused.
  Overwrites are accepted as **new versions** (S3 cannot refuse a PUT the box needs for new backups), which makes
  the current repository unreadable, so the owner restores it by copying the original, still-locked versions back
  (`mc cp --version-id <v> <obj> <obj>`, or the provider's "restore previous version"); after that `restic check
  --read-data` passed and an old snapshot restored a marker file intact. With `s3:DeleteObject` allowed, restic's
  own `forget --prune` succeeds but only writes delete markers; every version stays recoverable.
- *GOVERNANCE vs COMPLIANCE*: on MinIO the box's credential could **clear** a GOVERNANCE retention even with
  `s3:PutObjectRetention` / `s3:BypassGovernanceRetention` denied (shortening was refused); the data stayed safe only
  because `s3:DeleteObjectVersion` was denied too. COMPLIANCE retention could not be cleared, shortened or
  bypassed by anyone, root included. Use COMPLIANCE where the provider offers it (and keep the IAM denies either way);
  pick its window knowing the owner cannot shorten it either.
- *Which prune route restic tolerates* (tested): **A**, box may `DeleteObject` (not versions): `restic forget
  --prune` runs normally and only writes delete markers; a compromised box can hide snapshots but every version stays
  recoverable within the lock window. **B**, box may not `DeleteObject` outside `locks/`: the box's `forget` is
  refused (`wam backup run` records it as deferred and still succeeds; restic's own lock files keep working), and
  `wam backup prune --s3-credentials-file <owner credential>` (`--prune-by owner` to stop the box trying) forgets and
  prunes; the forgotten objects get delete markers while their locked versions stay until the lock and a
  noncurrent-version lifecycle rule let them go. Recommended: B for S3 with versioning (the box cannot even hide
  snapshots), A where the owner wants the box to keep pruning itself.
- *Cloudflare R2*: R2 has no object versioning; use an R2 **bucket lock rule** (retention by age) on the repository
  prefix's `data/`, `index/`, `snapshots/`, `keys/` and `config` (not `locks/`), and an R2 API token scoped to that
  bucket with Object Read & Write. A locked object's delete or overwrite is refused outright, so set `--object-lock`
  (refused deletes are deferred) or `--prune-by owner`.
- *AWS S3*: create the bucket with Object Lock (versioning is then on), set a default retention, and give the box an
  IAM user/role whose policy allows `s3:ListBucket`, `s3:GetBucketLocation`, `s3:GetObject`, `s3:PutObject`,
  `s3:DeleteObject` on the bucket/prefix and explicitly denies the actions listed above.
- *Home disk / SFTP*: run `restic rest-server --append-only` on the storage machine and point the box at it (`rest:`
  repositories are a small addition to `target.kind`); the box can add snapshots but not delete or rewrite them.
- *A second copy*: `restic copy` into another repository (another provider or the owner's disk) is the planned way to
  keep two targets; not built yet.

## Update backups

`wam app update` asks Runtipi for a copy of the app (in `runtipi/backups/<store>/<app>/`) before updating it; after a
successful update that made one, wam keeps that newest copy and deletes the same app's copies older than 12 hours
through Runtipi's backup API (never one a restore journal still names), and a failed update or a failed clean-up
deletes nothing. Change the defaults with
`"update_backups": {"keep": 1, "app_max_age_hours": 12, "hermes_max_age_days": 30}` in `~/.wizard-os/app-manager.json`.

## CLI

```
wam backup export   [-o FILE] [--passphrase] [--no-files]      # also prints the size and what went in
wam backup verify   FILE                                        # decrypt + check everything, change nothing
wam backup import   FILE [--yes]                                # restore / move here (verify first, undo kept)
wam backup import   --from-repo [SNAPSHOT|latest] [--s3 URL | --path DIR | --sftp T] [--yes]   # same, from restic
wam backup snapshots [--s3 URL | --path DIR | --sftp T]           # the repository's Wizard snapshots
wam backup move-agent [--hermes-home DIR] [--yes]               # alongside -> standard here (alongside-to-standard.md)
wam backup undo                                                 # put back what was here before the last import
wam backup activate --old-is-off                                # resume what was active at export
wam backup key      new|show-id|set [--out FILE] [--key-file F] # recovery key (shown once)
wam backup schedule set|show|off  [--s3 https://<endpoint>/<bucket>[/<prefix>] | --path DIR | --sftp user@host:/path]
                    [--keep-daily 7 --keep-weekly 4 --keep-monthly 6] [--object-lock] [--prune-by box|owner]
                    [--at HH:MM] [--every hourly|daily|weekly] [--region R] [--path-style] [--s3-credentials-file F]
wam backup run      [--scheduled]                               # one run now (--scheduled: skip when off)
wam backup prune    [--s3-credentials-file F]                    # forget + prune with an owner credential
wam backup restic-install                                       # the pinned, checksum-checked restic
wam backup status   [--json]
```

Every command prints one JSON object with `--json` (human text otherwise; progress on stderr). Keys come from
`--key-file`, `WIZARD_BACKUP_KEY` / `WIZARD_BACKUP_PASSPHRASE`, this box's stored key, or a TTY prompt; S3 keys
from `WIZARD_S3_ACCESS_KEY_ID` / `WIZARD_S3_SECRET_ACCESS_KEY`, `--s3-credentials-file` or a TTY prompt. These
variables are read by the engine only: they are removed from the environment of every child process (stock `hermes`,
`docker` helpers; restic gets its own minimal environment).

`export`, `import`, `move-agent`, `undo`, `activate`, `run` and `prune` take one engine lock per box; a second one exits 1 with
"another backup or restore is running" (a scheduled `run` exits 0 and records `last_skipped` in
`backup-status.json`). `import` (and `move-agent`) is refused (exit 1, nothing changed) while the last restore is unfinished (`failed`,
`applying`, `setting-aside`, `undo-failed`, or an undo that stopped part way): run `wam backup undo` first, so the
real previous Wizard is never replaced as the thing undo puts back.

## Engine notes (v1)

Choices the contract left open, as built in `wam/backup/`:

- **Recovery slot**: wrap key = HKDF-SHA256(recovery key, salt = slot salt, info = "wizard-backup slot").
- **Per-machine** (never captured, never replaced): `api-token`, `mcp-token`, `runtipi-operator.json`,
  `agent-runtime/`, `agent-ssh/` (the agent's terminal key for this box on a Mac), plus `alongside.json`, `linked.json`,
  `app-manager.json`, `github-token`, `github-login`, `host-dashboard.env`
  (this box's mode, Hermes links, App Manager config and logins). Regenerated: `apps.json`, `skills/`,
  `system-skills/`, `cache/`, `dev/`, `staged-apps/`. Agent homes keep their own `bin/`, `logs/`, `runtime/`,
  caches, locks, the Hermes code checkout and Wizard's plugins (rules adapted from try-wizard
  `wizard-import-hermes`).
- **Travels in `wizard-os/`**: `secrets/` (per-app passwords, `backup-key.json`, `backup-target.json`) and
  `backup.json`. Entries of `secrets/` and `app-tokens/` for apps the backup doesn't carry stay on the box.
- **Apps** stopped at export stay stopped after import; apps the backup doesn't carry are left alone. An app this
  box already has gets the bundle's `app-data/` and package but keeps **this box's** `user-config/` (wam writes the
  box's wiring there: alongside overrides, trusted origins, ports); it is left in place when app data is put back. An app the restore installs gets the bundle's `user-config/`. Runtipi's uninstall keeps
  `user-config/<store>/<id>`, so undo removes the one the restore brought.
- **App archives**: safe relative names under `app-data/`, `app/`, `user-config/` and `volumes/<name>/`; files,
  folders, hard links to earlier files, and relative symlinks that resolve inside the root they live in (a model
  cache's `snapshots/<rev>/x -> ../../blobs/<sha>`), nothing below a symlink. Devices, FIFOs and anything else are
  refused at verify. Putting back extracts as root into a staging folder beside the app's data, carries over what
  this box keeps (the Agent Service's `agents/` and MCP token), then swaps folders with renames.
- **Agent wiring kept** on import: `terminal`, `mcp_servers.wizard`, the wizard `skills.external_dirs`, Wizard's
  plugins, `platforms.api_server` and the `.env` keys `API_SERVER_*`, `WIZARD_*`, `HERMES_DASHBOARD*` of this box's
  agent. A new extra agent keeps its imported ones (they match its `runtime.key`).
- **Undo diagnostics**: each new import keeps private `digest-before.json` / `digest-after.json` fingerprints
  at the stopped comparison points. `undo --json` reports `differences.paths` (first 50 relative paths with
  `missing`, `extra`, `content`, `mode`, or `owner` kinds), `total`, `truncated` and `where` (how many changed per
  `app:<id>` or tree); never file bodies.
  New digests include uid/gid. Journals from older versions retain their original owner-insensitive comparison.
- **What undo promises to keep**: everything the digest covers, which leaves out each agent home's per-machine
  entries (`logs/`, `backups/`, `runtime/`, caches, `*.pid`, SQLite `-wal`/`-shm`, `gateway_state.json`; the same
  list import never captures, moves or overwrites), for container agents in app-data as for host agents. The agent
  rewrites them whenever it runs, the import's own run included. Undo stops every agent app in any live state
  (Runtipi says `starting` until a health check passes) and removes a new agent's folder only after its app is
  uninstalled, so a container's restart policy cannot re-create the home.
- **Apps outside the backup** run on through an import and undo. Their connection files (`user-config/…/docker-compose.yml`,
  `app-data/…/wizard/grants.json`) follow the installed set of apps, so import keeps copies in `before/wiring/` and undo
  puts them back. Their own data is touched by neither and is not compared.
- **Lock**: a `flock` on the Wizard home folder, so taking it creates nothing.
- **Files root**: Runtipi's `media/` (or `RUNTIPI_MEDIA_PATH/media`; `WIZARD_FILES_ROOT` overrides).

Real-box checks that the fakes in `tests/test_backup_*.py` cannot prove: archiving and putting back a running
app's data as root (files owned by container users), the agent image's paths
(`/opt/hermes/.venv/bin/{hermes,python}`), `docker run -u <home owner>` writing into the agent home, stock
`hermes backup`/`import --force` on a live home, user-level systemd timers (needs `loginctl enable-linger` to run
while logged out), a real S3/R2 bucket, and a Mac VM where `media/` is a mounted Mac folder.
