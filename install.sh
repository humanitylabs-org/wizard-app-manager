#!/usr/bin/env bash
# Install (or switch to) the Wizard App Manager.
#
# The Wizard App Manager is Runtipi with its app store replaced by the Wizard App Index. It runs as the same
# containers Runtipi uses, so this script installs stock Runtipi's base (if missing) and then swaps the main
# image for the Wizard build. Apps, app data and settings stay where they are.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
RUNTIPI_ROOT="${RUNTIPI_ROOT:-$HOME/runtipi}"
IMAGE="${WAM_IMAGE:-ghcr.io/humanitylabs-org/wizard-app-manager:latest}"
# wizard_fetch <url> <file>: download to a file, and try again when the connection drops (wizard-app-manager#868:
# one TLS reset, curl exit 35, failed a fresh install outright). Always into a file, never `curl | sh`: a retry
# rewrites the file from the start, while a retried pipe would feed the script twice. Same text in every installer.
wizard_fetch() {
  local n="${WIZARD_FETCH_TRIES:-5}" i=1 rc
  while :; do
    rc=0; curl -fsSL "$1" -o "$2" || rc=$?
    [ "$rc" -eq 0 ] && return 0
    [ "$i" -ge "$n" ] && return "$rc"
    echo "Download of $1 failed (curl exit $rc, try $i of $n); trying again in $((i * 3))s." >&2
    sleep "$((i * 3))"; i=$((i + 1))
  done
}
# retry_curlrc <dir>: a curl config in <dir> (run a third-party installer with CURL_HOME=<dir>) so that its own
# downloads also try again after a dropped connection. retry-all-errors only where this curl knows it (7.71+).
retry_curlrc() {
  { printf 'retry = 5\nretry-delay = 3\nretry-connrefused\n'
    case "$(curl --help all 2>/dev/null || true)" in *--retry-all-errors*) echo retry-all-errors ;; esac
  } > "$1/.curlrc"
}

# Fail before private access, Docker, files or services change. Validation needs no YAML dependency.
(cd "$HERE" && python3 -m wam.release_pins)
# Stock Runtipi (wizard-os#822, off by default): WIZARD_STOCK_RUNTIPI=1 installs Runtipi as Runtipi ships it, with the
# generated Wizard store (wizard-app-store `stock` branch, or WIZARD_STOCK_STORE) as its `wizardapps` store: no App
# Manager image, no App Index. Recorded in ~/.wizard-os/stock-runtipi.json, so a rerun stays stock; =0 or unset on a
# box without that file: everything below runs exactly as before.
# A release can also ship it to one channel (wizard-os#822 ask 4, `stock_runtipi.channels` in releases/<v>.json): a box
# on that channel moves on this update (STOCK_BY=release), and one the release moved goes back once a release drops it.
read -r STOCK STOCK_BY <<<"$(cd "$HERE" && python3 -c 'from wam import stock_runtipi as s; print(*s.installer_choice())' 2>/dev/null || echo 0)"
STOCK="${STOCK:-0}"; STOCK_BY="${STOCK_BY:-}"
STOCK_ASKED="${WIZARD_STOCK_RUNTIPI:-}"
case "$STOCK_BY" in release) export WIZARD_STOCK_RUNTIPI="$STOCK" ;; esac
[ "$STOCK_BY" != held ] || echo "note: this release moves For testers boxes to stock Runtipi; this box stays on the App Manager for now ($HOME/.wizard-os/stock-move-held.json says why) and tries again with the next release."
# Moving an existing box (wizard-os#822, wam/stock_move.py): WIZARD_STOCK_RUNTIPI=1 on a box that runs the App Manager
# moves it to stock Runtipi, keeping every app, its data, grants, networks and file shares; WIZARD_STOCK_RUNTIPI=0 on a
# stock box moves it back to the App Manager. The move is checked first: a box it can't move keeps running as it is.
MOVE=""
if [ "$STOCK" = 1 ] && grep -qs 'wizard-app-manager' "$RUNTIPI_ROOT/user-config/tipi-compose.yml"; then
  MOVE=to-stock   # checked below, once the Python with PyYAML is picked and before Runtipi is touched
fi
case "${WIZARD_STOCK_RUNTIPI:-}:$STOCK_BY" in
  0:*|false:*|off:*|no:*)
    if { [ -f "$HOME/.wizard-os/stock-runtipi.json" ] || [ -f "$HOME/.wizard-os/stock-move.json" ]; } && [ -f "$RUNTIPI_ROOT/.env" ] \
        && ! grep -qs 'wizard-app-manager' "$RUNTIPI_ROOT/user-config/tipi-compose.yml"; then MOVE=to-fork; fi ;;
esac
# A move whose last step didn't run (the base answered no health check in time) is finished by this run; a move to
# stock that stopped before Runtipi's own image ran is undone by a run without the switch.
# A move to stock is only half done until the stock switch is recorded (stock-runtipi.json, written once Runtipi's own
# image runs): before that (`swapping`, or `swapped` when that start failed) a run without the switch undoes it.
MOVE_AT="$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d.get("direction","")+":"+d.get("phase",""))' \
  "$HOME/.wizard-os/stock-move.json" 2>/dev/null || true)"
if [ -z "$MOVE" ]; then
  case "$MOVE_AT" in
    to-stock:swapping|to-stock:swapped) if [ "$STOCK" = 1 ]; then MOVE=resume; else MOVE=undo; fi ;;
    to-stock:finishing|to-fork:swapped) MOVE=resume ;;
  esac
fi

# Default private-access provider is native Tailscale. Existing tailnets are preserved; Cloudflare is opt-in.
if [ "${WIZARD_MODE:-fresh}" = fresh ]; then
  # First shell contact must not wait up to 30 minutes for tailnet enrollment.
  # Keep the existing opt-in provider and explicit operator wait overrides intact.
  WIZARD_TAILSCALE_WAIT="${WIZARD_TAILSCALE_WAIT:-1}" bash "$HERE/scripts/setup-private-access.sh"
else
  bash "$HERE/scripts/setup-private-access.sh"
fi

