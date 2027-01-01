# Stock Runtipi (switch `WIZARD_STOCK_RUNTIPI`, off by default)

wizard-os#822, cut phase 1: a new box runs Runtipi exactly as Runtipi ships it, with the Wizard store as a plain git
store, instead of the App Manager image (the Runtipi fork, DECISIONS #32).

Off (the default): nothing changes. The installer runs the App Manager image and wam talks to it as before.

## Turning it on (new boxes only)

```sh
curl -fsSL https://aiwizards.com/os.sh | WIZARD_STOCK_RUNTIPI=1 bash
```

- Runtipi's own image (`ghcr.io/runtipi/runtipi:v4.12.0`) and CLI; no App Manager image, no release-pins override.
- Store `wizardapps` = the generated store, wizard-app-store's `stock` branch (`scripts/stock-store`: every
  index-approved app's runtipi folder at its approved commit; hermes-agent at exactly the Hermes lock pin).
  `WIZARD_STOCK_STORE=<git store url>` points a box at another branch (a trial store).
- The installer writes `~/.wizard-os/stock-runtipi.json` (`{"on": true, "store": ...}`), so every rerun and every
  `wam` command stays stock. `WIZARD_STOCK_RUNTIPI=0` turns wam's stock paths off whatever the file says.

## Moving an existing box, and back (`wam/stock_move.py`)

```sh
curl -fsSL https://aiwizards.com/os.sh | WIZARD_STOCK_RUNTIPI=1 bash   # App Manager -> stock Runtipi
curl -fsSL https://aiwizards.com/os.sh | WIZARD_STOCK_RUNTIPI=0 bash   # stock Runtipi -> App Manager
```

To stock (`wam stock-move check`, `to-stock`, `finish`; the installer runs them):
- A box on an older Runtipi base gets 4.12 first, in the same run (see "The Runtipi base" below).
- Checked first, nothing changed when refused: the box's Runtipi base must be 4.12 or get there, every installed
  Wizard app must be in the stock store or be the owner's own (below), and hermes-agent must be at the commit the box runs (a move never moves the
  Hermes engine).