# Four users (opt-in; get.sh + scripts/four-users-root.sh write /etc/wizard-users/layout): the apps account has Docker
# but no sudo, and root already did what the sudo calls below are for (Runtipi base, python3-yaml, git). as_root:
# passwordless sudo where there is one; else a one-off root container (the Docker group is root-equivalent already)
# for file ownership; never a prompt. Without the layout file this is plain `sudo`, exactly as before.
FOUR_USERS=0; [ -f "${WIZARD_USERS_DIR:-/etc/wizard-users}/layout" ] && FOUR_USERS=1
as_root() {
  if [ "$FOUR_USERS" != 1 ] || sudo -n true 2>/dev/null; then sudo "$@"; return; fi
  case "$1" in
    chown|find|mkdir)
      local img; img="$(docker ps --format '{{.Image}}' --filter name='^runtipi$' | head -1)"
      [ -n "$img" ] || { echo "as_root: no sudo and no runtipi image to run '$1' with" >&2; return 1; }
      docker run --rm --network none -u 0:0 -v "$RUNTIPI_ROOT:$RUNTIPI_ROOT" --entrypoint "$1" "$img" "${@:2}" ;;
    *) echo "WizardOS: '$*' needs root and this account has no sudo. Run the installer as root (curl -fsSL aiwizards.com/os.sh | sudo bash)." >&2
       return 1 ;;
  esac
}
DOCKER0=(sudo docker); [ "$FOUR_USERS" = 1 ] && { docker info >/dev/null 2>&1 && DOCKER0=(docker); }
# The Runtipi release this run needs as its base, or nothing when the image doesn't say. runtipi-cli must be the Runtipi
# the App Manager image is built on (wizard-app-manager#867): a 4.12 runtipi-cli signs its tokens with 4.12's CLI key,
# which a 4.10-based App Manager rejects, so every stock `runtipi-cli app stop/start` answered 401 on boxes whose image
# was older than the CLI. A Wizard image tag names its base (`v4.12.0-wizard.<n>-<sha>`; a release's digest-only image
# is looked up in WIZARD_RELEASE_PINS). Stock: the Runtipi release itself, CLI and image alike.
base_wanted() {
  if [ -n "${WIZARD_RUNTIPI_VERSION:-}" ]; then echo "$WIZARD_RUNTIPI_VERSION"
  elif [ "$STOCK" = 1 ]; then echo v4.12.0
  else (cd "$HERE" && python3 -m wam.release_pins --runtipi-base "$IMAGE" 2>/dev/null) || true; fi
}
if [ ! -f "$RUNTIPI_ROOT/.env" ]; then
  echo "No install at $RUNTIPI_ROOT; installing the base (Runtipi) first, box-only"
  source "$HERE/scripts/ensure-base-docker.sh"
  # Box-only from the very first start: dashboard and proxy listen on loopback, never on the public interface.
  # Reach them later through Cloudflare Tunnel or Tailscale.
  mkdir -p "$RUNTIPI_ROOT/user-config"
  [ -f "$RUNTIPI_ROOT/user-config/tipi-compose.yml" ] || cat > "$RUNTIPI_ROOT/user-config/tipi-compose.yml" <<'YML'
# WizardOS: box-only. Nothing listens on the public interface; use Cloudflare Tunnel or Tailscale to reach it.
services:
  runtipi-reverse-proxy:
    ports: !override
      - 127.0.0.1:8480:80
      - 127.0.0.1:8443:443
YML
  ENVF="$(mktemp)"
  printf 'NGINX_PORT=8480\nNGINX_PORT_SSL=8443\nINTERNAL_IP=127.0.0.1\n' > "$ENVF"
  # A private temp dir, never a fixed /tmp name: a leftover /tmp/runtipi-setup.sh owned by another user (root, from
  # an earlier install) can't be overwritten in sticky /tmp, and curl then fails with exit 23 before Runtipi exists.
  SETUP_DIR="$(mktemp -d)"
  # A pinned Runtipi version (wizard-app-manager#808): without --version the setup script asks api.github.com for the
  # latest one without a token (60 calls an hour per IP). When that limit is used up it gets nothing back, exits 1
  # after printing only "Installing runtipi..." and the whole install failed with no reason. With a version it never
  # calls the API; the download itself comes from github.com releases, which that limit does not cover.
  # Which one: base_wanted above; the fallback is the base .github/workflows/image.yml builds today.
  RUNTIPI_BASE_VERSION="$(base_wanted)"
  RUNTIPI_BASE_VERSION="${RUNTIPI_BASE_VERSION:-v4.12.0}"
  base_failed() {
    rm -rf "$ENVF" "$SETUP_DIR"
    echo "WizardOS install failed: the Runtipi base ($RUNTIPI_BASE_VERSION) did not install: $1." >&2
    echo "Some host setup (Tailscale, Docker) may already be done. Run the same install command again: it picks up from here; if it repeats, the lines above show why." >&2
    exit 1
  }
  wizard_fetch https://setup.runtipi.io "$SETUP_DIR/runtipi-setup.sh" \
    || base_failed "its setup script could not be downloaded from setup.runtipi.io (no network, or the site is down)"
  retry_curlrc "$SETUP_DIR"   # the setup script downloads runtipi-cli itself, with a plain curl
  rc=0
  (cd "$(dirname "$RUNTIPI_ROOT")" && sudo env CURL_HOME="$SETUP_DIR" bash "$SETUP_DIR/runtipi-setup.sh" --version "$RUNTIPI_BASE_VERSION" \
    --env-file "$ENVF") || rc=$?
  [ "$rc" -eq 0 ] || base_failed "its setup script stopped with exit code $rc"
  [ -f "$RUNTIPI_ROOT/.env" ] || base_failed "its setup script finished but left no $RUNTIPI_ROOT/.env"
  # runtipi-cli start exits 0 (and so does the setup) when it could not pull its images: one dropped connection
  # (wizard-app-manager#868) left a base with nothing started, and starting it piecemeal later raced its proxy config.
  # Start it again, as Runtipi's own setup does, until its main container runs.
  base_running() { [ "$("${DOCKER0[@]}" ps --filter name='^runtipi$' --filter status=running --format '{{.Names}}' 2>/dev/null)" = runtipi ]; }
  for i in 1 2 3; do
    base_running && break
    echo "The Runtipi base did not start (an image download failed?); starting it again (try $i of 3)." >&2
    sleep "$((i * 5))"
    (cd "$RUNTIPI_ROOT" && sudo env CURL_HOME="$SETUP_DIR" ./runtipi-cli start --env-file "$ENVF") || true
  done
  base_running || base_failed "its containers did not start (the lines above show why, often an image download)"
  rm -rf "$ENVF" "$SETUP_DIR"
  # Runtipi's setup runs as root; hand the install to this user (not data/, the database's own files).
  as_root chown "$(id -u):$(id -g)" "$RUNTIPI_ROOT"
  as_root find "$RUNTIPI_ROOT" -mindepth 1 -maxdepth 1 ! -name data -exec chown -R "$(id -u):$(id -g)" {} +
fi
# The Python that runs wam needs PyYAML. Do not trust whichever python3 is first on PATH: a Hermes agent puts its own
# bundled Python (no PyYAML) first for the commands it runs, and wam would then fail mid-install. Pick the first
# python3 that imports yaml (PATH first, then the system one); otherwise install python3-yaml for the system Python.
pick_py() {
  local c
  for c in "${WIZARD_PYTHON:-}" "$(command -v python3 2>/dev/null || true)" /usr/bin/python3 /bin/python3; do
    [ -n "$c" ] && [ -x "$c" ] && "$c" -c 'import yaml' 2>/dev/null && { echo "$c"; return 0; }
  done
  return 1
}
PY="$(pick_py)" || { as_root apt-get install -y python3-yaml >/dev/null; PY="$(pick_py)"; } \
  || { echo "WizardOS needs Python 3 with PyYAML (apt-get install -y python3-yaml), then run the command again." >&2; exit 1; }
command -v git >/dev/null || as_root apt-get install -y git
# A move the release asked for (not the owner) never stops the update: a refused or failed one is held for this
# release (wam/stock_runtipi.py hold) and the box updates on the App Manager as before.
release_move_held() {
  echo "note: this release moves For testers boxes to stock Runtipi, but this box stays on the App Manager: $1" >&2
  (cd "$HERE" && "$PY" -c 'import sys; from wam import stock_runtipi as s; s.hold(reason=sys.argv[1])' "$1") || true
  STOCK=0; MOVE=""; export WIZARD_STOCK_RUNTIPI=0
}
# The stock store carries the engine at the release's pin, and a move never moves the engine. A box this release still
# has to bring to that approved engine updates on the App Manager first and moves at the end of the same run (#1918).
MOVE_LATER=""
if [ "$MOVE" = to-stock ]; then
  mv_err="$(mktemp)"; mv_rc=0
  (cd "$HERE" && "$PY" -m wam stock-move check --base "$(base_wanted)" >/dev/null 2>"$mv_err") || mv_rc=$?
  if [ "$mv_rc" = 3 ] && [ -z "${WIZARD_STOCK_AGAIN:-}" ]; then
    echo "note: this box moves to stock Runtipi at the end of this run, after its approved Hermes update."
    MOVE_LATER=1; STOCK=0; MOVE=""; export WIZARD_STOCK_RUNTIPI=0
  elif [ "$mv_rc" != 0 ]; then
    cat "$mv_err" >&2
    if [ "$STOCK_BY" = release ]; then
      release_move_held "$(tail -n 3 "$mv_err" | tr '\n' ' ')"
    else
      rm -f "$mv_err"
      echo "WizardOS install stopped before changing the box: it can't move to stock Runtipi (the reason is above)." >&2
      echo "Run the command without WIZARD_STOCK_RUNTIPI to update it as it is." >&2
      exit 1
    fi
  fi
  rm -f "$mv_err"
fi
# A box installed on an older Runtipi gets the base this run needs first (wizard-app-manager#1918, wam/runtipi_base.py):
# runtipi-cli, docker-compose.yml, VERSION and .env, with its settings, apps and database kept. The containers follow
# below. When it can't, its files are put back: a move to stock Runtipi waits, any other update goes on as before.
BASE_NOTE=""
KEEP=(--no-recreate)
BASE_TO="$(base_wanted)"
if [ -n "$BASE_TO" ]; then
  base_err="$(mktemp)"
  if base_out="$(cd "$HERE" && "$PY" -m wam runtipi-base "$BASE_TO" 2>"$base_err")"; then
    case "$base_out" in *'"upgraded": true'*) KEEP=(); echo "Runtipi base updated to $BASE_TO (apps, data and settings kept)." ;; esac
  else
    BASE_NOTE="the Runtipi base could not be updated to $BASE_TO: $(tail -n 3 "$base_err" | tr '\n' ' ')"
    if [ "$MOVE" = to-stock ] && [ "$STOCK_BY" = release ]; then
      release_move_held "$BASE_NOTE"
    elif [ "$MOVE" = to-stock ]; then
      rm -f "$base_err"
      echo "WizardOS install stopped before changing the box: $BASE_NOTE" >&2; exit 1
    else
      echo "note: $BASE_NOTE" >&2
    fi
  fi
  rm -f "$base_err"
fi
# An existing sudo user who isn't in the docker group yet (Runtipi's setup installs Docker but doesn't add
# the user) gets "permission denied" from plain `docker`. Use sudo for Docker then.
DOCKER=(docker)
if [ "$FOUR_USERS" = 1 ]; then docker info >/dev/null 2>&1 || ! sudo -n true 2>/dev/null || DOCKER=(sudo docker)
else docker info >/dev/null 2>&1 || DOCKER=(sudo docker); fi
# Shared, read-only copy of apps.json for app containers (the Wizard shell mounts it).
mkdir -p "$RUNTIPI_ROOT/app-data/wizard-os" 2>/dev/null || { as_root mkdir -p "$RUNTIPI_ROOT/app-data/wizard-os" && as_root chown "$(id -u):$(id -g)" "$RUNTIPI_ROOT/app-data/wizard-os"; }

# 1) Run the Wizard App Manager image instead of Runtipi's (user-config override; survives Runtipi's own files).
#    Stock (wizard-os#822): Runtipi's own image stays; only its containers are made sure to run. wam adds the store.
mkdir -p "$RUNTIPI_ROOT/user-config"
OVR="$RUNTIPI_ROOT/user-config/tipi-compose.yml"
if [ "$MOVE" = to-stock ]; then
  # Saves what the way back needs, points `wizardapps` at the stock store and takes the App Manager image out of the
  # override; Runtipi's own image then replaces it below (app containers keep running). `finish` later does the apps.
  (cd "$RUNTIPI_ROOT" && "${DOCKER[@]}" compose -p runtipi -f docker-compose.yml -f user-config/tipi-compose.yml up -d "${KEEP[@]}" --wait runtipi-db runtipi-queue)
  if ! (cd "$HERE" && "$PY" -m wam stock-move to-stock); then
    if [ "$STOCK_BY" = release ]; then
      (cd "$HERE" && WIZARD_STOCK_RUNTIPI=0 "$PY" -m wam stock-move undo >/dev/null) || true   # idempotent
      release_move_held "the move failed and was undone (wam stock-move to-stock, above)"
    else
      echo "WizardOS install stopped: the move to stock Runtipi failed (above); the box was put back on the App Manager as it was." >&2; exit 1
    fi
  fi
fi
if [ "$STOCK" = 1 ]; then
  [ -f "$OVR" ] || printf 'services: {}\n' > "$OVR"
  (cd "$RUNTIPI_ROOT" && "${DOCKER[@]}" compose -p runtipi -f docker-compose.yml -f user-config/tipi-compose.yml up -d "${KEEP[@]}" --wait runtipi-db runtipi-queue)
  RUNNING_APPS="$("${DOCKER[@]}" exec runtipi-db psql -U tipi -d tipi -Atc "SELECT app_name || ':' || app_store_slug FROM app WHERE status = 'running'" 2>/dev/null || true)"
  if [ "$MOVE" = to-stock ]; then
    "${DOCKER[@]}" ps -aq --filter label=com.docker.compose.project=runtipi --filter label=com.docker.compose.service=wizard-release-index \
      | xargs -r "${DOCKER[@]}" rm -f >/dev/null
    (cd "$RUNTIPI_ROOT" && "${DOCKER[@]}" compose -p runtipi -f docker-compose.yml -f user-config/tipi-compose.yml up -d --no-deps runtipi)
  fi
  (cd "$RUNTIPI_ROOT" && "${DOCKER[@]}" compose -p runtipi -f docker-compose.yml -f user-config/tipi-compose.yml up -d "${KEEP[@]}" --no-deps runtipi runtipi-reverse-proxy)
  mkdir -p "$HOME/.wizard-os"
  (cd "$HERE" && "$PY" -c 'import sys; from wam import stock_runtipi as s; print("stock Runtipi: Wizard store", s.box_store_url()); s.write_marker(store=s.box_store_url(), by=s.marker_by(sys.argv[1]))' "$STOCK_BY")
else

if [ "$MOVE" = undo ]; then
  (cd "$HERE" && WIZARD_STOCK_RUNTIPI=0 "$PY" -m wam stock-move undo) || { echo "WizardOS install stopped: could not undo the half-done move to stock Runtipi (above)." >&2; exit 1; }
fi
if [ "$MOVE" = to-fork ]; then
  # Back from stock Runtipi: saved app folders and the fork's store folder back, wam's share blocks out, switch off.
  (cd "$HERE" && WIZARD_STOCK_RUNTIPI=0 "$PY" -m wam stock-move to-fork) || { echo "WizardOS install stopped: the move back to the App Manager failed (above)." >&2; exit 1; }