- A box whose engine is behind the approved one the release pins (the store carries that same pin) updates on the App
  Manager first, its engine included, and moves at the end of the same installer run (#1918).
- Saves every app folder (`<runtipi>/state/wizard-stock-move/<stamp>/apps`), the fork's store folder
  (`.../<stamp>/repo`), the image override (`tipi-compose.yml.fork-<stamp>`) and each app's version
  (`~/.wizard-os/stock-move.json`).
- Points `wizardapps` at the stock store (its folder becomes the store clone), takes the App Manager image and its
  release-index sidecar out of the override, and starts Runtipi's own image. App containers keep running.
- A move that fails before Runtipi's own image runs is undone at once (store folder, store URL, override back), and
  one that was killed half-way, or whose start of Runtipi's own image failed (no `stock-runtipi.json` yet), is undone
  by the next installer run without the switch (`wam stock-move undo`).
- A store whose hermes-agent names no commit refuses the move, like a box whose commit can't be read.
- Then each app folder becomes the store's compiled copy (data stays in app-data, same layout as the fork's file
  storage), its version the store's, and the apps that were running restart on it. Grants, networks and shares
  continue from the same files (wam's stock paths, above).
- The connection check (`stock_grants.tick`) pauses from the move's first change until those restarts are done
  (`~/.wizard-os/stock-move.busy`, at most an hour, also on the way back). Until an app's folder is swapped, stock Runtipi
  leaves it out of its installed list when it can't read the App Manager's `config.json`; the check took such an app for
  uninstalled and dropped the connections its owner approved. `Runtipi.installed()` therefore asks for each app folder
  that list doesn't name.

The owner's own apps (`wam/stock_private.py`, #1922):
- An app the owner's agent built here (`.wizard-source`: `local/<id>`) or that was installed from the owner's own repo
  or a link is never in the stock store. It comes along: `check` puts its installed recipe, in the shape stock Runtipi
  runs (`wam/stock_recipe.py`), into the downloaded store before that becomes this box's store folder. It keeps its
  URN, so its data, address, grants, networks and version stay; nothing about it leaves the box.
- Every installed app is sorted once, before any change (`stock_private.sort`), by its install record and the store's. It
  is the store's app only when both name the same repo or commit, or a WizardOS app is known to have moved to another of
  its repos (the release's `replaces`, a default, a public store app of the same publishers).
- Refused before any change, with the reason per app: a store app the stock store lacks, an app with no clear record of
  where it came from, any app whose id is another app in the stock store, and an own app stock Runtipi can't run (it
  builds its image here, its volumes are not its own plain ones, its source copy is gone, or it is mid-update).
- Each own app's finished recipe is kept in `~/.wizard-os/own-recipes/<id>` before the move's first change. `finish`
  reads only that copy; the way back and an undo remove it.
- Apps in other Runtipi stores are not touched.
- `wam stock-move preflight` prints all of this as JSON, by the store each app is installed from, and changes nothing
  (exit 2 when the box can't move yet).
- Runtipi downloads a store again when a pull fails, which drops what was laid into it. `wam serve` and every app-update
  run put an own app's kept recipe back, also when the store later publishes another app by its id. They refresh the kept
  copy when an update or a new build writes a newer recipe into the store folder, and never touch a recipe wam wrote
  for another release the owner chose. An uninstall drops the kept copy.
- No stock box runs an own app from an unfinished recipe: its `categories` are the App Manager's, and stock Runtipi
  refuses to install such a recipe (404, app not found). So an own app's data is always in its app-data folder.

Back (`wam stock-move to-fork`, `settle`):
- Every app not updated on stock gets
  its saved folder and version back (an updated one keeps its newer folder, which the App Manager runs as it is),
  wam's `x-wizard-shares` blocks are removed (the App Manager mounts shares itself), the fork's store folder comes
  back, and only then the stock switch is turned off (`stock-runtipi.json` renamed `.off-<stamp>`, so a way back that
  stops half-way runs again on the next `WIZARD_STOCK_RUNTIPI=0` run); then the usual installer path puts the App
  Manager image back and the restored apps restart.
- A box installed stock from the start has nothing saved: its apps keep the stock folders.

## The Runtipi base of an existing box (`wam/runtipi_base.py`, #1918)

Every installer run (stock or App Manager) brings a box whose Runtipi base (`TIPI_VERSION` in `<runtipi>/.env`) is older
than the Runtipi it is about to run to that release, in place: 4.10.2 becomes 4.12.0. `wam runtipi-base <vX.Y.Z>`
downloads that release's `runtipi-cli` and runs its `prepare`, which rewrites `docker-compose.yml`, `VERSION` and `.env`
with every setting kept; the installer then recreates the `runtipi` container as on every update. Apps, app-data,
user-config and the database stay. It runs as the owner, also on rootless Docker, and never moves a base back.

The old files are kept in `~/.wizard-os/runtipi-base/<version>-<stamp>/`. When a step fails (no download, Docker older
than 28, another Postgres major) they are put back: a move the owner asked for stops with the reason, one a release
asked for is held for that release, and any other update goes on with a note.

## Shipping it on a channel (the release setting)

A WizardOS release moves boxes by itself when its `releases/<v>.json` carries

```json
"stock_runtipi": {"channels": ["latest"]}
```

- Every box on that channel (`latest` = For testers) moves to stock Runtipi on its next update, exactly as with
  `WIZARD_STOCK_RUNTIPI=1` above; its `stock-runtipi.json` records `"by": "release"`. Boxes on For everyone
  (`stable`) stay on the App Manager until a release names `stable` too.
- A later release without the setting (or without the box's channel) moves the boxes it moved back to the App
  Manager, as `WIZARD_STOCK_RUNTIPI=0` does. That is the undo: cut a release without it.
- The owner's choice always wins: `WIZARD_STOCK_RUNTIPI=1|0` on the installer, and a box moved by hand (no
  `by: release`) is never moved back by a release. An unpinned run (`WAM_REF`) has no release, so nothing moves.
- A move the release asked for never stops the update: when the box can't move (an installed store app missing from the
  stock store, a base that can't be brought to 4.12, the Hermes engine would change) or the move fails and is undone, the box
  updates on the App Manager as before, `~/.wizard-os/stock-move-held.json` says why, and it tries again with the
  next release.

## What wam does instead of the fork

- Installs, updates and the installer's default apps come from the git store, never the App Index
  (`resolve_any` -> `stock_record`); a rerun moves installed defaults to a newer store copy (`tipi_version`).
- App grants, connections and file shares (DECISIONS #76/#79/#80): `wam/stock_grants.py` answers the routes the
  fork served, from the same `state/wizard-grants.json`; networks and shares go into Runtipi's stock user-config
  overrides.
- One-shot jobs (a service others wait for with `condition: service_completed_successfully`, e.g. Messenger's
  `unified-init`, ChatGPT's data-init) exit 0 by design. The fork's status sync skips a finished one; stock Runtipi
  counts every container labelled `runtipi.managed=true`, so such an app read `stopped` while it ran. wam sets that
  label to `"false"` on the jobs in the app's user-config override (block `x-wizard-jobs`) and recreates the app.
- `wam recover` (every installer run) also starts an app a reboot left `starting`/`restarting`/`updating` with its
  containers stopped: stock Runtipi never settles those statuses.