fi
[ -f "$OVR" ] && cp "$OVR" "$OVR.bak-$(date -u +%Y%m%dT%H%M%SZ)"
# Preserve owner settings and Compose tags (!override/!reset), including box-only bindings.
(cd "$HERE" && "$PY" -m wam.release_pins "$OVR" "$IMAGE")
# wam#95: the runtime records (.env, database files, app records) can survive while the base containers are gone
# (Docker reinstalled, containers removed). Start the database and queue from those records before anything talks to
# them; --no-recreate leaves running ones exactly as they are, so a rerun on a healthy box changes nothing.
(cd "$RUNTIPI_ROOT" && "${DOCKER[@]}" compose -p runtipi -f docker-compose.yml -f user-config/tipi-compose.yml up -d "${KEEP[@]}" --wait runtipi-db runtipi-queue)
# Apps the owner left running, read before the App Manager starts: its status sync marks an app whose containers are
# gone as stopped, which would lose that intent. `wam recover` restarts these; apps the owner stopped stay stopped.
RUNNING_APPS="$("${DOCKER[@]}" exec runtipi-db psql -U tipi -d tipi -Atc "SELECT app_name || ':' || app_store_slug FROM app WHERE status = 'running'" 2>/dev/null || true)"
# Point the existing Wizard store at the index (older installs had a local git store here).
"${DOCKER[@]}" exec runtipi-db psql -U tipi -d tipi -qc "UPDATE app_store SET url='https://apps.aiwizards.com', hash=encode(sha256('https://apps.aiwizards.com'::bytea),'hex'), name='Wizard Apps', enabled=true WHERE slug='wizardapps'" >/dev/null 2>&1 || true
if ! "${DOCKER[@]}" image inspect "$IMAGE" >/dev/null 2>&1; then   # a dropped connection is tried again (#868)
  for i in 1 2 3 4; do "${DOCKER[@]}" pull "$IMAGE" && break; [ "$i" -lt 4 ] || exit 1; sleep "$((i * 3))"; done
fi
RECREATE=()
if [ -n "${WIZARD_RELEASE_PINS:-}" ]; then
  # The released manager image consumes its usual index protocol; start the local pin view first.
  # Pins are atomically replaced; recreate the file mount and clear the manager's index cache.
  RECREATE=(--force-recreate)
  # A power cut during Compose's rename/recreate can leave both the old
  # canonical name and its temporary replacement. Remove only this WAM-owned
  # service (Compose project/service labels, not a name wildcard), including
  # stopped leftovers, before creating the new pin view. Never down the stack,
  # remove orphans, or remove volumes: the database and owner apps stay intact.
  (cd "$RUNTIPI_ROOT" && "${DOCKER[@]}" compose -p runtipi -f docker-compose.yml -f user-config/tipi-compose.yml rm --stop --force wizard-release-index)
  (cd "$RUNTIPI_ROOT" && "${DOCKER[@]}" compose -p runtipi -f docker-compose.yml -f user-config/tipi-compose.yml up -d --force-recreate --wait wizard-release-index)
fi
(cd "$RUNTIPI_ROOT" && "${DOCKER[@]}" compose -p runtipi -f docker-compose.yml -f user-config/tipi-compose.yml up -d "${RECREATE[@]}" --no-deps runtipi)
# The reverse proxy answers the health check below; recreate it only when it is missing (wam#95).
(cd "$RUNTIPI_ROOT" && "${DOCKER[@]}" compose -p runtipi -f docker-compose.yml -f user-config/tipi-compose.yml up -d "${KEEP[@]}" --no-deps runtipi-reverse-proxy)
fi

# 2) wam command + box-only API service
mkdir -p "$HOME/.local/bin" "$HOME/.config/systemd/user" "$HOME/.wizard-os"
cat > "$HOME/.local/bin/wam" <<EOF
#!/usr/bin/env bash
export WIZARD_RELEASE_PINS="\${WIZARD_RELEASE_PINS-${WIZARD_RELEASE_PINS:-}}"
cd "$HERE" && exec "$PY" -m wam "\$@"
EOF
chmod +x "$HOME/.local/bin/wam"

cat > "$HOME/.config/systemd/user/wizard-app-manager-api.service" <<EOF
[Unit]
Description=wam API (127.0.0.1:7790; changes need ~/.wizard-os/api-token)
After=network-online.target

[Service]
Environment=RUNTIPI_ROOT=$RUNTIPI_ROOT
Environment=WIZARD_RELEASE_PINS=${WIZARD_RELEASE_PINS:-}
WorkingDirectory=$HERE
ExecStart=$PY -m wam serve
Restart=on-failure

[Install]
WantedBy=default.target
EOF

# Retire pieces the index-backed store replaced: per-box sync timer, local git store server, skin proxy.
systemctl --user disable --now wizard-app-manager-sync.timer wizard-app-manager.service 2>/dev/null || true
rm -f "$HOME/.config/systemd/user/wizard-app-manager-sync."{service,timer} "$HOME/.config/systemd/user/wizard-app-manager.service"
"${DOCKER[@]}" rm -f wizard-store wizard-skin >/dev/null 2>&1 || true
rm -f "$RUNTIPI_ROOT/traefik/dynamic/wizard-skin.yml"

loginctl enable-linger "$USER" 2>/dev/null || true
systemctl --user daemon-reload
systemctl --user enable --now wizard-app-manager-api.service
systemctl --user restart wizard-app-manager-api.service
# Updates (wam/updates.py): Ask me unless the owner chose Automatic. Every install and rerun makes the nightly
# update timer match that mode (removed under Ask me); it never writes the owner's choice, so an explicit choice is kept.
"$HOME/.local/bin/wam" updates --ensure-timer >/dev/null 2>&1 || echo "note: could not set up the nightly update timer (wam updates --ensure-timer)"
# Public phone bytes only: always mirror, even when box updates/maintenance are report-only.
RUNTIPI_ROOT="$RUNTIPI_ROOT" "$HOME/.local/bin/wam" phone-sync --ensure-timer || echo "note: could not set up the hourly phone mirror (wam phone-sync --ensure-timer)"
# Approved removable helper; security remains check-only unless explicitly chosen, restart/reboot options stay off.
"$HOME/.local/bin/wam" maintain setup --installer >/dev/null 2>&1 || echo "note: OS security patches stay check-only until 'wam maintain setup' can install its root helper"
"$HOME/.local/bin/wam" maintain --ensure-timer >/dev/null 2>&1 || echo "note: could not set up the nightly maintenance timer (wam maintain --ensure-timer)"

# Every required step below either succeeds or is recorded here; the summary at the end reports exactly what
# happened (wizard-os#28). FAILED = WizardOS is not usable as installed; DEGRADED = usable, something is missing.
FAILED=()
DEGRADED=()
NOTES=()      # worth knowing, nothing to repair: printed at the end and kept in the outcome record
OUTCOME="$HOME/.wizard-os/install-outcome.json"
[ -z "$BASE_NOTE" ] || NOTES+=("$BASE_NOTE")

# Complete OS-owned skill, tooling and assets, never a private Hermes skill.
"$HOME/.local/bin/wam" builder-bundle install || FAILED+=("could not install the stock Wizard builder bundle")
if [ "${WIZARD_MODE:-fresh}" = fresh ] && [ ${#FAILED[@]} -eq 0 ]; then
  "$HOME/.local/bin/wam" builder-bundle fresh || FAILED+=("could not provision stock Hermes builder discovery and mount")
fi

healthy=0
for _ in $(seq 1 "${WIZARD_HEALTH_TRIES:-60}"); do curl -fsS -o /dev/null "http://127.0.0.1:$(grep -E '^NGINX_PORT=' "$RUNTIPI_ROOT/.env" | cut -d= -f2 || echo 80)/api/health" 2>/dev/null && { healthy=1; break; }; sleep 2; done
[ "$healthy" = 1 ] || FAILED+=("the App Manager did not answer its health check within 2 minutes")
# wam#95: installed apps whose containers are gone (records kept) are not reinstalled by bootstrap. Start the Wizard
# shell / Agent Service and every app the owner left running; owner-stopped apps stay stopped. No-op when all run.
if [ "$healthy" = 1 ] && [ -n "$MOVE" ] && [ "$MOVE" != undo ]; then
  # The moved box's apps: on stock, each app folder becomes the store's copy and the running apps restart on it;
  # back on the App Manager, the restored apps restart so it starts them its way. Both do nothing once done.
  if [ "$STOCK" = 1 ]; then mv_step=finish; else mv_step=settle; fi
  "$HOME/.local/bin/wam" stock-move "$mv_step" || DEGRADED+=("some apps did not move cleanly (wam stock-move $mv_step; see ~/.wizard-os/stock-move.json)")
fi
if [ "$healthy" = 1 ]; then
  REC_ARGS=()
  while IFS= read -r u; do [ -z "$u" ] || REC_ARGS+=(--running "$u"); done <<<"$RUNNING_APPS"
  if rec="$("$HOME/.local/bin/wam" recover ${REC_ARGS[@]+"${REC_ARGS[@]}"})"; then
    split="$(printf '%s' "$rec" | python3 -c 'import json,sys
try: r = json.load(sys.stdin)
except ValueError: print("\n(unreadable recover result)"); raise SystemExit
f, core = r.get("failed") or {}, set(r.get("core") or [])
print("; ".join(f"{k}: {v}" for k, v in f.items() if k in core))
print("; ".join(f"{k}: {v}" for k, v in f.items() if k not in core))' 2>/dev/null || printf '\n(unreadable recover result)')"
    rec_core="$(printf '%s\n' "$split" | sed -n 1p)"
    rec_rest="$(printf '%s\n' "$split" | sed -n 2p)"
    [ -z "$rec_core" ] || FAILED+=("the Wizard shell / Agent Service containers could not be restarted: $rec_core")
    [ -z "$rec_rest" ] || DEGRADED+=("some installed apps could not be restarted: $rec_rest")
  else
    DEGRADED+=("could not restart installed apps whose containers are missing (wam recover failed)")
  fi
fi
"$HOME/.local/bin/wam" doctor --fix >/dev/null 2>&1 || true   # repairs what it can; the next run is the verdict
"$HOME/.local/bin/wam" apps >/dev/null || DEGRADED+=("could not write the installed-app list (wam apps)")
# restic for scheduled backups: the pinned official release, sha256-checked (wam/backup/restic.py); `wam backup
# schedule set` / `run` install it themselves on boxes made before this line existed.
"$HOME/.local/bin/wam" backup restic-install >/dev/null || DEGRADED+=("could not install restic for scheduled backups (wam backup restic-install)")
# The verdict is after bootstrap: a fresh agent cannot answer before it exists.

# The generic `wizard` CLI (apps, tools, call, link, unlink, doctor). Vendored from wizard-os tools/wizard.
WIZ_CLI="$HOME/.local/bin/wizard"
if ! PYTHON="$PY" sh "$HERE/wizard-cli/install_wizard_cli.sh" >/dev/null 2>&1; then
  WIZ_CLI="$HOME/.local/bin/wizard-os"
  PYTHON="$PY" sh "$HERE/wizard-cli/install_wizard_cli.sh" --name wizard-os || { WIZ_CLI=""; FAILED+=("could not install the wizard command"); }
fi
# Same interpreter as wam: under an agent, `env python3` can be the agent's bundled Python, which lacks PyYAML, and
# `wizard link` would then misread the owner's config.yaml as empty.
[ -z "$WIZ_CLI" ] || sed -i "1s|.*|#!$PY|" "$WIZ_CLI"

# Run by a Hermes agent (get.sh sets WIZARD_AGENT_SAFE=1 when this runs under a Hermes gateway, e.g. a chat asked its
# agent to install WizardOS)? Restarting the gateway now would kill the agent running this script and cut off its
# reply. Then everything else finishes first, and the restart is scheduled detached, after the summary.
# wizard-install: defers-hermes-restart   (get.sh checks this marker before an agent-run install)
RESTART_NOW=1
[ "${WIZARD_AGENT_SAFE:-0}" = 1 ] && RESTART_NOW=""
RESTART_LATER=""
hermes_restart_job() {  # $1 = hermes binary. Hermes >=0.22 refuses a restart (exit 1) while a chat turn is live, and the
  # installing agent's own turn is usually still live when this fires: retry until the turn ends (15 s steps,
  # 30 min), then interrupt deliberately so WizardOS never stays half-linked. Older Hermes restarts at once.
  # Each attempt is timestamped and Hermes writes unbuffered, so `wam updates` can tell when its drain ends (draining).
  local hh="PYTHONUNBUFFERED=1 HERMES_HOME='${HERMES_HOME:-$HOME/.hermes}'" every="${WIZARD_RESTART_RETRY_SECS:-15}" tries="${WIZARD_RESTART_TRIES:-120}"
  case "$every" in ''|*[!0-9]*) every=15 ;; esac; case "$tries" in ''|*[!0-9]*) tries=120 ;; esac
  printf '%s' "ok=0; for _ in \$(seq 1 $tries); do echo \"\$(date -u +%FT%TZ) restarting the Hermes gateway for WizardOS\"; $hh '$1' gateway restart && { ok=1; break; }; echo \"\$(date -u +%FT%TZ) Hermes is busy (a chat turn is live); restart retried in ${every}s\"; sleep $every; done; [ \$ok = 1 ] || $hh '$1' gateway restart --yes"
}
schedule_hermes_restart() {  # outside this process tree (its own systemd unit), so it survives the restart it does
  local delay="${WIZARD_RESTART_DELAY:-20}" hermes log="$HOME/.wizard-os/hermes-restart.log" job
  case "$delay" in ''|*[!0-9]*) delay=20 ;; esac
  hermes="${WIZARD_HERMES_BIN:-$(command -v hermes || echo "$HOME/.local/bin/hermes")}"
  job="sleep 2; $(hermes_restart_job "$hermes"); sleep 20; '$HOME/.local/bin/wizard' doctor"
  local -a run=(systemd-run --user)
  [ "$(id -u)" -eq 0 ] && run=(systemd-run)
  if command -v systemd-run >/dev/null && "${run[@]}" --quiet --collect --unit "wizard-hermes-restart-$(date +%s)" \
      --on-active="${delay}s" --setenv=HOME="$HOME" --setenv=PATH="$PATH" \
      /bin/bash -c "exec >>'$log' 2>&1; $job" >/dev/null 2>&1; then
    return 0
  fi
  # No systemd: a detached session of its own.
  setsid nohup /bin/bash -c "sleep $delay; exec >>'$log' 2>&1; $job" </dev/null >/dev/null 2>&1 &
}

# 2a) Private first (WAM#759, wizard-os#676): WIZARD_PRIVATE_FIRST=1|0 puts that value in the Agent Service's env
#     (kept across updates), so first-run setup starts private on a box with no Look file yet. Recorded before
#     bootstrap and alongside create the Agent Service. Unset (the default): nothing is recorded or changed.
case "${WIZARD_PRIVATE_FIRST:-}" in
  "") ;;
  1|on|true|yes) "$HOME/.local/bin/wam" private-first on >/dev/null \
      || DEGRADED+=("could not set WIZARD_PRIVATE_FIRST=1 for the Agent Service (wam private-first on)") ;;
  0|off|false|no) "$HOME/.local/bin/wam" private-first off >/dev/null \
      || DEGRADED+=("could not set WIZARD_PRIVATE_FIRST=0 for the Agent Service (wam private-first off)") ;;
  *) echo "note: WIZARD_PRIVATE_FIRST='${WIZARD_PRIVATE_FIRST}' is not 1 or 0; left unset" ;;
esac

# 2b) Alongside an existing Hermes (WIZARD_MODE=alongside, set by get.sh): the host's Hermes fills the agent spot
#     and is linked to the apps; the hermes-agent app is never installed. `wizard unlink` reverses the link.
#     A failed link rolls itself back (Hermes is left exactly as it was) and fails the install.
#     Never on a failed install: linking points Hermes at a gateway that isn't up and restarts it (PR19 review).
if [ "${WIZARD_MODE:-fresh}" = "alongside" ] && [ ${#FAILED[@]} -gt 0 ]; then
  echo "Alongside mode: the install already failed, so your Hermes (${HERMES_HOME:-$HOME/.hermes}) was not touched."
elif [ "${WIZARD_MODE:-fresh}" = "alongside" ]; then
  echo "Alongside mode: WizardOS runs next to your Hermes (${HERMES_HOME:-$HOME/.hermes}); nothing in it is moved."
  # Active threads use the supported Hermes HTTP session reader. Keep archive/database sharing opt-in.
  # `wam alongside` also recreates connection apps (ChatGPT, Claude) whose agent address changed or whose running
  # containers still hold an old one (e.g. after a tailnet move); one it could not restart is reported.
  # Its stderr is kept so a failure says why (wizard-os#1251: the report only said "could not record alongside mode").
  al_err="$(mktemp)"
  if ! al_out="$("$HOME/.local/bin/wam" alongside ${WIZARD_SHELL_PORT:+--shell-port "$WIZARD_SHELL_PORT"} 2>"$al_err")"; then
    al_why="$( (grep -v '^[[:space:]]*$' "$al_err" || true) | tail -n 1 | cut -c1-240)"
    FAILED+=("could not record alongside mode (wam alongside)${al_why:+: $al_why}")
  else
    # Folder hand-overs it could not do (a failed download, Docker) don't stop the update: the next run retries them.
    al_rec="$(printf '%s' "$al_out" | python3 -c 'import json,sys
d = json.load(sys.stdin)
r = d.get("recreated") or {}
print(", ".join(a for a, v in r.items() if v == "recreated"))
print("; ".join(f"{a} ({v})" for a, v in r.items() if str(v).startswith("error")))
print("; ".join(str(w).replace("\n", " ") for w in d.get("warnings") or []))' 2>/dev/null || true)"
    [ -z "$(printf '%s\n' "$al_rec" | sed -n 1p)" ] || echo "Restarted with the current agent address: $(printf '%s\n' "$al_rec" | sed -n 1p)"
    al_bad="$(printf '%s\n' "$al_rec" | sed -n 2p)"
    [ -z "$al_bad" ] || DEGRADED+=("these apps still run with an old agent address, so signing in through them may not reach your agent: $al_bad (fix: wam app restart <app>)")
    al_warn="$(printf '%s\n' "$al_rec" | sed -n 3p)"
    [ -z "$al_warn" ] || DEGRADED+=("alongside mode is recorded, but a folder hand-over did not run (tried again on the next update): $al_warn")
  fi
  cat "$al_err" >&2; rm -f "$al_err"
  # One plugin pin for every mode (wam.agent_link.plugin_ref): the release's Agent Service commit, as on fresh boxes.
  # Without it `wizard link` reinstalled the commit the box was first linked with, so the plugin never moved
  # forward while the apps that read it did ("Hermes plugin wizard-os >=0.4.0 required").
  [ -n "${WIZARD_PLUGIN_REF:-}" ] || WIZARD_PLUGIN_REF="$(cd "$HERE" && "$PY" -c 'from wam.agent_link import plugin_ref; print(plugin_ref())' 2>/dev/null || true)"
  # Its stderr (where it says why it stopped) is kept for the failure line too (wizard-os#1418: the update report
  # only said "its message is above", and the box's report has no "above").
  link_err="$(mktemp)"
  if [ ${#FAILED[@]} -gt 0 ]; then
    :
  elif ! link_out="$("$HOME/.local/bin/wizard" link ${RESTART_NOW:+--restart} ${WIZARD_PLUGIN_REF:+--plugin-ref "$WIZARD_PLUGIN_REF"} \
      ${WIZARD_PLUGIN_SOURCE:+--plugin-source "$WIZARD_PLUGIN_SOURCE"} 2>"$link_err")"; then
    printf '%s\n' "$link_out"
    link_why=""   # its last non-empty line, in plain bash (the update's PATH may be minimal)
    while IFS= read -r link_line || [ -n "$link_line" ]; do [[ "$link_line" =~ [^[:space:]] ]] && link_why="$link_line"; done <"$link_err"
    link_why="${link_why#wizard: }"; link_why="${link_why:0:300}"
    FAILED+=("'wizard link' failed${link_why:+: $link_why}; your Hermes was left as it was. Fix it, then re-run the install")
  elif printf '%s\n' "$link_out" && [ -z "$RESTART_NOW" ]; then
    # agent-safe: the gateway restarts after this script has printed its summary, but only when the link changed
    # something Hermes loads that it hasn't loaded yet (wizard-os#1345: every update restarted it). Unreadable = restart.
    if printf '%s' "$link_out" | python3 -c 'import json, sys
try:
    d = json.loads(sys.stdin.read())
except ValueError:
    sys.exit(0)
sys.exit(1 if isinstance(d, dict) and d.get("restart_needed") is False else 0)'; then
      RESTART_LATER=1
    fi
  else
    # Hermes' API server answers once the gateway has restarted with its key.
    ORIGIN="$("$HOME/.local/bin/wam" alongside --detect 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["api_origin"])' || echo http://127.0.0.1:8642)"
    up=0
    for _ in $(seq 1 45); do curl -fsS -o /dev/null "$ORIGIN/health" 2>/dev/null && { up=1; break; }; sleep 2; done
    [ "$up" = 1 ] || DEGRADED+=("your Hermes API ($ORIGIN) did not answer after the restart")
  fi
  cat "$link_err" >&2; rm -f "$link_err"
  # `wizard link` refreshes the wizard-os plugin; the host dashboard (the apps' account broker and usage reader)
  # loads plugins only when it starts, so restart it if it runs. It holds no chats; apps retry on their next read.
  # Not installed is fine; an installed (enabled) or running dashboard that is not running afterwards is reported,
  # including one that an earlier restart in `wam alongside` left down.
  if [ ${#FAILED[@]} -eq 0 ] && { systemctl --user is-enabled --quiet wizard-host-dashboard.service 2>/dev/null \
      || systemctl --user is-active --quiet wizard-host-dashboard.service 2>/dev/null; }; then
    systemctl --user restart wizard-host-dashboard.service >/dev/null 2>&1 && sleep 3 \
      && systemctl --user is-active --quiet wizard-host-dashboard.service \
      || DEGRADED+=("the agent dashboard (wizard-host-dashboard.service) did not come back after the plugin refresh, so app sign-in and usage may be unavailable; see: systemctl --user status wizard-host-dashboard")
  fi
fi

# 3) Fill every empty parking spot (shell, agent service, agent, files, ...) with its default app from the index.
#    Spots with no published default yet are skipped. WAM_NO_BOOTSTRAP=1 installs the App Manager only.
if [ "${WAM_NO_BOOTSTRAP:-0}" != "1" ] && [ "$healthy" = 1 ]; then
  # It exits 1 when an app in its result failed (#1839); the result then says which, so only no result is a failed run.
  boot="$("$HOME/.local/bin/wam" bootstrap)" || true
  if [ -n "$boot" ]; then
    # The apps in the shell / agent-service spots are the only way to use WizardOS: if one of them failed the
    # install failed. Any other default app that failed leaves a usable box (degraded). Line 1 = failed core apps,
    # line 2 = the rest; bootstrap only installs the defaults named in wam/defaults.json.
    split="$(printf '%s' "$boot" | python3 -c 'import json,sys
core = {(v or {}).get("app") for k, v in json.load(open(sys.argv[1]))["slots"].items() if k in ("shell", "agent-service")}
try: f = json.load(sys.stdin).get("failed") or {}
except ValueError: print("\n(unreadable bootstrap result)"); raise SystemExit
print("; ".join(f"{k}: {v}" for k, v in f.items() if k in core))
print("; ".join(f"{k}: {v}" for k, v in f.items() if k not in core))' "$HERE/wam/defaults.json" 2>/dev/null \
      || printf '\n(unreadable bootstrap result)')"
    core_failed="$(printf '%s\n' "$split" | sed -n 1p)"
    failed_apps="$(printf '%s\n' "$split" | sed -n 2p)"
    [ -z "$core_failed" ] || FAILED+=("the Wizard shell / Agent Service did not install, so WizardOS can't be used: $core_failed")
    [ -z "$failed_apps" ] || DEGRADED+=("some default apps did not install: $failed_apps")
    # wizard-os#133: bootstrap turned the browser boundary on for this new box and restarted `wam serve` so its own
    # routes follow (`wam browser-boundary off` is the way back). Report a restart that failed.
    if printf '%s' "$boot" | python3 -c 'import json,sys; sys.exit(0 if str((json.load(sys.stdin).get("browser_boundary") or {}).get("serve", "")).startswith("error") else 1)' 2>/dev/null; then
      DEGRADED+=("the App Manager did not restart after turning the browser boundary on (systemctl --user restart wizard-app-manager-api)")
    fi
  else
    DEGRADED+=("default apps could not be installed (wam bootstrap failed)")
  fi
fi
# Alongside: (re)install the App Store data service for the installed shell on every run, so a rerun repairs a
# failed/outdated one (bootstrap only sets it up when it installs the shell itself).
if [ "${WIZARD_MODE:-fresh}" = "alongside" ] && [ "$healthy" = 1 ]; then
  sd="$("$HOME/.local/bin/wam" store-data 2>/dev/null || true)"
  printf '%s' "$sd" | python3 -c 'import json,sys; sys.exit(json.load(sys.stdin).get("state") not in ("ready", "skipped"))' 2>/dev/null \
    || DEGRADED+=("the App Store data service could not be set up (wam store-data)")
fi
if [ -n "$MOVE_LATER" ]; then   # the engine is where the store has it now: run again, this time as the move
  mv_err="$(mktemp)"
  if [ ${#FAILED[@]} -eq 0 ] && (cd "$HERE" && "$PY" -m wam stock-move check >/dev/null 2>"$mv_err"); then
    rm -f "$mv_err"
    echo "This box is up to date on the App Manager; moving it to stock Runtipi now."
    if [ -n "$STOCK_ASKED" ]; then export WIZARD_STOCK_RUNTIPI="$STOCK_ASKED"; else unset WIZARD_STOCK_RUNTIPI; fi
    export WIZARD_STOCK_AGAIN=1
    exec bash "$HERE/install.sh"
  fi
  mv_why="$(tail -n 3 "$mv_err" | tr '\n' ' ')"; rm -f "$mv_err"
  if [ "$STOCK_BY" = release ]; then release_move_held "${mv_why:-this update did not finish}"
  else DEGRADED+=("this box did not move to stock Runtipi: ${mv_why:-this update did not finish}"); fi
fi
PENDING=()
# Before the deferred Hermes restart, Hermes has not loaded the link (or the API key the link added), so the checks
# that need its API can only say "not yet". Print them as WAIT, not FAIL, so the log never reads as a failed install;
# any other FAIL still fails. The Hermes restart runs last; 'wizard doctor' afterwards shows them PASS.
WAIT_CHECKS='^FAIL  (Hermes API answers|shell reaches this Hermes|alongside: host Hermes API answers|live request through the bridge)'
pre_restart_doctor() {
  local out rc
  out="$("$@" 2>&1)"; rc=$?
  printf '%s\n' "$out" | sed -E "s/$WAIT_CHECKS/WAIT  \1 (after the Hermes restart)/"
  [ "$rc" -eq 0 ] && return 0
  printf '%s\n' "$out" | grep -E '^FAIL  ' | grep -qvE "$WAIT_CHECKS" && return 1
  # A nonzero exit with no WAIT-able FAIL line (e.g. doctor crashed with a traceback) is a real failure.
  printf '%s\n' "$out" | grep -qE "$WAIT_CHECKS" || return 1
  PENDING+=("Hermes restarts last; checks marked WAIT pass after it ('wizard doctor' shows them)")
  return 0
}
if [ "${WIZARD_MODE:-fresh}" = "alongside" ] && [ ${#FAILED[@]} -eq 0 ]; then
  if [ -n "$RESTART_LATER" ]; then
    # Hermes has not loaded the link yet (its restart comes last), so FAIL lines here may only mean "not yet".
    echo; pre_restart_doctor "$HOME/.local/bin/wizard" doctor || DEGRADED+=("wizard doctor reported FAIL lines (above)")
  else
    echo; "$HOME/.local/bin/wizard" doctor || DEGRADED+=("wizard doctor reported FAIL lines (above)")
  fi
fi
if [ "${WIZARD_MODE:-fresh}" = fresh ] && [ "${WAM_NO_BOOTSTRAP:-0}" != 1 ] && [ "$healthy" = 1 ]; then
  "$HOME/.local/bin/wam" builder-bundle fresh --restart || FAILED+=("stock Hermes could not adopt builder discovery/mount")
fi
# 3b) The agent runtime helper (wizard-agent-service#582): the host piece the Agent Service creates agents with (the
#     private agent private first makes when Tinfoil connects, any agent the owner adds). Fetched at the Agent Service
#     commit the release pins, run as a user unit on a Unix socket that only the Agent Service's container mounts;
#     the Agent Service is restarted when its settings change. Every install and update; WIZARD_AGENT_RUNTIME=0 skips it.
if [ "${WIZARD_MODE:-fresh}" = fresh ] && [ "${WAM_NO_BOOTSTRAP:-0}" != 1 ] && [ "$healthy" = 1 ]; then
  "$HOME/.local/bin/wam" agent-runtime \
    || DEGRADED+=("the agent runtime helper is not set up, so new agents (and private first) can't be made ('wam agent-runtime' shows why; ~/.wizard-os/agent-runtime.json)")
  # A hand-installed helper is the owner's choice, not a fault; still say it: no update ever changes it (#1917).
  kept="$(python3 -c 'import json,sys
d = json.load(open(sys.argv[1]))
print(d["reason"] if d.get("state") == "kept" else "")' "$HOME/.wizard-os/agent-runtime.json" 2>/dev/null || true)"
  [ -z "$kept" ] || NOTES+=("agent runtime helper: $kept")
fi
if [ -n "$RESTART_LATER" ]; then
  pre_restart_doctor "$HOME/.local/bin/wam" doctor || DEGRADED+=("wam doctor reported FAIL lines (above)")
else
  "$HOME/.local/bin/wam" doctor || DEGRADED+=("wam doctor reported FAIL lines (above)")
fi

if [ ${#FAILED[@]} -gt 0 ]; then status=failed; elif [ ${#DEGRADED[@]} -gt 0 ]; then status=degraded; else status=ok; fi
python3 - "$OUTCOME" "$status" "${WIZARD_MODE:-fresh}" "${#FAILED[@]}" "${#DEGRADED[@]}" \
  ${FAILED[@]+"${FAILED[@]}"} ${DEGRADED[@]+"${DEGRADED[@]}"} ${NOTES[@]+"${NOTES[@]}"} <<'PY' || true
import json, os, sys, time
path, status, mode, nf, nd, rest = *sys.argv[1:4], int(sys.argv[4]), int(sys.argv[5]), sys.argv[6:]
rec = {"status": status, "mode": mode, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
       "failed": rest[:nf], "degraded": rest[nf:nf + nd], "notes": rest[nf + nd:]}
tmp = path + ".tmp"
with open(tmp, "w") as f:
    json.dump(rec, f, indent=2); f.write("\n")
os.replace(tmp, path)
PY

echo
"$HOME/.local/bin/wam" slots || true
echo
# 4) Private links (wizard-app-manager#18): when this box is on the owner's Tailscale, each installed app page gets its
#    own https://<box>.<tailnet>.ts.net:<port> with stock `tailscale serve`, and the links are printed here.
#    Skipped on a failed install: there is nothing usable to link to.
if [ "$status" != failed ] && [ "${WIZARD_PRIVATE_ACCESS:-tailscale}" = "tailscale" ]; then
  "$HOME/.local/bin/wam" links || true
  echo
  # Fresh boxes: the shell image serves only its own files, so the Store's /wizard-os-home/store-data (browse data,
  # installed status) and /store-install (owner-gated Get) need the same loopback services and Serve routes that
  # alongside boxes get above. After `wam links`, so the routes land on the shell's published HTTPS port(s).
  if [ "${WIZARD_MODE:-fresh}" = fresh ] && [ "$healthy" = 1 ]; then
    sd="$("$HOME/.local/bin/wam" store-data 2>/dev/null || true)"
    printf '%s' "$sd" | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(d.get("state") not in ("ready", "skipped") or any(d.get(k, "routed") != "routed" for k in ("tailnet", "get")))' 2>/dev/null \
      || echo "note: the App Store is not fully set up on this box ('wam store-data' shows why)"
  fi
  # 5) The Troubleshooter (wizard-os#93): the way back when chat is down. A native user service, not an app, so it keeps
  #    working (and can restart things) when Runtipi, the shell, the Agent Service or Hermes are broken. Mounted at
  #    /troubleshoot/ on the shell's addresses (so it runs after `wam links`); the guardian only reports. The release
  #    pins its commit. A hand-installed one is left alone; WIZARD_TROUBLESHOOTER=0 skips it.
  if ! "$HOME/.local/bin/wam" troubleshooter; then
    echo "note: the Troubleshooter is not fully set up ('wam troubleshooter' shows why; ~/.wizard-os/troubleshooter.json)"
  fi
  echo
fi
# 6) The first-run setup page (humanitylabs-org/wizard-setup): name, brain, private AI, Bring, first job. A WizardOS
#    component pinned by the release, so onboarding fixes ship as WizardOS updates, not Mac app releases. Installed on
#    every box (before Tailscale too); the Mac VM's wizard-setup.service runs it, and a running setup server switches
#    to the new copy by itself once setup is idle. WIZARD_SETUP_PAGE=0 skips it.
if ! "$HOME/.local/bin/wam" setup-page; then
  echo "note: the setup page is not updated ('wam setup-page' shows why; ~/.wizard-os/setup-page.json)"
fi
[ ${#NOTES[@]} -eq 0 ] || { printf 'Note: %s\n' "${NOTES[@]}"; echo; }
[ ${#PENDING[@]} -eq 0 ] || { printf 'Pending: %s\n' "${PENDING[@]}"; echo; }
if [ -n "$RESTART_LATER" ] && [ "$status" != failed ]; then
  if [ "${WIZARD_OUTER_INSTALL:-0}" = 1 ]; then
    echo deferred > "$HOME/.wizard-os/hermes-restart.pending"
    echo "Hermes restart is pending the outer installer's release verification."
  else
    schedule_hermes_restart
    echo "Hermes will restart in ~${WIZARD_RESTART_DELAY:-20}s to load WizardOS (this chat pauses briefly; send any"
    echo "message after a minute). The restart and a fresh 'wizard doctor' are logged in ~/.wizard-os/hermes-restart.log."
    echo
  fi
fi
# First contact does not depend on private-access enrollment. SSH retains its own auth.
if [ "$status" != failed ] && [ "${WIZARD_MODE:-fresh}" = fresh ] && [ -n "${WIZ_CLI:-}" ]; then
  echo "Before Tailscale: reach Wizard securely through your existing SSH access:"
  "$WIZ_CLI" contact || echo "Run 'wizard contact --ssh-host HOST --ssh-port PORT' with the SSH address you used."
  echo "Support: wizard report > wizard-report.json (no raw logs or credentials; review before sharing)."
fi
case "$status" in
  ok)
    echo "WizardOS is installed (box-only: nothing listens on the public interface)."
    echo "Next: run 'wam slots' or 'wam apps' as $(id -un). Re-run the same curl command any time to update." ;;
  degraded)
    echo "WizardOS is installed, but not everything is working:"
    printf '  - %s\n' ${DEGRADED[@]+"${DEGRADED[@]}"}
    echo "Re-run the same curl command to retry; 'wam doctor' shows the current state."
    # Unattended image builds keep working by default; WIZARD_STRICT=1 makes a degraded install exit non-zero.
    [ "${WIZARD_STRICT:-0}" != 1 ] || exit 3 ;;
  failed)
    echo "WizardOS did NOT finish installing:" >&2
    printf '  - %s\n' ${FAILED[@]+"${FAILED[@]}"} >&2
    [ ${#DEGRADED[@]} -eq 0 ] || printf '  - %s\n' ${DEGRADED[@]+"${DEGRADED[@]}"} >&2
    if [ -f "$OUTCOME" ]; then
      echo "Re-run the same curl command once it is fixed. Recorded in $OUTCOME." >&2
    else
      echo "Re-run the same curl command once it is fixed." >&2
    fi
    exit 1 ;;
esac
