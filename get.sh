#!/usr/bin/env bash
# WizardOS, one command on a fresh Ubuntu/Debian server (run as root, or as a user with sudo):
#
#   curl -fsSL aiwizards.com/os.sh | bash
#
# Already running Hermes on this box? The same command finds it, whichever Linux user owns it (root or any named
# user), and installs WizardOS *alongside* it as that user (the App Manager, the apps, and the Wizard shell pointed at
# your Hermes; your agent is linked to the apps with `wizard link`, reversible with `wizard unlink`). Nothing in your
# Hermes is migrated or moved. Several Hermes installs: WIZARD_HERMES_USER=<user> or HERMES_HOME=<path> picks one.
#
# Look first, change nothing:  curl -fsSL aiwizards.com/os.sh | WIZARD_CHECK=1 bash   (or: bash get.sh --check)
#
# From an agent (no terminal, a command time limit; a full install takes longer):
#   curl -fsSL aiwizards.com/os.sh | bash -s start    the same install, detached; returns within seconds
#   curl -fsSL aiwizards.com/os.sh | bash -s status   state, step, the one owner action (a Tailscale link), the Wizard
#                                                      link when done, or the last 20 log lines on failure
# (~/.wizard-os/install.log and install-status.json; a second start while one runs does not start another.)
# Agent instructions: https://aiwizards.com/os.md
#
# Safe to run from a Hermes agent (e.g. asked in a Telegram chat): the Hermes restart the link needs is scheduled
# detached, ~20s after the install has printed its summary (WIZARD_RESTART_DELAY), never in the middle of the run.
#
# What it does:
#   1. As root: installs Docker, git, gh and python3-yaml, and creates the `wizard` user (docker group,
#      passwordless sudo) that owns everything. Skipped when run by an existing sudo user.
#   2. GitHub login only when asked for with WIZARD_GITHUB=1 (for private, team-only apps). All default apps are
#      public today, so normally nothing is asked.
#   3. As the wizard user: clones the Wizard App Manager and runs install.sh (Runtipi with the Wizard image,
#      box-only, the `wam` command, then the default app in every parking spot).
#
# Options (environment): WIZARD_MODE=auto|alongside|fresh (default auto: on a first install, alongside when an
# existing Hermes is found; a re-run keeps the mode the box already has), WIZARD_USER (default wizard), WAM_DIR, WAM_IMAGE, WAM_REF (branch to install), WIZARD_GITHUB=1, GITHUB_TOKEN,
# WIZARD_CHECK=1 (read-only preflight), WIZARD_HERMES_USER / HERMES_HOME (which Hermes), WIZARD_AGENT_SAFE=1|0,
# WIZARD_PRIVATE_FIRST=1|0 (Agent Service env: first-run setup starts private; unset by default, WAM#759),
# WIZARD_BROWSER_BOUNDARY=0 (a new box starts with the browser boundary off; on by default, wizard-os#133),
# WIZARD_MESSENGER_DEFAULT=0 (Messenger is a default app on every box, new or already running, WAM#1281, on for
# everyone since 9 Dec 2026; 0 leaves it off the box that decides it, as the Mac disk build does).
#
# Release pins (wizard-os#27): the install follows one WizardOS release file, wizard-os/releases/<version>.json,
# which names the App Manager commit and the image digests. WIZARD_RELEASE=<version> picks one; without it the
# release named by the box's channel is used. Re-running the command with no WIZARD_RELEASE updates to the
# channel's current release; WIZARD_RELEASE=<version> keeps a box on that version. Channels (James, 21 Oct 2026):
# releases/latest names every release as it is cut, releases/stable only releases that soaked and passed the upgrade
# test. Every box follows latest (For testers) unless WIZARD_CHANNEL=stable or its owner ran `wam updates --channel
# stable` (wizard-os#1672, James 20 Dec 2026: the default until there is a genuinely stable lane). WAM_REF=<branch|sha> is the
# developer override: it installs that App Manager ref unpinned. Afterwards the installer reads back what actually
# runs (App Manager commit and image, shell image, default app versions) and records it in ~/.wizard-os/release.json.
# WIZARD_STRICT=1 makes any drift from the release exit non-zero, and refuses unpinned installs (incl. WAM_REF).
# Release default source pins and core images apply before direct AND dependency installs in either mode.
set -euo pipefail
# Read from stdin (`curl … | bash`, `bash -s start < file`): read the rest of the script now and run it from memory, with
# stdin at /dev/null. Otherwise every step inherits the script as its stdin, and one that reads it (inside install.sh)
# swallows the rest: the read-back and release.json never ran, and the install still exited 0 (#1188).
if [ -z "${BASH_SOURCE[0]:-}" ] && [ ! -t 0 ]; then
  WIZARD_SCRIPT_REST="$(cat)"; exec </dev/null; eval "$WIZARD_SCRIPT_REST"; exit
fi
REPO="${WAM_REPO:-https://github.com/humanitylabs-org/wizard-app-manager}"
# Release metadata is mirrored publicly; the canonical OS/spec repository stays private.
RELEASE_BASE="${WIZARD_RELEASE_BASE:-https://raw.githubusercontent.com/humanitylabs-org/wizard-app-manager/main/releases}"
# Four users (opt-in, off by default): WIZARD_FOUR_USERS=1 on a new box, or a box that already has the four-user
# layout (WIZARD_USERS_DIR/agents, written by root), makes the apps account `wizard-apps`. Without either, nothing
# below changes: the account is `wizard` as before. An existing single-user box keeps `wizard` even with the switch.
USERS_DIR="${WIZARD_USERS_DIR:-/etc/wizard-users}"
if [ -n "${WIZARD_USER:-}" ]; then WUSER="$WIZARD_USER"
elif [ -f "$USERS_DIR/agents" ] || { [ "${WIZARD_FOUR_USERS:-0}" = 1 ] && ! id wizard >/dev/null 2>&1; }; then WUSER=wizard-apps
else WUSER=wizard; fi
say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
tty_ok() { [ -r /dev/tty ] && [ -w /dev/tty ] && (: </dev/tty) 2>/dev/null; }
MODE="${WIZARD_MODE:-auto}"
case "$MODE" in auto|alongside|fresh) ;; *) echo "WIZARD_MODE must be auto, alongside or fresh" >&2; exit 2 ;; esac
REF="${WAM_REF:-main}"
# Raw files come straight from raw.githubusercontent.com: github.com/<repo>/raw/ is only a redirect to it, and that
# redirect can 504 for minutes while raw itself serves (Update now failed on a 504 from the redirect). Retried too.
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
# wizard_retry <command...>: run a network command (git clone/fetch) up to 3 times, a short pause between tries.
wizard_retry() {
  local i=1 rc
  while :; do
    rc=0; "$@" || rc=$?
    [ "$rc" -eq 0 ] && return 0
    [ "$i" -ge 3 ] && return "$rc"
    echo "$* failed (exit $rc, try $i of 3); trying again in $((i * 3))s." >&2
    sleep "$((i * 3))"; i=$((i + 1))
  done
}
repo_raw() {  # repo_raw <path>: the raw URL of <path> at $REF in $REPO
  case "$REPO" in
    https://github.com/*) printf 'https://raw.githubusercontent.com/%s/%s/%s' "${REPO#https://github.com/}" "$REF" "$1" ;;
    *) printf '%s/raw/%s/%s' "$REPO" "$REF" "$1" ;;
  esac
}
# ---- Hermes detection (read-only; get.sh --check prints it) ----
# An existing Hermes = <hermes home>/config.yaml plus a `hermes` command, owned by ANY Linux user (root included).
# Found by: each account's ~/.hermes (root and uid >= 1000), hermes-gateway systemd units (system and user, incl. a
# custom HERMES_HOME), and running `hermes gateway` processes. WizardOS installs alongside as the user that owns
# that Hermes; nothing in it is moved. Several found: WIZARD_HERMES_USER=<user> or HERMES_HOME=<path> picks one.
SYSUNIT_DIR="${WIZARD_SYSTEMD_DIR:-/etc/systemd/system}"
SUDOERS_DIR="${WIZARD_SUDOERS_DIR:-/etc/sudoers.d}"
PROC="${WIZARD_PROC_ROOT:-/proc}"   # (tests point these three at fakes)
home_of() { getent passwd "$1" | cut -d: -f6; }
hermes_bin_for() {  # hermes_bin_for <user> <home> <hermes home>: the user's `hermes` command, or fail
  local c
  if [ -n "${WIZARD_HERMES_BIN:-}" ] && [ -x "$WIZARD_HERMES_BIN" ]; then echo "$WIZARD_HERMES_BIN"; return 0; fi
  for c in "$2/.local/bin/hermes" "$3/hermes-agent/venv/bin/hermes" "$3/hermes-agent/.venv/bin/hermes" \
      "$3/hermes-agent/.hermes/bin/hermes" "$3/bin/hermes" "$2/.local/share/pipx/venvs/hermes-agent/bin/hermes" \
      "$2/.local/pipx/venvs/hermes-agent/bin/hermes" "$2/.local/share/uv/tools/hermes-agent/bin/hermes" \
      /usr/local/bin/hermes /usr/bin/hermes; do
    [ -x "$c" ] && { echo "$c"; return 0; }
  done
  [ "$1" = "$(id -un)" ] && command -v hermes 2>/dev/null && return 0
  return 1
}
_unit_value() {  # _unit_value <unit file> <Key> [env var]: last Key= value (Environment=VAR=... when a var is given)
  local v
  if [ -n "${3:-}" ]; then
    v="$(grep -E "^Environment=\"?$3=" "$1" 2>/dev/null | tail -1 | sed -E "s/^Environment=\"?$3=([^\" ]*).*/\\1/")"
  else
    v="$(grep -E "^$2=" "$1" 2>/dev/null | tail -1 | cut -d= -f2-)"
  fi
  printf '%s' "$v"
}
_root_of() {  # a profile home (<root>/profiles/<name>) belongs to its root Hermes
  case "$1" in */profiles/*) printf '%s' "${1%/profiles/*}" ;; *) printf '%s' "${1%/}" ;; esac
}
# One line per Hermes home: user|hermes home|how it was found. Duplicates are merged by hermes_scan.
_hermes_sightings() {
  local name uid home f u hh line pid
  # Four-user boxes: the box's own agent accounts (root-owned list) each have a ~/.hermes; they are WizardOS's agents,
  # not an existing host Hermes. Without this every rerun/update stops at "several Hermes installs, none picked".
  local agents=" " ud="${USERS_DIR:-${WIZARD_USERS_DIR:-/etc/wizard-users}}"
  [ -f "$ud/agents" ] && agents=" $(tr '\n' ' ' < "$ud/agents" 2>/dev/null) "
  if [ -n "${HERMES_HOME:-}" ]; then
    u="$(stat -c %U "$HERMES_HOME" 2>/dev/null || id -un)"
    echo "$u|$HERMES_HOME|HERMES_HOME"
  fi
  while IFS=: read -r name _ uid _ _ home _; do
    case "$uid" in ''|*[!0-9]*) continue ;; esac
    { [ "$uid" -eq 0 ] || { [ "$uid" -ge 1000 ] && [ "$uid" -lt 65534 ]; }; } || continue
    [ -n "$home" ] && [ -d "$home" ] || continue
    case "$agents" in *" $name "*) continue ;; esac
    [ -f "$home/.hermes/config.yaml" ] && echo "$name|$home/.hermes|home"
    for f in "$home"/.config/systemd/user/hermes-gateway*.service; do
      [ -f "$f" ] || continue
      hh="$(_unit_value "$f" "" HERMES_HOME)"
      echo "$name|${hh:-$home/.hermes}|systemd-user:$(basename "$f")"
    done
  done < <(getent passwd)
  for f in "$SYSUNIT_DIR"/hermes-gateway*.service; do
    [ -f "$f" ] || continue
    u="$(_unit_value "$f" User)"; u="${u:-root}"
    hh="$(_unit_value "$f" "" HERMES_HOME)"
    echo "$u|${hh:-$(home_of "$u")/.hermes}|systemd-system:$(basename "$f")"
  done
  # Running gateways on the host (not in a container). Root sees everyone's HERMES_HOME; others their own only.
  while read -r u pid _; do
    case "$agents" in *" $u "*) continue ;; esac
    is_gateway_pid "$pid" || continue
    hh="$(_penv "$pid" | sed -n 's/^HERMES_HOME=//p' | head -1)"
    echo "$u|${hh:-$(home_of "$u")/.hermes}|process:$pid"
  done < <(_ps)
}
# Process probes (functions so tests can stub them).
_ps() { ps -eo user:32=,pid=,comm= 2>/dev/null; }
_pcmd() { { tr '\0' '\n' < "$PROC/$1/cmdline"; } 2>/dev/null; }
_penv() { { tr '\0' '\n' < "$PROC/$1/environ"; } 2>/dev/null; }
_pcgroup() { { cat "$PROC/$1/cgroup"; } 2>/dev/null; }
# A `hermes gateway run` process on the host: argv has "gateway" then "run", a hermes path, and no container cgroup.
is_gateway_pid() {
  local argv; argv="$(_pcmd "$1")"
  # grep -q quits at the first match; keep printf's harmless "Broken pipe" out of the install log (#1164).
  printf '%s\n' "$argv" 2>/dev/null | grep -q hermes || return 1
  printf '%s\n' "$argv" 2>/dev/null | awk 'p && $0 == "run" { f = 1 } { p = ($0 == "gateway") } END { exit !f }' || return 1
  ! _pcgroup "$1" | grep -qE 'docker|containerd|libpod|kubepods|lxc'
}
# The parent pid of a process (stubbable).
_ppid() { { awk '{print $4}' "$PROC/$1/stat"; } 2>/dev/null; }
# Fills HERMES_FOUND (lines user|home|binary|sources|verified), merged by root Hermes home, filtered by
# WIZARD_HERMES_USER / HERMES_HOME. A home is kept when its config.yaml is readable and a `hermes` command exists,
# or when a gateway is running from it (unverified: it belongs to someone this user can't read).
hermes_scan() {
  local u hh src key bin h ok
  declare -A users=() homes=() srcs=()
  local -a order=()
  while IFS='|' read -r u hh src; do
    [ -n "$u" ] && [ -n "$hh" ] || continue
    if [ -n "${WIZARD_HERMES_USER:-}" ] && [ "$u" != "$WIZARD_HERMES_USER" ]; then continue; fi
    key="$(_root_of "$hh")"
    if [ -n "${HERMES_HOME:-}" ] && [ "$key" != "$(_root_of "$HERMES_HOME")" ]; then continue; fi
    if [ -z "${users[$key]:-}" ]; then order+=("$key"); users[$key]="$u"; homes[$key]="$hh"; srcs[$key]="$src"
    else
      case ",${srcs[$key]}," in *",$src,"*) ;; *) srcs[$key]="${srcs[$key]},$src" ;; esac
      [ "$src" = HERMES_HOME ] && homes[$key]="$hh"   # an explicit (profile) home is the one to link
    fi
  done < <(_hermes_sightings)
  HERMES_FOUND=""
  for key in ${order[@]+"${order[@]}"}; do
    u="${users[$key]}"; hh="${homes[$key]}"; h="$(home_of "$u")"; ok=""
    if [ -f "$hh/config.yaml" ] && bin="$(hermes_bin_for "$u" "$h" "$hh")"; then ok=yes
    else bin="?"; ok=unverified; fi
    HERMES_FOUND="$HERMES_FOUND$u|$hh|$bin|${srcs[$key]}|$ok"$'\n'
  done
  HERMES_FOUND="${HERMES_FOUND%$'\n'}"
}
# pick_hermes: sets H_USER H_HOME H_BIN H_SRC H_OK. 0 = one Hermes, 1 = none, 2 = several (HERMES_FOUND lists them).
# Several installs always require an explicit selector; existing Wizard records are not selectors.
pick_hermes() {
  local n line
  H_USER=""; H_HOME=""; H_BIN=""; H_SRC=""; H_OK=""
  hermes_scan
  [ -n "$HERMES_FOUND" ] || return 1
  n="$(printf '%s\n' "$HERMES_FOUND" | wc -l)"
  line="$HERMES_FOUND"
  if [ "$n" -gt 1 ]; then
    line=""
    return 2
  fi
  IFS='|' read -r H_USER H_HOME H_BIN H_SRC H_OK <<<"$line"
  return 0
}
# has_hermes [user]: an existing Hermes owned by that user (default: whoever owns the one Hermes found).
has_hermes() {
  local rc=0; pick_hermes || rc=$?
  [ "$rc" -eq 0 ] && [ "$H_OK" = yes ] && { [ -z "${1:-}" ] || [ "$H_USER" = "$1" ]; }
}
# ---- end Hermes detection ----

# Which WizardOS does this user already have? alongside | fresh | none. Re-running the command updates a box, and
# an update must keep the box's mode: a fresh box whose owner also runs Hermes on the host stays fresh.
wos_mode() {  # wos_mode user
  local h; h="$(home_of "$1")"
  if [ -n "$h" ] && [ -f "$h/.wizard-os/alongside.json" ]; then echo alongside
  # An alongside attempt that failed before `wam alongside` wrote its record still leaves the App Manager running:
  # its release read-back says alongside, so a re-run finishes that install instead of starting a fresh one.
  elif [ -n "$h" ] && grep -qE '"mode": *"alongside"' "$h/.wizard-os/release.json" 2>/dev/null; then echo alongside
  elif [ -n "$h" ] && [ -f "$h/.wizard-os/apps.json" ]; then echo fresh
  else echo none; fi
}
# A fresh WizardOS already on this box: under the wizard user, or a Runtipi it runs, with no alongside record here.
fresh_box() {  # fresh_box [user]
  local u="${1:-$(id -un)}"
  [ "$(wos_mode "$u")" = alongside ] && return 1
  [ "$(wos_mode "$u")" = fresh ] || [ "$(wos_mode "$WUSER")" = fresh ] && return 0
  # Runtipi is also started by alongside host preparation. Without an explicit fresh receipt, a verified
  # existing host Hermes wins over that container heuristic (including root reruns for a named owner).
  has_hermes && return 1
  { docker ps --format '{{.Names}}' 2>/dev/null || sudo -n docker ps --format '{{.Names}}' 2>/dev/null; } | grep -qx runtipi
}
# Users (root, uid >= 1000) whose WizardOS is alongside (re-runs keep it).
alongside_users() {
  local name uid home
  while IFS=: read -r name _ uid _ _ home _; do
    case "$uid" in ''|*[!0-9]*) continue ;; esac
    { [ "$uid" -eq 0 ] || { [ "$uid" -ge 1000 ] && [ "$uid" -lt 65534 ]; }; } || continue
    [ -n "$home" ] && [ -f "$home/.wizard-os/alongside.json" ] && echo "$name"
  done < <(getent passwd)
  return 0
}
# Auto mode picks alongside only on a first install next to a Hermes; WIZARD_MODE=alongside forces it.
want_alongside() {  # want_alongside [user]
  [ "$MODE" = alongside ] && return 0
  [ "$MODE" = auto ] && has_hermes "${1:-}" && ! fresh_box "${1:-}"
}
# ---- end mode helpers ----

# Running inside a Hermes agent (a chat asked its agent to install WizardOS)? Then the install must never restart
# the Hermes gateway synchronously: that kills the agent running this script and its reply. WIZARD_AGENT_SAFE=1|0
# forces it either way.
in_hermes_agent() {
  case "${WIZARD_AGENT_SAFE:-}" in 1) return 0 ;; 0) return 1 ;; esac
  [ "${_HERMES_GATEWAY:-}" = 1 ] || [ -n "${HERMES_SESSION_PLATFORM:-}" ] || [ -n "${HERMES_GATEWAY_SESSION:-}" ] \
    || [ "${HERMES_AGENT:-}" = true ] && return 0
  local pid=$$ _i
  for _i in $(seq 1 40); do   # or any ancestor process is a Hermes gateway
    pid="$(_ppid "$pid")"
    case "$pid" in ''|0|1) return 1 ;; esac
    is_gateway_pid "$pid" && return 0
  done
  return 1
}
docker_mode() {  # rootless | rootful | none, for user $1
  local uid; uid="$(getent passwd "${1:-$(id -un)}" | cut -d: -f3)"
  if [ -S "${WIZARD_RUN_ROOT:-/run/user}/${uid:-x}/docker.sock" ] || case "${DOCKER_HOST:-}" in unix:///run/user/*) true ;; *) false ;; esac; then
    echo rootless
  elif [ -S /var/run/docker.sock ] || command -v docker >/dev/null 2>&1; then echo rootful
  else echo none; fi
}

# Read-only preflight: what the installer found and what it would do. Changes nothing.
preflight() {
  local rc=0 plan ver svc
  say "WizardOS preflight (read-only: nothing is installed or changed)"
  echo "running as:        $(id -un) (uid $(id -u))${SUDO_USER:+, via sudo from $SUDO_USER}"
  if in_hermes_agent; then echo "run by an agent:   yes (a Hermes agent started this; its gateway restart will be deferred)"
  else echo "run by an agent:   no"; fi
  pick_hermes || rc=$?
  if [ "$rc" -eq 2 ]; then
    echo "Hermes found:      SEVERAL (pick one with WIZARD_HERMES_USER=<user> or HERMES_HOME=<path>):"
    printf '%s\n' "$HERMES_FOUND" | while IFS='|' read -r u hh b s _; do echo "  - user $u, home $hh, command $b ($s)"; done
    plan="stop: several Hermes installs, none picked"
  elif [ "$rc" -eq 1 ]; then
    echo "Hermes found:      none"
  else
    echo "Hermes owner:      $H_USER"
    echo "Hermes home:       $H_HOME"
    echo "hermes command:    $H_BIN"
    svc="$(printf '%s' "$H_SRC" | tr ',' '\n' | { grep -E '^(systemd|process)' || true; } | tr '\n' ' ')"
    echo "service:           ${svc:-not running as a service}"
    if [ "$H_OK" = yes ] && { [ "$H_USER" = "$(id -un)" ] || [ "$(id -u)" -eq 0 ]; }; then
      if [ "$H_USER" = "$(id -un)" ]; then ver="$(HERMES_HOME="$H_HOME" timeout 20 "$H_BIN" --version 2>/dev/null </dev/null | head -1 || true)"
      else ver="$(timeout 20 runuser -u "$H_USER" -- env HERMES_HOME="$H_HOME" "$H_BIN" --version 2>/dev/null </dev/null | head -1 || true)"; fi
      echo "Hermes version:    ${ver:-unknown}"
      # Informational only: the installer never resets the owner's settings.
      if [ -r "$H_HOME/config.yaml" ]; then
        grep -qE '^[[:space:]]*api_server:' "$H_HOME/config.yaml" && echo "note:              config.yaml has its own platforms.api_server block (kept as is)"
        grep -qE '^mcp_servers:' "$H_HOME/config.yaml" && echo "note:              config.yaml already has mcp_servers (the wizard entry is added next to them)"
        [ -e "$H_HOME/plugins/wizard-os" ] && echo "note:              a wizard-os plugin already exists in $H_HOME/plugins"
        [ -d "$H_HOME/profiles" ] && echo "note:              Hermes profiles exist; the home above is the one linked"
      fi
    elif [ "$H_OK" = unverified ]; then
      echo "note:              a gateway runs as $H_USER, but $(id -un) can't read its home; run this as $H_USER or root"
    fi
  fi
  echo "docker:            $(docker_mode "${H_USER:-$(id -un)}")"
  if [ "$(id -u)" -ne 0 ]; then
    if sudo -n true 2>/dev/null; then echo "needs root once:   no (passwordless sudo is available)"
    elif named_host_ready; then echo "needs root once:   no (Docker, the runtime, linger and Tailscale operator are already in place)"
    else
      local rn; rn="$(root_needs)"
      echo "needs root once:   ${rn:-host preparation} (the agent's start shows the owner a one-time approval link)"
    fi
  fi
  echo "existing WizardOS: $(wos_mode "$(id -un)") for $(id -un)$( [ "$(id -un)" = "$WUSER" ] || echo ", $(wos_mode "$WUSER") for $WUSER")"
  if [ -z "${plan:-}" ] && [ "$MODE" != fresh ]; then
    if [ "$rc" -eq 0 ] && [ "$H_OK" != yes ]; then plan="stop: existing Hermes cannot be verified"
    elif [ "$rc" -eq 1 ] && { [ "$MODE" = alongside ] || [ -n "${WIZARD_HERMES_USER:-}${HERMES_HOME:-}" ]; }; then
      plan="stop: selected Hermes was not found"
    fi
  fi
  if [ -z "${plan:-}" ]; then
    if [ "$MODE" = fresh ]; then plan="fresh (WIZARD_MODE=fresh)"
    elif [ "$rc" -eq 0 ] && [ "$(wos_mode "$H_USER")" = alongside ]; then plan="alongside as $H_USER (re-run: keeps alongside)"
    elif [ "$rc" -eq 0 ] && [ "$H_OK" = yes ] && want_alongside "$H_USER"; then
      if [ "$H_USER" = "$(id -un)" ] || [ "$(id -u)" -eq 0 ]; then plan="alongside as $H_USER, next to $H_HOME"
      else plan="stop: this Hermes belongs to $H_USER; run the command as $H_USER or as root"; fi
    elif [ "$rc" -eq 0 ] && [ "$H_OK" = unverified ] && [ "$MODE" = auto ] && ! fresh_box; then
      plan="stop: Hermes runs as $H_USER; run the command as $H_USER or as root"
    elif [ "$(id -u)" -eq 0 ]; then plan="fresh, as the $WUSER user (created if missing)"
    else plan="fresh, as $(id -un)"; fi
  fi
  echo "would install:     $plan"
  echo
  echo "Nothing was changed. To install: curl -fsSL aiwizards.com/os.sh | bash"
  echo "From an agent (no terminal, command time limits): $START_CMD, then $STATUS_CMD"
}

# Forwarded to every re-exec of this script (sudo -i drops the environment).
fwd_env() {
  printf '%s\n' WAM_IMAGE="${WAM_IMAGE:-}" WAM_DIR="${WAM_DIR:-}" WAM_REF="${WAM_REF:-}" \
    WIZARD_RELEASE="${WIZARD_RELEASE:-}" WIZARD_RELEASE_BASE="${WIZARD_RELEASE_BASE:-}" WIZARD_STRICT="${WIZARD_STRICT:-}" \
    WIZARD_CHANNEL="${WIZARD_CHANNEL:-}" \
    WIZARD_HERMES_PROMOTION="${WIZARD_HERMES_PROMOTION:-}" \
    WAM_REPO="$REPO" WIZARD_UX_IMAGE="${WIZARD_UX_IMAGE:-}" WIZARD_AGENT_SERVICE_IMAGE="${WIZARD_AGENT_SERVICE_IMAGE:-}" \
    WIZARD_SHELL_IMAGE="${WIZARD_SHELL_IMAGE:-}" WIZARD_PRIVATE_ACCESS="${WIZARD_PRIVATE_ACCESS:-tailscale}" \
    WIZARD_AGENT_SAFE="$AGENT_SAFE" WIZARD_RESTART_DELAY="${WIZARD_RESTART_DELAY:-}" \
    WIZARD_DETACHED="${WIZARD_DETACHED:-}" WIZARD_TAILSCALE_WAIT="${WIZARD_TAILSCALE_WAIT:-}" \
    WIZARD_INSTALL_RUNNER_PID="${WIZARD_INSTALL_RUNNER_PID:-}" WIZARD_PRIVATE_FIRST="${WIZARD_PRIVATE_FIRST:-}" \
    WIZARD_BROWSER_BOUNDARY="${WIZARD_BROWSER_BOUNDARY:-}" WIZARD_MESSENGER_DEFAULT="${WIZARD_MESSENGER_DEFAULT:-}" \
    WIZARD_STOCK_RUNTIPI="${WIZARD_STOCK_RUNTIPI:-}" WIZARD_STOCK_STORE="${WIZARD_STOCK_STORE:-}"
}
# Cloud-init can race logind's D-Bus startup. Retry, but never hide exhaustion.
enable_linger() {
  local user="$1" attempt rc=1
  for attempt in 1 2 3 4; do
    if loginctl enable-linger "$user"; then
      return 0
    else
      rc=$?
    fi
    if [ "$attempt" -lt 4 ]; then
      printf 'Waiting for logind before enabling linger for %s (attempt %s/4)\n' "$user" "$attempt" >&2
      sleep "$((attempt * 2))"
    fi
  done
  # logind can stay unresponsive for minutes after fresh-server apt upgrades.
  # user@UID pulls in user-runtime-dir@UID and the user's sockets.target (including
  # dbus.socket on supported Ubuntu/Debian hosts); keep the later bus-socket wait.
  # Only root may bypass logind. Restrict this fallback to ordinary account names:
  # logind C-escapes unusual names in its linger filename rather than using them raw.
  local uid; uid="$(id -u "$user" 2>/dev/null)" || uid=""
  if [ -n "$uid" ] && [ "$(id -u)" -eq 0 ] && [[ "$user" =~ ^[a-zA-Z0-9_-]+\$?$ ]] \
     && install -d -m 0755 /var/lib/systemd/linger && touch "/var/lib/systemd/linger/$user"; then
    # mkdir/touch do not use logind's SELinux label-aware helpers. Restore policy
    # labels when available, and never claim success if that or manager start fails.
    if command -v restorecon >/dev/null 2>&1; then
      restorecon /var/lib/systemd/linger "/var/lib/systemd/linger/$user" || return "$rc"
    fi
    if systemctl start "user@$uid.service"; then
      printf 'logind did not answer; enabled linger for %s directly\n' "$user" >&2
      return 0
    fi
  fi
  printf 'Could not enable linger for %s after 4 attempts\n' "$user" >&2
  return "$rc"
}
# as_user <user> <mode> [HERMES_HOME]: run this installer again as <user> (a user session bus, no root left over).
# Never `curl | bash`: a retried curl could run a partial script and then all of it again (#499). Download into a
# private temporary file, open it, remove it, and hand only the open file to <user>'s bash as stdin. (No `$` may go
# into the command itself: `sudo -i` leaves `$` for the login shell to expand.) That bash runs `source <(cat)`: the whole
# script is read before any of it runs, and stdin is left at its end. A plain `bash <&3` read the script as it went
# from the same stdin its commands inherit, so a step that read stdin (inside install.sh) swallowed the rest and the
# steps after install.sh (read-back, release.json) never ran, with exit 0 (#1188). Not `source /dev/stdin`: that
# reopens the root-only temporary file as <user> (Permission denied).
as_user() {
  local u="$1" m="$2" uid t; uid="$(id -u "$u")"
  local -a env; mapfile -t env < <(fwd_env)
  enable_linger "$u" >/dev/null 2>&1 || true   # user units (API, dashboard) need the user's manager
  for _ in $(seq 1 "${WIZARD_BUS_WAIT:-30}"); do [ -S "/run/user/$uid/bus" ] && break; sleep 1; done
  t="$(mktemp "${TMPDIR:-/tmp}/wizard-os-get.XXXXXX")"
  if ! wizard_fetch "$(repo_raw get.sh)" "$t"; then
    rm -f "$t"; echo "Could not download the installer ($(repo_raw get.sh)); run the same command again." >&2; exit 1
  fi
  exec 3<"$t"; rm -f "$t"
  if [ "${AS_USER_RETURN:-0}" = 1 ]; then   # four users: root finishes after the apps account's phase
    sudo -iu "$u" env XDG_RUNTIME_DIR="/run/user/$uid" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" \
      "${env[@]}" WIZARD_GITHUB=0 WIZARD_MODE="$m" ${3:+HERMES_HOME="$3"} bash -c 'source <(cat)' <&3 3<&-
    return
  fi
  exec sudo -iu "$u" env XDG_RUNTIME_DIR="/run/user/$uid" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" \
    "${env[@]}" WIZARD_GITHUB=0 WIZARD_MODE="$m" ${3:+HERMES_HOME="$3"} bash -c 'source <(cat)' <&3 3<&-
}
prepare_server() {  # root only: base packages and Docker (Docker is left alone when it is new enough)
  say "Preparing the server"
  export DEBIAN_FRONTEND=noninteractive
  # Fresh Ubuntu boots may still be applying automatic security updates. Let
  # apt wait for dpkg instead of failing the whole install on its frontend lock.
  say "Waiting for Ubuntu's automatic updates to finish, if needed (up to 10 minutes)"
  apt-get -o DPkg::Lock::Timeout=600 update -qq
  apt-get -o DPkg::Lock::Timeout=600 install -y -qq ca-certificates curl git python3 python3-yaml gh sudo >/dev/null
  if ! command -v docker >/dev/null || [ "$(docker version --format '{{.Server.Version}}' 2>/dev/null | cut -d. -f1)" -lt 28 ] 2>/dev/null; then
    local ds; ds="$(mktemp)"
    wizard_fetch https://get.docker.com "$ds" || { rm -f "$ds"; echo "Could not download Docker's installer; run the same command again." >&2; exit 1; }
    sh "$ds" >/dev/null; rm -f "$ds"
  fi
  systemctl enable --now docker >/dev/null 2>&1 || true
}
stop_several() {
  echo "Found more than one Hermes on this box, so WizardOS doesn't know which one to install next to:" >&2
  printf '%s\n' "$HERMES_FOUND" | while IFS='|' read -r u hh _ s _; do echo "  - user $u, Hermes home $hh ($s)" >&2; done
  echo "Pick one and run the command again, e.g.:" >&2
  echo "  curl -fsSL aiwizards.com/os.sh | WIZARD_HERMES_USER=<user> bash      (or HERMES_HOME=<path>)" >&2
  echo "Nothing was changed. 'WIZARD_CHECK=1' shows what the installer finds without changing anything." >&2
  exit 2
}

[ -n "${HOME:-}" ] || { HOME="$(home_of "$(id -un)")"; export HOME; }   # a system service may run us without HOME/USER
[ -n "${USER:-}" ] || { USER="$(id -un)"; export USER; }
# ---- detached install for agents: `| bash -s start` and `| bash -s status` ----
# An agent's command has no terminal and a time limit (a full install takes longer). `start` hands the normal install
# to a detached runner (a transient systemd unit; setsid nohup without systemd) and returns within seconds. The runner
# writes ~/.wizard-os/install.log and ~/.wizard-os/install-status.json (state running|needs_owner|done|failed, step,
# tailscale_login_url, wizard_url, message); `status` prints a short block from them. Scripts that run as another
# user report through marker lines in the output ("[wizard-os] owner-action: ...", "[wizard-os] wizard-url: ..."),
# so the runner stays the only writer of the status file.
WOS_DIR="$HOME/.wizard-os"
STATUS_FILE="$WOS_DIR/install-status.json"
INSTALL_LOG="$WOS_DIR/install.log"
INSTALL_LOCK="$WOS_DIR/install.lock"
START_CMD="curl -fsSL https://aiwizards.com/os.sh | bash -s start"
STATUS_CMD="curl -fsSL https://aiwizards.com/os.sh | bash -s status"
install_running() {  # true while a runner holds the install lock
  [ -e "$INSTALL_LOCK" ] || return 1
  command -v flock >/dev/null || return 1
  ! flock -n "$INSTALL_LOCK" true 2>/dev/null
}
# The runner's line processor: append each line to install.log (without colors) and keep install-status.json current.
# shellcheck disable=SC2016
STATUS_PY='
import json, os, re, sys, time
path, log_path = sys.argv[1], sys.argv[2]
mode = sys.argv[3]
def load():
    try:
        with open(path) as f: return json.load(f)
    except (OSError, ValueError): return {}
def save(st):
    st["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    tmp = path + ".tmp"
    with open(tmp, "w") as f: json.dump(st, f, indent=2); f.write("\n")
    os.chmod(tmp, 0o600); os.replace(tmp, path)
ansi = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
url = re.compile(r"https://\S+")
def boot_id():   # a reader that sees another boot id knows this run was cut short by a reboot (wam updates)
    try:
        with open("/proc/sys/kernel/random/boot_id") as f: return f.read().strip() or None
    except OSError: return None
if mode == "begin":
    save({"state": "running", "step": "starting", "tailscale_login_url": None, "wizard_url": None, "message": "",
          "notes": [], "restart_pending": False, "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
          "pid": int(sys.argv[4]), "boot_id": boot_id()})
    sys.exit(0)
if mode == "end":
    st, rc = load(), int(sys.argv[4])
    # A finished box-only install keeps a still-pending Tailscale sign-in link (wizard-app-manager#808).
    st["tailscale_login_url"] = st.get("tailscale_login_url") if rc or st.get("login_pending") else None
    st["state"] = "done" if rc == 0 else "failed"
    st["exit_code"] = rc
    st["failure_reason"] = None
    if rc:
        try:
            pick = None
            # install.sh records exactly why it failed in install-outcome.json (status failed, the `failed` list);
            # that is the reason when this run wrote it. Its closing advice ("Re-run the same curl command once it
            # is fixed. Recorded in ...") is not (wizard-os#1171).
            try:
                with open(os.path.join(os.path.dirname(path), "install-outcome.json")) as f: out = json.load(f)
                if (isinstance(out, dict) and out.get("status") == "failed"
                        and str(out.get("at") or "") >= str(st.get("started_at") or "")):
                    why = [ansi.sub("", str(s)).strip() for s in out.get("failed") or [] if str(s).strip()]
                    pick = "; ".join(why) or None
            except (OSError, ValueError): pass
            with open(log_path, "rb") as f:
                f.seek(0, os.SEEK_END); f.seek(max(0, f.tell() - 4096))
                lines = [ansi.sub("", s).strip() for s in f.read().decode("utf-8", "replace").splitlines() if s.strip()]
            # The read-back summary ("-> install-failed; recorded in ...") and report noise are not the
            # cause; prefer the last real error line, and never echo credentials into the status file.
            noise = re.compile(r"^(->|PASS |FAIL |DRIFT |fix:|Wizard ?OS \S+: what runs vs the release|\[wizard-os\] )")
            # The closing advice and summary heading of install.sh are never the cause either (wizard-os#1171).
            advice = re.compile(r"(?i)^(re-run the same curl command|wizardos did not finish installing:|wizardos is "
                                r"installed, but not everything is working:)")
            # A pipe whose reader quit early ("printf: write error: Broken pipe") is never the cause (#1164).
            pipe = re.compile(r"(?i)write error: broken pipe\s*$")
            errs = [s for s in lines if not noise.match(s) and not advice.match(s) and not pipe.search(s)]
            hits = [s for s in errs if re.search(r"(?i)\b(error|fatal|failed|refus|denied|cannot|not found|abort)", s)]
            # The failure summary of install.sh: one "  - <why>" line per reason, right after its heading.
            head = max([i for i, s in enumerate(lines) if s.lower().startswith("wizardos did not finish installing:")],
                       default=None)
            listed = []
            if head is not None:
                for s in lines[head + 1:]:
                    if not s.startswith("- "): break
                    listed.append(s[2:].strip())
            pick = pick or ("; ".join(listed) if listed else None) or (hits or errs or lines or [None])[-1]
            pick = re.sub(r"^- ", "", pick) if pick else pick
            if pick:
                pick = re.sub(r"(?i)(\w+://)[^/\s:@]+(:[^/\s@]*)?@", r"\1***@", pick)
                pick = re.sub(r"(?i)\b(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})", "***", pick)
                pick = re.sub(r"(?i)\b(token|password|passwd|secret|api[_-]?key|authorization)(\s*[=:]\s*)(bearer\s+|basic\s+)?\S+", r"\1\2\3***", pick)
                pick = re.sub(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}", r"\1 ***", pick)
                pick = re.sub(r"(?i)([?&](?:token|key|sig|signature|access_token|auth)=)[^&\s]+", r"\1***", pick)
            st["failure_reason"] = pick[-1000:] if pick else None
        except OSError: pass
    st["approval_url"] = st["owner_url"] = None
    if rc == 3 and st.get("admin_command") and st.get("admin_message"):
        st["state"], st["message"] = "needs_admin", st["admin_message"]
        save(st); sys.exit(0)
    if rc == 0:
        msg = "WizardOS is installed."
        if not st.get("wizard_url"):
            msg += " It is box-only for now (no private Wizard link yet)."
    else:
        msg = "WizardOS did not finish installing (exit %d). The last log lines show why." % rc
    notes = st.get("notes") or []
    if notes: msg += " " + " ".join(notes)
    if rc == 0 and st.get("restart_pending"):
        msg += " Hermes restarts once in about 20 seconds; the chat goes quiet for about a minute."
    st["message"] = msg
    save(st); sys.exit(0)
st = load()
pid = int(sys.argv[4])   # follow the log get.sh writes until that process is gone (a leftover child cannot hold this)
def alive():
    try: os.kill(pid, 0); return True
    except ProcessLookupError: return False
    except PermissionError: return True
def handle(line):
    s, changed = ansi.sub("", line).strip(), True
    if s.startswith("==> "):
        st["step"] = s[4:]
    elif s.startswith("[wizard-os] owner-action:"):
        m = url.search(s)
        st["state"], st["tailscale_login_url"] = "needs_owner", m.group(0) if m else None
        st["message"] = s.split(":", 1)[1].strip()
    elif s.startswith("[wizard-os] owner-step:"):
        # An owner action that is not a sign-in (e.g. turn on HTTPS certificates); the runner keeps waiting.
        m = url.search(s)
        st["state"], st["owner_url"] = "needs_owner", m.group(0) if m else None
        st["message"] = s.split(":", 1)[1].replace(m.group(0) if m else "\0", "").strip()
    elif s.startswith("[wizard-os] owner-approval:"):
        m = re.search(r"https?://\S+", s)
        st["state"], st["approval_url"] = "needs_owner", m.group(0) if m else None
        st["message"] = s.split(":", 1)[1].replace(m.group(0) if m else "\0", "").strip()
    elif s.startswith("[wizard-os] admin-command:"):
        st["admin_command"] = s.split(":", 1)[1].strip()
    elif s.startswith("[wizard-os] owner-admin:"):
        st["approval_url"], st["admin_message"] = None, s.split(":", 1)[1].strip()
    elif s.startswith("[wizard-os] note-once:"):
        st["notice"] = s.split(":", 1)[1].strip()
    elif s.startswith("[wizard-os] owner-action-done"):
        st["state"], st["tailscale_login_url"], st["message"] = "running", None, ""
        st["approval_url"], st["notice"], st["owner_url"] = None, None, None
    elif s.startswith("[wizard-os] login-pending:"):
        m = url.search(s)
        st["tailscale_login_url"], st["login_pending"] = (m.group(0), True) if m else (None, False)
    elif s.startswith("[wizard-os] wizard-url:"):
        m = url.search(s)
        st["wizard_url"] = m.group(0) if m else None
    elif s.startswith("[wizard-os] note:"):
        note = s.split(":", 1)[1].strip()
        if note not in st.setdefault("notes", []): st["notes"].append(note)
    elif s.startswith("Hermes will restart in"):
        st["restart_pending"] = True
    else:
        changed = False
    if changed: save(st)
if mode == "stream":
    # This projection runs AS the selected owner, never root. User-controlled paths/symlinks cannot
    # redirect a privileged write, and the agent can monitor its own normal status command.
    import fcntl
    lock = open(os.path.join(os.path.dirname(path), "install.lock"), "w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    st = {"state": "running", "step": "administrator host preparation", "tailscale_login_url": None,
          "wizard_url": None, "message": "", "notes": [], "restart_pending": False, "pid": pid,
          "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "boot_id": boot_id()}
    save(st)
    with open(log_path, "w") as projected:
        os.chmod(log_path, 0o600)
        for line in sys.stdin:
            projected.write(line); projected.flush(); handle(line)
    sys.exit(0)
with open(log_path, errors="replace") as log:
    buf = ""
    while True:
        chunk = log.readline()
        if chunk:
            buf += chunk
            if buf.endswith("\n"): handle(buf); buf = ""
            continue
        if not alive():
            rest = log.read()
            for line in (buf + rest).splitlines(): handle(line)
            break
        time.sleep(0.3)
'
install_status() {  # the short block for the owner's agent
  if [ ! -f "$STATUS_FILE" ]; then
    echo "WizardOS install: not started on this box for $(id -un)."
    echo "Start it with:"; echo "$START_CMD"
    tailscale_line   # also here: the Wizard account on a root install has no status of its own, but has wam
    return 0
  fi
  local state
  state="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("state",""))' "$STATUS_FILE" 2>/dev/null || true)"
  if { [ "$state" = running ] || [ "$state" = needs_owner ]; } && ! install_running; then
    state=stopped   # the runner is gone without a final status (killed, or the box rebooted)
  fi
  python3 - "$STATUS_FILE" "$state" <<'PY'
import json, sys
st, state = json.load(open(sys.argv[1])), sys.argv[2]
print(f"WizardOS install: {state}")
if state in ("running", "needs_owner"):
    print(f"Step: {st.get('step') or 'starting'}")
    if st.get("approval_url"):
        if st.get("notice"): print(f"Note: {st['notice']}")
        print(f"Owner action: {st.get('message') or 'Open this link and enter your server password once to approve the WizardOS install:'}")
        print(st["approval_url"])
    elif st.get("tailscale_login_url"):
        print("Owner action: Open this link to connect your Wizard to your Tailscale:")
        print(st["tailscale_login_url"])
    elif st.get("owner_url"):
        print(f"Owner action: {st.get('message') or 'Open this link:'}")
        print(st["owner_url"])
    elif state == "needs_owner" and st.get("message"):
        print(f"Owner action: {st['message']}")
elif state == "done":
    print(st.get("message") or "WizardOS is installed.")
    if st.get("login_pending") and st.get("tailscale_login_url"):
        print("Owner action: Open this link to connect your Wizard to your Tailscale:")
        print(st["tailscale_login_url"])
    if st.get("wizard_url"):
        print("Your private Wizard link (open it on a device signed in to your Tailscale):")
        print(st["wizard_url"])
elif state == "needs_admin":
    print(f"Owner action: {st.get('message')}")
    print(st.get("admin_command") or "")
elif state in ("stopped", "interrupted"):
    print("The install stopped before it finished (the runner is gone, e.g. the box restarted). Run the start command again to retry.")
else:
    print(st.get("message") or "WizardOS did not finish installing.")
    if st.get("failure_reason"):
        print(f"Why: {st['failure_reason']}")
    if st.get("login_pending") and st.get("tailscale_login_url"):
        print("Owner action: Open this link to connect your Wizard to your Tailscale:")
        print(st["tailscale_login_url"])
PY
  if [ "$state" = failed ] || [ "$state" = stopped ] || [ "$state" = interrupted ]; then
    echo "Last 20 lines of $INSTALL_LOG:"
    tail -n 20 "$INSTALL_LOG" 2>/dev/null | sed 's/\x1b\[[0-9;]*[A-Za-z]//g' || true
  fi
  tailscale_line
}
tailscale_line() {  # the box's Tailscale against the minimum safe version, with the one fix (wizard-app-manager#1757)
  # A root install keeps its status in /root but the App Manager in its Wizard account ($WUSER): ask that one, as it.
  local wam="$HOME/.local/bin/wam" whome="" as=()
  [ -x "$wam" ] || wam="$(command -v wam || true)"
  if [ -z "$wam" ] && [ "$(id -u)" -eq 0 ] && whome="$(getent passwd "$WUSER" | cut -d: -f6)" &&
     [ -n "$whome" ] && [ -x "$whome/.local/bin/wam" ]; then
    wam="$whome/.local/bin/wam"
    if command -v runuser >/dev/null 2>&1; then as=(runuser -u "$WUSER" -- env HOME="$whome"); fi
  fi
  if [ -n "$wam" ] && command -v tailscale >/dev/null 2>&1; then
    timeout 30 ${as[@]+"${as[@]}"} "$wam" tailscale 2>/dev/null || true
  fi
}
docker_group_member() {  # the account is in the docker group (/etc/group), whether or not this process has it yet
  getent group docker 2>/dev/null | cut -d: -f4 | tr ',' '\n' | grep -qx "$(id -un)"
}
install_runner() {  # internal: the detached runner. One at a time (flock); the final status is written before it exits.
  # After the one-time administrator approval, the owner's systemd user manager (and so this transient unit) can
  # predate the new docker group membership until the next login/reboot. Pick the group up here instead of failing.
  if [ "$(id -u)" -ne 0 ] && [ -z "${WIZARD_RUNNER_SG:-}" ] && ! docker info >/dev/null 2>&1 &&
     docker_group_member && command -v sg >/dev/null; then
    export WIZARD_RUNNER_SG=1
    exec sg docker -c "exec /bin/bash $(printf '%q' "$WOS_DIR/get.sh") __runner"
  fi
  exec 9>"$INSTALL_LOCK"
  flock -n 9 || { echo "A WizardOS install is already running." >&2; exit 0; }
  # The settings stay (0600) for this whole run, not just its first read: when Ubuntu's needrestart (after an
  # automatic upgrade) or a manual restart starts this runner again, it must install the same release, not fall
  # back to stable halfway through an update. The unit also refuses outside stops (install_start), and the file is
  # removed when the run ends.
  [ ! -f "$WOS_DIR/install-env" ] || mv -f "$WOS_DIR/install-env" "$WOS_DIR/install-env.run"
  [ ! -f "$WOS_DIR/install-env.run" ] || { set -a; . "$WOS_DIR/install-env.run"; set +a; }
  export WIZARD_DETACHED=1 WIZARD_INSTALL_RUNNER_PID=$$
  : > "$INSTALL_LOG"; chmod 600 "$INSTALL_LOG"
  python3 -c "$STATUS_PY" "$STATUS_FILE" "$INSTALL_LOG" begin $$
  local rc=0 gpid fpid
  if [ "$(id -u)" -eq 0 ] && [ -n "${WIZARD_HERMES_USER:-}" ] &&
     [ "$WIZARD_HERMES_USER" != root ] && pick_hermes && [ "$H_OK" = yes ]; then
    # Keep administrator state root-owned, but stream a progress projection under the owner's UID.
    # Never source scripts/env or write as root through a directory controlled by the named account.
    local oh; oh="$(home_of "$H_USER")/.wizard-os"
    runuser -u "$H_USER" -- mkdir -p "$oh"
    runuser -u "$H_USER" -- chmod 700 "$oh"
    local -a codes
    set +e
    bash "$WOS_DIR/get.sh" </dev/null 2>&1 9>&- | tee -a "$INSTALL_LOG" |
      runuser -u "$H_USER" -- /usr/bin/python3 -c "$STATUS_PY" "$oh/install-status.json" "$oh/install.log" stream $$ 9>&-
    codes=("${PIPESTATUS[@]}")
    set -e
    rc="${codes[0]}"
    [ "${codes[1]}" = 0 ] && [ "${codes[2]}" = 0 ] || rc=1
    runuser -u "$H_USER" -- /usr/bin/python3 -c "$STATUS_PY" "$oh/install-status.json" "$oh/install.log" end "$rc"
    python3 -c "$STATUS_PY" "$STATUS_FILE" "$INSTALL_LOG" end "$rc"
    rm -f "$WOS_DIR/install-env.run"
    return 0
  fi
  bash "$WOS_DIR/get.sh" </dev/null >>"$INSTALL_LOG" 2>&1 9>&- &
  gpid=$!
  python3 -c "$STATUS_PY" "$STATUS_FILE" "$INSTALL_LOG" follow "$gpid" </dev/null 9>&- &
  fpid=$!
  wait "$gpid" || rc=$?
  wait "$fpid" || true
  # The final state is written before this runner exits; a deferred Hermes restart waits for that exit.
  python3 -c "$STATUS_PY" "$STATUS_FILE" "$INSTALL_LOG" end "$rc"
  rm -f "$WOS_DIR/install-env.run"
  exit 0
}
install_start() {
  command -v python3 >/dev/null || { echo "The detached install needs python3 (apt-get install -y python3), then run the start command again." >&2; exit 1; }
  command -v flock >/dev/null || { echo "The detached install needs flock (util-linux), then run the start command again." >&2; exit 1; }
  mkdir -p "$WOS_DIR"; chmod 700 "$WOS_DIR" 2>/dev/null || true
  exec 8>"$WOS_DIR/install.start.lock"   # two starts at once: the second waits here, then sees the first running
  flock -w 30 8 || { echo "Another start is in progress; run the status command." >&2; exit 0; }
  if install_running; then
    echo "A WizardOS install is already running; not starting a second one."
    install_status; return 0
  fi
  # This exact installer runs detached: this file when run from a file, else the same source the command came from.
  local src="${BASH_SOURCE[0]:-}"
  if [ -n "$src" ] && [ -f "$src" ]; then cp "$src" "$WOS_DIR/get.sh.tmp"
  else wizard_fetch "${WIZARD_GET_SH_URL:-$(repo_raw get.sh)}" "$WOS_DIR/get.sh.tmp"; fi
  mv "$WOS_DIR/get.sh.tmp" "$WOS_DIR/get.sh"
  # The settings this command was given, for the runner only (0600, deleted once read; never printed).
  # Detached is for agents: the Hermes restart is always deferred (WIZARD_AGENT_SAFE=0 still forces it off).
  local safe=1; [ "${WIZARD_AGENT_SAFE:-}" = 0 ] && safe=0
  ( umask 077; WIZARD_AGENT_SAFE="$safe" python3 -c '
import os, re, shlex
skip = {"WIZARD_DETACHED", "WIZARD_INSTALL_RUNNER_PID", "WIZARD_CHECK"}
for k in sorted(os.environ):
    if (re.fullmatch(r"(WIZARD|WAM)_[A-Z0-9_]+", k) or k in ("HERMES_HOME", "GITHUB_TOKEN")) and k not in skip:
        print(f"{k}={shlex.quote(os.environ[k])}")' > "$WOS_DIR/install-env" )
  rm -f "$STATUS_FILE"
  local -a run=(); local unit; unit="wizard-os-install-$(date +%s)"
  local xdg="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
  if command -v systemd-run >/dev/null; then
    # RefuseManualStop: needrestart restarts every service after an automatic upgrade, which killed a running
    # install mid-way (half-recreated containers) and started it again; an install is never restarted from outside.
    if [ "$(id -u)" -eq 0 ]; then run=(systemd-run --quiet --collect --unit "$unit" --property=RefuseManualStop=yes)
    elif [ -S "$xdg/bus" ]; then
      run=(env XDG_RUNTIME_DIR="$xdg" DBUS_SESSION_BUS_ADDRESS="unix:path=$xdg/bus" systemd-run --user --quiet --collect
           --unit "$unit" --property=RefuseManualStop=yes --setenv=XDG_RUNTIME_DIR="$xdg" --setenv=DBUS_SESSION_BUS_ADDRESS="unix:path=$xdg/bus")
    fi
  fi
  # Its own unit, outside the agent's process tree: the Hermes restart at the end cannot take the install with it.
  if [ ${#run[@]} -eq 0 ] || ! "${run[@]}" --setenv=HOME="$HOME" --setenv=USER="$USER" --setenv=PATH="$PATH" \
      /bin/bash "$WOS_DIR/get.sh" __runner >/dev/null 2>&1 8>&-; then
    setsid nohup /bin/bash "$WOS_DIR/get.sh" __runner </dev/null >/dev/null 2>&1 8>&- &
  fi
  for _ in $(seq 1 40); do install_running && [ -f "$STATUS_FILE" ] && break; sleep 0.25; done
  if [ ! -f "$STATUS_FILE" ] && ! install_running; then
    echo "The WizardOS install did not start (its background runner exited at once). Nothing new was installed." >&2
    echo "Run the start command again; if it repeats, run: curl -fsSL https://aiwizards.com/os.sh | bash" >&2
    exit 1
  fi
  echo "WizardOS install started in the background (it can take 10-20 minutes)."
  echo "Check on it with:"
  echo "$STATUS_CMD"
}
named_host_ready() {
  [ -f "$HOME/runtipi/.env" ] && [ -S "/run/user/$(id -u)/bus" ] || return 1
  docker info >/dev/null 2>&1 || { docker_group_member && command -v sg >/dev/null &&
    sg docker -c 'docker info' >/dev/null 2>&1; } || return 1
  [ "${WIZARD_PRIVATE_ACCESS:-tailscale}" != tailscale ] ||
    { systemctl is-active --quiet tailscaled && tailscale debug prefs 2>/dev/null |
      python3 -c 'import json,os,sys; sys.exit(json.load(sys.stdin).get("OperatorUser") != os.environ.get("USER"))'; }
}
# Which host pieces this (non-root) owner still needs root for, as relay/page keys. Read-only; empty = none.
root_needs() {
  local -a n=(); local v
  { command -v git && command -v curl && command -v openssl &&
    { python3 -c 'import yaml' || /usr/bin/python3 -c 'import yaml'; }; } >/dev/null 2>&1 || n+=(packages)
  if ! command -v docker >/dev/null 2>&1; then n+=(docker)
  else
    v="$(docker version --format '{{.Server.Version}}' 2>/dev/null ||
       { docker_group_member && sg docker -c "docker version --format '{{.Server.Version}}'" 2>/dev/null </dev/null; } || true)"
    [ -z "$v" ] || [ "${v%%.*}" -ge 28 ] 2>/dev/null || n+=(docker)
    docker info >/dev/null 2>&1 || docker_group_member || n+=(docker_group)
  fi
  [ -f "$HOME/runtipi/.env" ] || n+=(runtipi)
  if [ "${WIZARD_PRIVATE_ACCESS:-tailscale}" = tailscale ]; then
    if ! command -v tailscale >/dev/null 2>&1; then n+=(tailscale tailscale_operator)
    elif ! tailscale debug prefs 2>/dev/null |
         python3 -c 'import json,os,sys; sys.exit(json.load(sys.stdin).get("OperatorUser") != os.environ.get("USER"))' 2>/dev/null; then
      n+=(tailscale_operator)
    fi
  fi
  echo "${n[*]:-}"
}
admin_command() {  # the one terminal command (last resort), for the selected owner/home
  printf 'curl -fsSL https://aiwizards.com/os.sh | sudo env WIZARD_HERMES_USER=%q HERMES_HOME=%q WIZARD_AGENT_SAFE=1 bash -s start' "$H_USER" "$H_HOME"
}
sudo_group_member() {  # in a group that Debian/Ubuntu/Fedora/Arch sudoers grant by default
  local g; for g in $(id -nG 2>/dev/null); do case "$g" in sudo|admin|wheel) return 0 ;; esac; done; return 1
}
# One-time owner approval through https://www.aiwizards.com/os-approve (the detached runner only; no terminal).
# A fresh RSA key pair lives in this process's memory only. The owner's browser encrypts the server password to its
# public key; the relay keeps only that ciphertext, hands it over once, and forgets it. Here it is decrypted in memory
# and piped straight into `sudo -S` for the ONE root step (host preparation), then dropped. It never reaches a file,
# an argument, the environment, the log or the status. A wrong password gets a fresh link (bounded); the relay being
# unreachable, an account that cannot sudo, or used-up tries end in the one terminal command instead.
# shellcheck disable=SC2016
APPROVE_PY='
import hashlib, json, os, secrets, subprocess, sys, time, urllib.error, urllib.request
cfg = json.loads(sys.argv[1])
PAGE = cfg["relay"].rstrip("/")
LABEL = "wizard-os-approve/v1:"
HDR = {"content-type": "application/json", "user-agent": "wizard-os-installer"}
def say(s): print(s, flush=True)
def api(p, body):
    req = urllib.request.Request(PAGE + "/api/" + p, data=json.dumps(body).encode(), headers=HDR, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as r: return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try: return e.code, json.loads(e.read() or b"{}")
        except ValueError: return e.code, {}
    except (OSError, ValueError): return 0, {}
def fallback(msg):
    say("[wizard-os] admin-command: " + cfg["admin_cmd"])
    say("[wizard-os] owner-admin: " + msg)
    sys.exit(3)
ADMIN = "an administrator of this server"
TERM = (" Run this once in your own terminal on the server (sudo asks for the password there, never in chat);"
        " your agent can then keep checking the normal status:")
def ossl(args, data=None):
    return subprocess.run(["openssl", *args], input=data, capture_output=True, check=True).stdout
def decrypt(pem, rid, ct):
    r, w = os.pipe()   # the private key reaches openssl through a pipe, never a file
    os.write(w, pem); os.close(w)
    try:
        return subprocess.run(["openssl", "pkeyutl", "-decrypt", "-inkey", "/dev/fd/%d" % r,
            "-pkeyopt", "rsa_padding_mode:oaep", "-pkeyopt", "rsa_oaep_md:sha256", "-pkeyopt", "rsa_mgf1_md:sha256",
            "-pkeyopt", "rsa_oaep_label:" + (LABEL + rid).encode().hex()],
            input=__import__("base64").b64decode(ct), capture_output=True, check=True, pass_fds=(r,)).stdout
    finally: os.close(r)
def elevate(pw):
    mark = "WIZARD-ELEVATED-" + secrets.token_hex(8)
    # Root runs the official installer from its source, never a file this account can write.
    # The bytes must equal the installer this runner is (main can move while the owner opens the link).
    argv = ["sudo", "-S", "-k", "-p", "", "--", "/bin/bash", "-c",
            "echo " + mark + "; t=$(mktemp) || exit 4; curl -fsSL \"$1\" -o \"$t\" &&"
            " [ \"$(sha256sum < \"$t\" | head -c 64)\" = \"$2\" ] || { rm -f \"$t\";"
            " echo \"The installer changed while waiting for the approval; run the start command again.\"; exit 4; };"
            " env \"${@:3}\" /bin/bash \"$t\"; rc=$?; rm -f \"$t\"; exit $rc", "_",
            cfg["getsh"], cfg["getsh_sha"], *cfg["root_env"]]
    p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         env={**os.environ, "LC_ALL": "C"})
    try: p.stdin.write(bytes(pw) + b"\n"); p.stdin.close()
    except BrokenPipeError: pass
    pre, up = [], False
    for raw in p.stdout:
        line = raw.decode(errors="replace")
        if not up:
            if line.strip() == mark:
                up = True; say("[wizard-os] owner-action-done"); say("==> Administrator host preparation (approved by the owner)")
            else: pre.append(line.lower())
            continue
        sys.stdout.write(line); sys.stdout.flush()
    rc, said = p.wait(), "".join(pre)
    up_seen[0] = up
    if up: return ("approved" if rc == 0 else "failed"), rc
    if "not in the sudoers" in said or "not allowed to" in said or "may not run sudo" in said: return "not_sudoer", rc
    if "incorrect password" in said or "try again" in said or "no password was provided" in said: return "wrong_password", rc
    return "failed", rc
up_seen = [False]
tries = max(1, min(int(cfg.get("tries") or 3), 9))
for attempt in range(1, tries + 1):
    pem = ossl(["genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:3072"])
    pub = __import__("base64").b64encode(ossl(["pkey", "-pubout", "-outform", "DER"], pem)).decode()
    cap, pickup = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    rid = hashlib.sha256(cap.encode()).hexdigest()
    s, j = api("create", {"id": rid, "pickup_hash": hashlib.sha256(pickup.encode()).hexdigest(), "pubkey": pub,
                          "host": cfg["host"], "user": cfg["user"], "needs": cfg["needs"], "attempt": attempt})
    if s != 201:
        fallback("WizardOS needs administrator rights once for host setup, and the approval link is unavailable right now." + TERM)
    say("[wizard-os] owner-approval: Open this link and enter your server password once to approve the WizardOS install: "
        + PAGE + "#" + cap)
    ct, down_since, deadline = None, None, time.time() + int(j.get("ttl") or 1800) + 30
    while time.time() < deadline:
        time.sleep(float(cfg.get("interval") or 3))
        s, j = api("poll", {"id": rid, "pickup": pickup})
        if s != 200:
            down_since = down_since or time.time()
            if time.time() - down_since > float(cfg.get("down_after") or 300):
                fallback("WizardOS needs administrator rights once for host setup, and the approval link stopped working." + TERM)
            continue
        down_since = None
        if j.get("state") == "submitted" and j.get("ct"): ct = j["ct"]; break
        if j.get("state") in ("expired", "picked_up") or j.get("state") in ("approved", "wrong_password", "not_sudoer", "failed"): break
    if not ct:
        api("cancel", {"id": rid, "pickup": pickup})
        if attempt < tries: say("[wizard-os] note-once: The approval link expired; a fresh one is shown.")
        continue
    try: pw = bytearray(decrypt(pem, rid, ct))
    except (subprocess.CalledProcessError, ValueError): pw = None
    del pem, ct
    if pw is None:
        api("result", {"id": rid, "pickup": pickup, "outcome": "failed"}); continue
    outcome, rc = elevate(pw)
    for i in range(len(pw)): pw[i] = 0
    del pw
    api("result", {"id": rid, "pickup": pickup, "outcome": outcome})
    if outcome == "approved": sys.exit(0)
    if outcome == "not_sudoer":
        fallback("The account " + cfg["user"] + " is not allowed to use sudo, so a password cannot approve this. " + ADMIN.capitalize()
                 + " must run this once in their own terminal:")
    if outcome == "failed" and rc != 0 and up_seen[0]:
        say("[wizard-os] note: the approved host preparation failed (exit %d); the log above shows why." % rc); sys.exit(1)
    if outcome == "failed":
        fallback("Your server could not use the approval (sudo refused it)." + TERM)
    if attempt < tries: say("[wizard-os] note-once: That password was not accepted; a fresh approval link is shown.")
fallback("The approval link was not completed after %d tries." % tries + TERM)
'
owner_approval() {  # in the detached runner: ask for the one-time approval, run only the root step, or stop with (C)
  local needs; needs="$(root_needs)"
  echo "Administrator rights are needed once for: ${needs:-host preparation}"
  if ! command -v openssl >/dev/null || ! command -v sudo >/dev/null; then
    echo "[wizard-os] admin-command: $(admin_command)"
    echo "[wizard-os] owner-admin: WizardOS needs administrator rights once for host setup, and this server cannot show the approval link (openssl or sudo is missing). Run this once in your own terminal on the server (sudo asks for the password there, never in chat); your agent can then keep checking the normal status:"
    exit 3
  fi
  if ! sudo_group_member; then
    echo "[wizard-os] admin-command: $(admin_command)"
    echo "[wizard-os] owner-admin: The account $(id -un) is not in this server's sudo group, so its password cannot approve this. An administrator of this server must run this once in their own terminal:"
    exit 3
  fi
  local cfg
  cfg="$(python3 -c 'import json, sys; a = sys.argv
print(json.dumps({"relay": a[1], "host": a[2], "user": a[3], "needs": [x for x in a[4].split() if x], "tries": a[5],
  "interval": a[6], "down_after": a[7], "admin_cmd": a[8], "getsh": a[9], "getsh_sha": a[10], "root_env": a[11:]}))' \
    "${WIZARD_APPROVE_URL:-https://www.aiwizards.com/os-approve}" "$(hostname -s 2>/dev/null || hostname)" "$(id -un)" "$needs" \
    "${WIZARD_APPROVE_TRIES:-3}" "${WIZARD_APPROVE_INTERVAL:-3}" "${WIZARD_APPROVE_DOWN_AFTER:-300}" "$(admin_command)" \
    "${WIZARD_GET_SH_URL:-$(repo_raw get.sh)}" "$(sha256sum < "$WOS_DIR/get.sh" | cut -d' ' -f1)" "WIZARD_HERMES_USER=$H_USER" "HERMES_HOME=$H_HOME" WIZARD_HOST_PREP_ONLY=1 WIZARD_AGENT_SAFE=1 \
    "WAM_REPO=$REPO" ${WAM_REF:+"WAM_REF=$WAM_REF"} "WIZARD_PRIVATE_ACCESS=${WIZARD_PRIVATE_ACCESS:-tailscale}")"
  local rc=0; python3 -c "$APPROVE_PY" "$cfg" || rc=$?
  [ "$rc" -eq 0 ] || exit "$rc"
  # Approved and prepared: carry on as the owner. Pick up the new docker group in this process tree.
  export WIZARD_APPROVED=1
  if ! docker info >/dev/null 2>&1 && docker_group_member && command -v sg >/dev/null; then
    exec sg docker -c "exec /bin/bash $(printf '%q' "$WOS_DIR/get.sh")"
  fi
}
# Noninteractive agents cannot authenticate sudo. Stop before creating detached state or changing anything,
# and retain the exact selected owner/home in the ONE command the owner runs in their own terminal. Under the
# detached `start`, the owner gets a one-time approval link instead (owner_approval); the command stays the fallback.
if [ "$(id -u)" -ne 0 ] && [ "${WIZARD_CHECK:-0}" != 1 ] && [ "${WIZARD_APPROVED:-0}" != 1 ] &&
   [[ "${1:-}" != status && "${1:-}" != check && "${1:-}" != --check && "${1:-}" != __runner ]] &&
   ! sudo -n true 2>/dev/null && ! named_host_ready &&
   ! { [ "${1:-}" = start ] && install_running; }; then
  prc=0; pick_hermes || prc=$?
  if [ "$prc" -eq 0 ] && [ "$H_USER" = "$(id -un)" ] && [ "$H_OK" = yes ]; then
    if [ "${WIZARD_APPROVE:-link}" = link ] && [ "${1:-}" = start ] && ! sudo_group_member; then
      echo "The account $(id -un) is not in this server's sudo group, so its password cannot approve the WizardOS install. No passwordless sudo is required or granted." >&2
      echo "An administrator of this server must run this once in their own terminal (sudo asks there, never in chat); your agent can then check normal status:" >&2
      admin_command >&2; echo >&2
      exit 2
    elif [ "${WIZARD_APPROVE:-link}" = link ] && [ "${1:-}" = start ]; then
      :   # the detached runner asks for the approval link (below, via owner_approval)
    elif [ "${WIZARD_APPROVE:-link}" = link ] && [ "${WIZARD_DETACHED:-0}" = 1 ] && [ -z "${1:-}" ]; then
      owner_approval
    else
      echo "WizardOS needs one administrator approval for host packages and services. No passwordless sudo is required or granted." >&2
      echo "Run this in your own terminal (sudo asks there, never in chat); your agent can then check normal status:" >&2
      admin_command >&2; echo >&2
      exit 2
    fi
  fi
fi
case "${1:-}" in
  start) install_start; exit 0 ;;
  status) install_status; exit 0 ;;
  __runner) install_runner; exit 0 ;;
esac
# ---- end detached install ----
AGENT_SAFE=0; in_hermes_agent && AGENT_SAFE=1
export WIZARD_AGENT_SAFE="$AGENT_SAFE"
case "${1:-}" in --check|check) WIZARD_CHECK=1 ;; esac
if [ "${WIZARD_CHECK:-0}" = 1 ]; then preflight; exit 0; fi

if [ "$MODE" != fresh ]; then
  prc=0; pick_hermes || prc=$?
  if [ "$prc" -eq 2 ]; then stop_several; fi
  if { [ "$prc" -eq 1 ] && { [ "$MODE" = alongside ] || [ -n "${WIZARD_HERMES_USER:-}${HERMES_HOME:-}" ]; }; } ||
     { [ "$prc" -eq 0 ] && [ "$H_OK" != yes ]; }; then
    echo "Cannot verify the selected/existing Hermes; refusing to install a second agent. Check owner, HERMES_HOME, config.yaml and executable. Nothing was changed." >&2
    exit 2
  fi
  if [ "$prc" -eq 0 ] && [ -n "${WIZARD_HERMES_USER:-}${HERMES_HOME:-}" ]; then MODE=alongside; fi
fi

if [ "${WIZARD_HOST_PREP_ONLY:-0}" = 1 ] &&
   { [ "$(id -u)" -ne 0 ] || [ -z "${WIZARD_HERMES_USER:-}" ] || [ "$WIZARD_HERMES_USER" = root ] || [ "$MODE" = fresh ]; }; then
  echo "WIZARD_HOST_PREP_ONLY is only for the owner-approved root step for a named Hermes owner." >&2; exit 2
fi
if [ "$(id -u)" -eq 0 ] && [ "$MODE" != fresh ]; then
  # Alongside the Hermes on this box, as the user that owns it (root included). A re-run keeps the box's mode.
  ALONG_USER=""; ALONG_HOME=""
  if [ "$MODE" = alongside ] || [ -n "${WIZARD_HERMES_USER:-}${HERMES_HOME:-}" ] || ! fresh_box root; then
    prc=0; pick_hermes || prc=$?
    if [ "$prc" -eq 2 ]; then stop_several; fi
    if [ "$prc" -eq 0 ] && [ "$H_OK" = yes ]; then
      ALONG_USER="$H_USER"; ALONG_HOME="$H_HOME"
    elif [ "$MODE" = alongside ]; then
      echo "WIZARD_MODE=alongside, but no Hermes was found on this box (WIZARD_CHECK=1 shows what was looked at)." >&2
      exit 2
    fi
  fi
  if [ -n "$ALONG_USER" ]; then
    say "Found Hermes for $ALONG_USER${ALONG_HOME:+ ($ALONG_HOME)}; installing WizardOS alongside it as $ALONG_USER"
    if [ "$ALONG_USER" != root ] && [ "$(docker_mode "$ALONG_USER")" = rootless ]; then
      echo "The selected Hermes owner uses rootless Docker. The one-time host preparation does not support that layout yet; existing Docker and Hermes were not changed." >&2
      exit 2
    fi
    prepare_server
    if [ "$ALONG_USER" != root ]; then
      # One administrator-run host phase replaces the former requirement for permanent NOPASSWD sudo.
      # Fetch from the same official bootstrap source; the ordinary user phase still selects stable pins.
      helper="$(mktemp)"
      wizard_fetch "$(repo_raw scripts/prepare-named-user.sh)" "$helper"
      bash "$helper" "$ALONG_USER"
      rm -f "$helper"
      if [ "${WIZARD_HOST_PREP_ONLY:-0}" = 1 ]; then   # the owner-approved root step: the owner's runner continues
        echo "Administrator host preparation finished; continuing as $ALONG_USER."; exit 0
      fi
      as_user "$ALONG_USER" alongside "$ALONG_HOME"
    fi
    # Root owns this Hermes: WizardOS runs as root too. Its user units need root's user manager (linger).
    enable_linger root >/dev/null 2>&1 || true
    for _ in $(seq 1 "${WIZARD_BUS_WAIT:-30}"); do [ -S /run/user/0/bus ] && break; sleep 1; done
    export XDG_RUNTIME_DIR=/run/user/0 DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/0/bus
    [ -z "$ALONG_HOME" ] || export HERMES_HOME="$ALONG_HOME"
    MODE=alongside
  fi
fi

if [ "$(id -u)" -eq 0 ] && [ "$MODE" != alongside ]; then
  prepare_server

  if ! id "$WUSER" >/dev/null 2>&1; then
    useradd -m -s /bin/bash "$WUSER"
    echo "created user $WUSER"
  fi
  usermod -aG docker "$WUSER"
  # Four users (opt-in: WIZARD_FOUR_USERS=1, or a box already in that layout; rehearsed on a VM 23 Dec 2026):
  # $WUSER (wizard-apps) owns Docker, Runtipi, wam and the app data and gets NO blanket sudo; the agents are separate
  # accounts without docker/sudo. The root-only parts of install.sh (Runtipi setup, Tailscale operator) run here, in
  # the root phase, instead of through `sudo` later. Only on a new box or one already in the layout; a running
  # single-user box is converted by scripts/four-users/migrate.sh, not here. Switch off: the old path, unchanged.
  FOUR=0
  if [ "$WUSER" = wizard-apps ] && { [ -f "$USERS_DIR/agents" ] || { [ "${WIZARD_FOUR_USERS:-0}" = 1 ] && [ "$(wos_mode "$WUSER")" = none ]; }; }; then
    FOUR=1
    # scripts/four-users-root.sh: accounts, layout file, sudoers (no NOPASSWD:ALL; repair wrapper), firewall, /proc
    # hidepid and the Tailscale socket; `finish` (after the apps account's phase, below) the Hermes home and helper.
    FOUR_HELPER="$(mktemp)"; wizard_fetch "$(repo_raw scripts/four-users-root.sh)" "$FOUR_HELPER"
    bash "$FOUR_HELPER" prepare "$WUSER"
    rm -f "$SUDOERS_DIR/90-wizard-$WUSER"
    helper="$(mktemp)"; wizard_fetch "$(repo_raw scripts/prepare-named-user.sh)" "$helper"
    WIZARD_PREP_RUNTIPI_VERSION="${WIZARD_RUNTIPI_VERSION:-v4.12.0}" bash "$helper" "$WUSER"; rm -f "$helper"   # Runtipi base, docker group, linger, TS operator
  else
    echo "$WUSER ALL=(ALL) NOPASSWD:ALL" > "$SUDOERS_DIR/90-wizard-$WUSER"
    chmod 0440 "$SUDOERS_DIR/90-wizard-$WUSER"
  fi
  # Root's SSH keys also let you in as the wizard user.
  WHOME="/home/$WUSER"
  [ "$FOUR" = 1 ] && WHOME="$(home_of "$WUSER")"   # a migrated box keeps /home/wizard for wizard-apps
  if [ -s /root/.ssh/authorized_keys ] && [ ! -s "$WHOME/.ssh/authorized_keys" ]; then
    install -d -m 700 -o "$WUSER" -g "$WUSER" "$WHOME/.ssh"
    install -m 600 -o "$WUSER" -g "$WUSER" /root/.ssh/authorized_keys "$WHOME/.ssh/authorized_keys"
  fi
  enable_linger "$WUSER"
  WUID="$(id -u "$WUSER")"
  for _ in $(seq 1 "${WIZARD_BUS_WAIT:-30}"); do [ -S "/run/user/$WUID/bus" ] && break; sleep 1; done

  as_wizard() { sudo -iu "$WUSER" env XDG_RUNTIME_DIR="/run/user/$WUID" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$WUID/bus" "$@"; }
  # GitHub login for private defaults, kept by the wizard user so later updates of those apps work too.
  if [ -n "${GITHUB_TOKEN:-}" ] && ! as_wizard gh auth status >/dev/null 2>&1; then
    printf '%s' "$GITHUB_TOKEN" | as_wizard gh auth login --with-token >/dev/null 2>&1 || true
  fi
  if [ "${WIZARD_GITHUB:-0}" = "1" ] && ! as_wizard gh auth status >/dev/null 2>&1 && tty_ok; then
    say "GitHub login (optional)"
        printf "Log in to GitHub for private apps? [Y/n] " >/dev/tty
    read -r -t 120 ans </dev/tty || ans=n
    if [ "${ans:-y}" != "n" ] && [ "${ans:-y}" != "N" ]; then
      as_wizard gh auth login --hostname github.com --git-protocol https --scopes read:packages </dev/tty >/dev/tty 2>&1 || echo "GitHub login skipped"
    fi
  fi

  say "Installing WizardOS as $WUSER"
  if [ "$FOUR" = 1 ]; then
    # the apps account's phase returns here (no exec) so root can finish the agents' side afterwards
    rc=0; AS_USER_RETURN=1 as_user "$WUSER" fresh || rc=$?
    say "Four users: the agents' side (Hermes home under ${WIZARD_APP_ACCESS_USER:-wizard-app-access}, firewall, helper)"
    frc=0; bash "$FOUR_HELPER" finish "$WUSER" || frc=$?
    rm -f "$FOUR_HELPER"
    [ "$frc" -eq 0 ] || echo "WizardOS four users: finishing the agents' side failed (exit $frc); run the same command again." >&2
    [ "$rc" -ne 0 ] && exit "$rc"
    exit "$frc"
  fi
  as_user "$WUSER" fresh
fi

# ---- as the wizard user (or any user with sudo) ----
command -v git >/dev/null || sudo apt-get -o DPkg::Lock::Timeout=600 install -y -qq git >/dev/null
if [ "${WIZARD_GITHUB:-0}" = "1" ] && command -v gh >/dev/null && ! gh auth status >/dev/null 2>&1 && tty_ok; then
  printf "Log in to GitHub for private apps? [Y/n] " >/dev/tty
  read -r -t 120 ans </dev/tty || ans=n
  if [ "${ans:-y}" != "n" ] && [ "${ans:-y}" != "N" ]; then
    gh auth login --hostname github.com --git-protocol https --scopes read:packages </dev/tty >/dev/tty 2>&1 || true
  fi
fi
# Alongside or fresh? A re-run keeps the box's mode. On a first install next to a Hermes: one clear question on a
# terminal; without one, alongside.
if [ "$MODE" = auto ]; then
  if [ "$(wos_mode "$(id -un)")" = alongside ]; then
    MODE=alongside
  elif ! want_alongside "$(id -un)"; then
    MODE=fresh
    if has_hermes "$(id -un)"; then
      echo "Found Hermes on this box, but WizardOS is already installed fresh here: keeping fresh mode (WIZARD_MODE=alongside switches)."
    elif ! fresh_box; then
      # A Hermes that belongs to someone else (root or another user): installing fresh here would run a second
      # agent next to it. Say so instead; root (or that user) installs alongside it.
      prc=0; pick_hermes || prc=$?
      if [ "$prc" -eq 2 ]; then stop_several; fi
      if [ "$prc" -eq 0 ] && [ "$H_USER" != "$(id -un)" ]; then
        echo "Hermes on this box belongs to $H_USER${H_HOME:+ ($H_HOME)}, not $(id -un). Run the command as $H_USER," >&2
        echo "or as root (curl -fsSL aiwizards.com/os.sh | sudo bash): WizardOS then installs alongside it as $H_USER." >&2
        echo "WIZARD_MODE=fresh installs a separate WizardOS for $(id -un) instead. Nothing was changed." >&2
        exit 2
      fi
    fi
  else
    MODE=alongside
    if tty_ok; then
      say "Found Hermes on this box (${H_HOME:-${HERMES_HOME:-$HOME/.hermes}})"
      printf "Install WizardOS alongside it? Your Hermes stays as it is and gets linked to the apps. [Y/n] " >/dev/tty
      read -r -t 120 ans </dev/tty || ans=y
      case "${ans:-y}" in n|N|no|NO) MODE=fresh ;; esac
    else
      echo "Found Hermes on this box: installing alongside it (set WIZARD_MODE=fresh to skip)."
    fi
  fi
fi
export WIZARD_MODE="$MODE"
if [ "$MODE" = alongside ]; then   # the linked Hermes, for install.sh / wam / wizard (a `hermes` off PATH included)
  prc=0; pick_hermes || prc=$?
  if [ "$prc" -eq 0 ] && [ "$H_USER" = "$(id -un)" ] && [ "$H_OK" = yes ]; then
    export HERMES_HOME="${HERMES_HOME:-$H_HOME}"
    export WIZARD_HERMES_BIN="$H_BIN"
    PATH="$(dirname "$H_BIN"):$PATH"; export PATH  # older pinned wam/wizard discover Hermes through PATH
  else
    echo "Alongside requires a verified Hermes owned by $(id -un); refusing this target." >&2
    exit 2
  fi
fi
DIR="${WAM_DIR:-$HOME/wizard-app-manager}"

# Which release? (wizard-os#27) WAM_REF set = developer override, unpinned. Otherwise WIZARD_RELEASE, else the
# stable pointer. No stable pointer published yet = the previous behaviour (App Manager main), said out loud.
PINS=""
RECORD="$HOME/.wizard-os/release.json"
mkdir -p "$HOME/.wizard-os"
UNPINNED=""
unpinned() {  # unpinned <reason>: refuse it under WIZARD_STRICT=1 (box untouched); recorded once the checkout succeeds
  if [ "${WIZARD_STRICT:-0}" = "1" ]; then echo "WIZARD_STRICT=1: refusing an unpinned install ($1)" >&2; exit 3; fi
  UNPINNED="$1"
}
record_unpinned() {
  python3 -c 'import json, sys, time
with open(sys.argv[2], "w") as f:
    json.dump({"status": "unpinned", "reason": sys.argv[1], "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, f)
    f.write("\n")' "$UNPINNED" "$RECORD"
}
fetch_release() {  # fetch_release <name> <dest>: 0 = fetched, 4 = not published (404 / no file), 1 = any other error
  local url="$RELEASE_BASE/$1" code
  case "$url" in
    file://*) [ -f "${url#file://}" ] || return 4; cp "${url#file://}" "$2"; return ;;
  esac
  local i
  for i in 1 2 3 4; do   # no answer (a dropped connection), 408, 429 and 5xx are tried again; the rest are answers (#868)
    code="$(curl -sSL -o "$2" -w '%{http_code}' "$url" 2>/dev/null)" || true
    case "$code" in ''|000|408|429|5??) ;; *) break ;; esac
    if [ "$i" -lt 4 ]; then sleep "$((i * 2))"; fi
  done
  case "$code" in 200) return 0 ;; 404) return 4 ;; *) echo "fetching $url failed (HTTP ${code:-none})" >&2; return 1 ;; esac
}
if [ -z "${WAM_REF:-}" ]; then
  REL="${WIZARD_RELEASE:-}"
  CHANNEL="${WIZARD_CHANNEL:-}"
  if [ -z "$CHANNEL" ] && [ -f "$HOME/.wizard-os/updates.json" ]; then   # the owner's saved channel (wam updates)
    CHANNEL="$(python3 -c 'import json, sys
try: c = json.load(open(sys.argv[1])).get("channel")
except Exception: c = None
print(c if c in ("stable", "latest") else "")' "$HOME/.wizard-os/updates.json" 2>/dev/null || true)"
  fi
  case "${CHANNEL:=latest}" in stable|latest) ;; *) echo "WIZARD_CHANNEL must be stable or latest" >&2; exit 2 ;; esac
  if [ -z "$REL" ] && [ "$CHANNEL" = latest ]; then
    frc=0; fetch_release latest "$RECORD.latest" || frc=$?
    [ "$frc" -eq 0 ] && REL="$(tr -d ' \t\r\n' < "$RECORD.latest")"
    rm -f "$RECORD.latest"
    [ -n "$REL" ] || echo "note: no latest release pointer at $RELEASE_BASE/latest; using stable"
  fi
  if [ -z "$REL" ]; then
    frc=0; fetch_release stable "$RECORD.stable" || frc=$?
    if [ "$frc" -eq 1 ]; then
      echo "Could not read the WizardOS stable release; not installing unpinned bits by accident. Try again, or set WIZARD_RELEASE." >&2
      exit 1
    fi
    [ "$frc" -eq 0 ] && REL="$(tr -d ' \t\r\n' < "$RECORD.stable")"
    rm -f "$RECORD.stable"
  fi
  if [ -n "$REL" ]; then
    case "$REL" in *[!0-9A-Za-z.+-]*|.*) echo "WIZARD_RELEASE '$REL' is not a version" >&2; exit 2 ;; esac
    PINS="$HOME/.wizard-os/release-pins.json"
    fetch_release "$REL.json" "$PINS.tmp" || { echo "Could not fetch WizardOS release $REL ($RELEASE_BASE/$REL.json)" >&2; exit 1; }
    fetch_release hermes-lock.json "$PINS.lock" || { echo "Could not read the shared Hermes lock; nothing installed" >&2; exit 1; }
    # Only validated values leave Python (40-hex commit, sha256 digests, plain image names), shell-quoted.
    PIN_ENV="$(python3 - "$PINS.tmp" "$REL" "$PINS.lock" <<'PY'
import json, re, shlex, sys
path, want = sys.argv[1], sys.argv[2]
try:
    rel = json.load(open(path))
except ValueError as e:
    sys.exit(f"release {want}: not JSON ({e})")
if str(rel.get("version")) != want:
    sys.exit(f"release file says version {rel.get('version')!r}, expected {want!r}")
lock = json.load(open(sys.argv[3]))
if lock.get('schema') != 1 or lock.get('automatic_updates') != 'paused':
    sys.exit('invalid shared Hermes lock')
agent = (rel.get('default_apps') or {}).get('agent') or {}
def pinned(pin, recipe):
    return not ('hermes' in rel and any((rel.get('hermes') or {}).get(k) != pin.get(k) for k in ('tag', 'commit', 'image')) or
                agent.get('app') == 'hermes-agent' and any(agent.get(k) != recipe.get(k) for k in ('app', 'repo', 'commit')))
# A lock move keeps the pin(s) it replaced as `previous` while a channel still runs them (wizard-app-store#92; one per
# channel, wizard-app-manager#856): a release pinning all of one stays installable, never a mix.
prevs = lock.get('previous')
prevs = [p for p in (prevs if isinstance(prevs, list) else [prevs]) if isinstance(p, dict)]
if not any(pinned(p.get('hermes') or {}, p.get('agent_recipe') or {}) for p in prevs):
    if 'hermes' in rel and any((rel.get('hermes') or {}).get(k) != lock['hermes'].get(k) for k in ('tag', 'commit', 'image')):
        sys.exit('release Hermes differs from the shared exact lock')
    if agent.get('app') == 'hermes-agent' and any(agent.get(k) != lock['agent_recipe'].get(k) for k in ('app', 'repo', 'commit')):
        sys.exit('release agent recipe differs from the shared exact Hermes lock')
def image(name):
    im = (rel.get("images") or {}).get(name) or {}
    ref, dig = str(im.get("ref", "")), str(im.get("digest", ""))
    if not im:
        sys.exit(f"release {want}: images.{name} is missing; a release pins both the App Manager and the shell image")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", dig):
        sys.exit(f"release {want}: image {name} digest {dig!r} is not sha256:<64 hex>")
    repo = re.sub(r"(@.*|:[^/:]*)$", "", ref)
    if not re.fullmatch(r"[a-z0-9.-]+(?::[0-9]+)?(?:/[a-z0-9._-]+)+", repo):
        sys.exit(f"release {want}: image {name} ref {ref!r} is not an image name")
    return f"{repo}@{dig}"
wam = (rel.get("components") or {}).get("wizard-app-manager") or {}
sha = str(wam.get("commit", ""))
if not re.fullmatch(r"[0-9a-f]{40}", sha):
    sys.exit(f"release {want}: wizard-app-manager commit {sha!r} is not a 40-char sha")
split = "wizard-ux" in (rel.get("images") or {}) or "wizard-agent-service" in (rel.get("images") or {})
seen = set()
defaults = rel.get("default_apps", {})
if not isinstance(defaults, dict):
    sys.exit("release default_apps must be an object")
for slot, row in defaults.items():
    if row is None:
        continue
    if not isinstance(row, dict):
        sys.exit(f"release default app {slot}: expected object or null")
    if "repo" not in row and "commit" not in row:  # older version-only manifests
        continue
    app, repo, commit = (row.get(k, "") for k in ("app", "repo", "commit"))
    if (not isinstance(app, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}", app) or app in seen
        or not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*", repo)
        or not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit)):
        sys.exit(f"release default app {slot}: invalid/duplicate app, owner/repo or full commit")
    seen.add(app)
pairs = [("PIN_WAM_COMMIT", sha), ("PIN_WAM_IMAGE", image("wizard-app-manager"))]
if split:
    pairs += [("PIN_UX_IMAGE", image("wizard-ux")), ("PIN_AGENT_SERVICE_IMAGE", image("wizard-agent-service"))]
else:
    pairs += [("PIN_SHELL_IMAGE", image("wizard-shell"))]
for k, v in pairs:
    print(f"{k}={shlex.quote(v)}")
PY
)" || { rm -f "$PINS.tmp"; exit 2; }
    eval "$PIN_ENV"
    mv "$PINS.tmp" "$PINS"
    export WIZARD_RELEASE_PINS="$PINS"
    REF="$PIN_WAM_COMMIT"
    if [ -n "${WAM_IMAGE:-}" ] && [ "$WAM_IMAGE" != "$PIN_WAM_IMAGE" ]; then
      echo "note: WAM_IMAGE=$WAM_IMAGE overrides the release's App Manager image"
    else
      [ -z "$PIN_WAM_IMAGE" ] || export WAM_IMAGE="$PIN_WAM_IMAGE"
    fi
    for component in SHELL UX AGENT_SERVICE; do
      pin_var="PIN_${component}_IMAGE"
      override_var="WIZARD_${component}_IMAGE"
      pin_value="${!pin_var:-}"
      override_value="${!override_var:-}"
      [ -n "$pin_value" ] || continue
      if [ -n "$override_value" ] && [ "$override_value" != "$pin_value" ]; then
        echo "note: $override_var overrides the release image"
      else
        export "$override_var=$pin_value"
      fi
    done
    say "Installing WizardOS $REL (App Manager ${REF:0:12})"
  else
    echo "note: no WizardOS stable release is published at $RELEASE_BASE/stable; installing the App Manager's main branch (unpinned)."
    unpinned "no stable release published at $RELEASE_BASE/stable"
  fi
else
  unpinned "WAM_REF=$WAM_REF (developer override)"
fi

# release.json is the last completed install, not the in-flight target. Keep it across a
# power cut; release-pins.json already records the validated target for an exact retry.
# A write-ahead receipt authorizes repair ONLY for a managed, initially clean pinned
# checkout whose own installer was killed. An ordinary dirty developer tree never
# gets this receipt. Keep it until checkout data is durable, including on failure.
CHECKOUT_RECEIPT="$WOS_DIR/managed-checkout.json"
managed_checkout() {
  python3 - "$CHECKOUT_RECEIPT" "$DIR" "$REF" "$REPO" "$RECORD" "$$" "$1" <<'PY'
import json, os, re, subprocess, sys
from pathlib import Path
path, directory, target, repo, record, pid, action = sys.argv[1:]
path, directory = Path(path), Path(directory).resolve()
def load(p):
    try:
        value = json.loads(Path(p).read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError): return {}
def boot():
    try: return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError: return None
def git(*args):
    return subprocess.check_output(["git", "-C", str(directory), *args], text=True).strip()
def sync_parent():
    fd = os.open(path.parent, os.O_RDONLY)
    try: os.fsync(fd)
    finally: os.close(fd)
if action == "finish":
    if load(path).get("pid") == int(pid):
        path.unlink()
        sync_parent()
elif action == "recover":
    st = load(path)
    if load(record).get("status") == "unpinned": sys.exit(1)
    if (st.get("directory") != str(directory) or st.get("target") != target or st.get("repo") != repo
        or not re.fullmatch(r"[0-9a-f]{40}", str(st.get("before", "")))): sys.exit(1)
    interrupted = bool(st.get("boot_id") and boot() and st["boot_id"] != boot())
    if not interrupted:
        old_pid = st.get("pid")
        if not isinstance(old_pid, int) or isinstance(old_pid, bool) or old_pid <= 0: sys.exit(1)
        try: os.kill(old_pid, 0)
        except ProcessLookupError: interrupted = True
        except (PermissionError, OSError): pass
    if not interrupted: sys.exit(1)
    # Reset only tracked files in this exact checkout. Never git clean: runtime /
    # owner-created untracked and ignored files are not installer-owned garbage.
    subprocess.run(["git", "-C", str(directory), "reset", "--hard", st["before"]], check=True)
    print("Recovered tracked App Manager files from an interrupted pinned checkout.")
else:
    st = {"directory": str(directory), "target": target, "repo": repo, "before": git("rev-parse", "HEAD"),
          "pid": int(pid), "boot_id": boot()}
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as f:
        os.fchmod(f.fileno(), 0o600)
        json.dump(st, f); f.write("\n"); f.flush(); os.fsync(f.fileno())
    os.replace(tmp, path)
    sync_parent()
PY
}
if [[ "$REF" =~ ^[0-9a-f]{40}$ ]]; then   # a pinned commit: fetch exactly it, detached, and prove it
  if [ -d "$DIR/.git" ]; then
    dirty="$(git -C "$DIR" status --porcelain --untracked-files=no)" || {
      echo "Cannot verify App Manager checkout; refusing to overwrite it." >&2; exit 1;
    }
    # A cut can leave the target's NEW files untracked while tracked files look clean (a target that
    # only adds files), so try the receipt-proven recovery whether or not tracked files are dirty.
    if [ -n "$PINS" ] && [ -z "${WAM_REF:-}" ] && [ -f "$CHECKOUT_RECEIPT" ] && managed_checkout recover; then
      RECOVERED=1   # own interrupted pinned run, not a developer override
    elif [ -n "$dirty" ]; then
      echo "Refusing update: the App Manager on this box ($DIR) has local changes, so the update didn't run (a pinned install would run them). Commit/stash them, or use WAM_REF for a dev checkout." >&2
      exit 1
    fi
  else
    wizard_retry git clone -q "$REPO" "$DIR"
  fi
  if [ -n "$PINS" ] && [ -z "${WAM_REF:-}" ]; then
    managed_checkout begin
    # Flush checkout data before retiring the write-ahead receipt. A hard kill
    # bypasses EXIT and leaves durable proof for the next pinned retry.
    trap 'sync -f "$DIR" && managed_checkout finish' EXIT
  fi
  wizard_retry git -C "$DIR" -c core.fsync=all fetch -q origin "$REF"
  if [ "${RECOVERED:-0}" = 1 ]; then
    # The interrupted checkout's half-written new files are untracked now and would abort a plain
    # checkout forever. -f replaces only paths in the target tree; other untracked/ignored files stay.
    git -C "$DIR" -c core.fsync=all checkout -q -f --detach "$REF"
  else
    git -C "$DIR" -c core.fsync=all checkout -q --detach "$REF"
  fi
  [ "$(git -C "$DIR" rev-parse HEAD)" = "$REF" ] || { echo "App Manager checkout is not $REF" >&2; exit 1; }
elif [ -d "$DIR/.git" ]; then
  # (an `a && b` list doesn't trip set -e: without this a bad WAM_REF ran whatever was checked out and exited 0)
  wizard_retry git -C "$DIR" fetch -q origin "$REF" || { echo "App Manager ref '$REF' not found in $REPO" >&2; exit 1; }
  git -C "$DIR" checkout -q -B "$REF" FETCH_HEAD
else
  wizard_retry git clone -q --branch "$REF" "$REPO" "$DIR"
fi
# Started by a Hermes agent: the gateway restart that linking needs must come after this run, never during it (it
# would kill the agent running this). install.sh defers it itself (its defers-hermes-restart marker). An older install.sh (a
# release from before that) restarts synchronously: there a `hermes` shim on PATH turns that one call into a
# deferred restart, scheduled once install.sh is done; every other hermes command goes to the real one.
DEFER_SHIM=""
export WIZARD_OUTER_INSTALL=1
real="${WIZARD_HERMES_BIN:-$(command -v hermes || echo "$HOME/.local/bin/hermes")}"
rm -f "$HOME/.wizard-os/hermes-restart.pending"
if [ "$AGENT_SAFE" = 1 ] && [ "$MODE" = alongside ] && ! grep -q "^# wizard-install: defers-hermes-restart" "$DIR/install.sh"; then
  real="${WIZARD_HERMES_BIN:-$(command -v hermes || echo "$HOME/.local/bin/hermes")}"
  DEFER_SHIM="$(mktemp -d "$HOME/.wizard-os/agent-safe-bin.XXXXXX")"
  cat > "$DEFER_SHIM/hermes" <<SHIM
#!/bin/sh
# Written by the WizardOS installer for an agent-run install.
# Kept afterwards (a unit may have recorded this path) and then always runs the real hermes.
if [ -f "$HOME/.wizard-os/agent-safe.active" ] && [ "\$1" = gateway ] && [ "\$2" = restart ]; then
  echo deferred > "$HOME/.wizard-os/hermes-restart.pending"; exit 0
fi
exec '$real' "\$@"
SHIM
  chmod +x "$DEFER_SHIM/hermes"
  export PATH="$DEFER_SHIM:$PATH" WIZARD_HERMES_BIN="$DEFER_SHIM/hermes"
  rm -f "$HOME/.wizard-os/hermes-restart.pending"
  touch "$HOME/.wizard-os/agent-safe.active"
fi
report_wizard_url() {  # one marker line with the private Wizard link (the shell's page), for `bash -s status`
  [ -f "$HOME/.wizard-os/links.json" ] || return 0
  python3 - "$HOME/.wizard-os/links.json" <<'PY' || true
import json, sys
links = json.load(open(sys.argv[1])).get("links") or []
if links and str(links[0].get("url", "")).startswith("https://"):
    print(f"[wizard-os] wizard-url: {links[0]['url']}")
PY
}
hermes_restart_job() {  # $1 = hermes binary. Hermes >=0.22 refuses a restart (exit 1) while a chat turn is live, and the
  # installing agent's own turn is usually still live when this fires: retry until the turn ends (15 s steps,
  # 30 min), then interrupt deliberately so WizardOS never stays half-linked. Older Hermes restarts at once.
  # Each attempt is timestamped and Hermes writes unbuffered, so `wam updates` can tell when its drain ends (draining).
  local hh="PYTHONUNBUFFERED=1 HERMES_HOME='${HERMES_HOME:-$HOME/.hermes}'" every="${WIZARD_RESTART_RETRY_SECS:-15}" tries="${WIZARD_RESTART_TRIES:-120}"
  case "$every" in ''|*[!0-9]*) every=15 ;; esac; case "$tries" in ''|*[!0-9]*) tries=120 ;; esac
  printf '%s' "ok=0; for _ in \$(seq 1 $tries); do echo \"\$(date -u +%FT%TZ) restarting the Hermes gateway for WizardOS\"; $hh '$1' gateway restart && { ok=1; break; }; echo \"\$(date -u +%FT%TZ) Hermes is busy (a chat turn is live); restart retried in ${every}s\"; sleep $every; done; [ \$ok = 1 ] || $hh '$1' gateway restart --yes"
}
hermes_api_watchdog_job() {  # $1 = hermes binary, $2 = Hermes API origin. Evergreen safety net for every pinned release:
  # an install.sh from before the retrying restart tried once, and Hermes >=0.22 refuses while the installing agent's
  # chat turn is live, leaving the API down. Until the API answers: restart when Hermes allows it (15 s steps, 30 min),
  # then interrupt deliberately. Never restarts a Hermes whose API already answers.
  local hh="HERMES_HOME='${HERMES_HOME:-$HOME/.hermes}'" every="${WIZARD_RESTART_RETRY_SECS:-15}" tries="${WIZARD_RESTART_TRIES:-120}"
  case "$every" in ''|*[!0-9]*) every=15 ;; esac; case "$tries" in ''|*[!0-9]*) tries=120 ;; esac
  printf '%s' "up() { curl -fsS -m 5 -o /dev/null '$2/health'; }; for _ in \$(seq 1 $tries); do up && exit 0; $hh '$1' gateway restart && { sleep $every; up && exit 0; }; echo \"\$(date -u +%FT%TZ) Hermes API not answering yet; restart retried in ${every}s\"; sleep $every; done; up || $hh '$1' gateway restart --yes"
}
api_watchdog() {  # alongside, run by an agent: make sure the Hermes API comes up after the deferred restart
  [ "$AGENT_SAFE" = 1 ] && [ "$MODE" = alongside ] || return 0
  local origin delay="${WIZARD_WATCHDOG_DELAY:-75}" log="$HOME/.wizard-os/hermes-restart.log" job
  case "$delay" in ''|*[!0-9]*) delay=75 ;; esac
  # The origin wam alongside recorded for the host Hermes (agent.origin); stock loopback port otherwise.
  origin="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["agent"]["origin"])' \
    "$HOME/.wizard-os/alongside.json" 2>/dev/null || true)"
  case "$origin" in http://127.0.0.1:*|http://localhost:*) ;; *) origin=http://127.0.0.1:8642 ;; esac
  job="$(hermes_api_watchdog_job "$real" "$origin")"
  local -a run=(systemd-run --user); [ "$(id -u)" -eq 0 ] && run=(systemd-run)
  if ! { command -v systemd-run >/dev/null && "${run[@]}" --quiet --collect --unit "wizard-hermes-api-watchdog-$(date +%s)" \
      --on-active="${delay}s" --setenv=HOME="$HOME" --setenv=PATH="$PATH" /bin/bash -c "exec >>'$log' 2>&1; $job" >/dev/null 2>&1; }; then
    setsid nohup /bin/bash -c "sleep $delay; exec >>'$log' 2>&1; $job" </dev/null >/dev/null 2>&1 &
  fi
}
deferred_restart() {  # after an older install.sh under an agent: schedule the restart it asked for, detached
  [ "$AGENT_SAFE" = 1 ] && [ "$MODE" = alongside ] || return 0
  rm -f "$HOME/.wizard-os/agent-safe.active"
  [ -z "$DEFER_SHIM" ] || export PATH="${PATH#"$DEFER_SHIM:"}"
  [ -f "$HOME/.wizard-os/hermes-restart.pending" ] || return 0
  rm -f "$HOME/.wizard-os/hermes-restart.pending"
  local delay="${WIZARD_RESTART_DELAY:-20}" log="$HOME/.wizard-os/hermes-restart.log" job
  case "$delay" in ''|*[!0-9]*) delay=20 ;; esac
  job="$(hermes_restart_job "$real"); sleep 20; '$HOME/.local/bin/wizard' doctor"
  # Detached install: restart only once its runner has written the final status and exited (bounded to 30 min).
  local runner="${WIZARD_INSTALL_RUNNER_PID:-}"
  case "$runner" in ''|*[!0-9]*) ;; *) job="for _ in \$(seq 1 900); do [ -d /proc/$runner ] || break; sleep 2; done; $job" ;; esac
  local -a run=(systemd-run --user); [ "$(id -u)" -eq 0 ] && run=(systemd-run)
  if ! { command -v systemd-run >/dev/null && "${run[@]}" --quiet --collect --unit "wizard-hermes-restart-$(date +%s)" \
      --on-active="${delay}s" --setenv=HOME="$HOME" /bin/bash -c "exec >>'$log' 2>&1; $job" >/dev/null 2>&1; }; then
    setsid nohup /bin/bash -c "sleep $delay; exec >>'$log' 2>&1; $job" </dev/null >/dev/null 2>&1 &
  fi
  echo
  echo "Hermes will restart in ~${delay}s to load WizardOS (this chat pauses briefly; send any message after a"
  echo "minute). Then run 'wizard doctor'. Logged in $log."
}
if [ -z "$PINS" ]; then
  unset WIZARD_RELEASE_PINS  # WAM_REF stays unpinned; old receipts cannot silently activate pins
  [ -z "$UNPINNED" ] || record_unpinned
  rc=0; bash "$DIR/install.sh" || rc=$?
  rm -f "$HOME/.wizard-os/agent-safe.active"
  [ "$rc" -ne 0 ] || report_wizard_url
  [ "$rc" -ne 0 ] || deferred_restart
  [ "$rc" -ne 0 ] || api_watchdog
  exit "$rc"
fi

rc=0
bash "$DIR/install.sh" || rc=$?
# Read back what actually runs and compare it with the release (always, even after a failed install).
vrc=0
python3 - "$PINS" "$DIR" "${WIZARD_MODE:-fresh}" "$RECORD" "${WIZARD_STRICT:-0}" "$rc" <<'PY' || vrc=$?
import json, os, re, subprocess, sys, time
pins_path, wam_dir, mode, out_path, strict, install_rc = sys.argv[1:7]
rel = json.load(open(pins_path))
# wizard-os#822: a stock-Runtipi box (installer switch WIZARD_STOCK_RUNTIPI, recorded in stock-runtipi.json) runs
# Runtipi's own image, not the App Manager's, and installs apps at the commits its git store carries.
try:
    _stock = json.load(open(os.path.expanduser("~/.wizard-os/stock-runtipi.json"))).get("on") is True
except (OSError, ValueError, AttributeError):
    _stock = False
_v = os.environ.get("WIZARD_STOCK_RUNTIPI", "").strip().lower()
stock = _v in ("1", "true", "on", "yes") or (_stock and _v not in ("0", "false", "off", "no"))
def write(rec):
    tmp = out_path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(rec, f, indent=2); f.write("\n")
    os.replace(tmp, out_path)
checks = []
def check(name, expected, observed, core):
    checks.append({"name": name, "expected": expected, "observed": observed, "ok": expected == observed, "core": core})
def run(*cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=60).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""
try:
    docker = ["docker"] if subprocess.run(["docker", "info"], capture_output=True).returncode == 0 else ["sudo", "-n", "docker"]
except OSError:
    docker = ["docker"]
def digests_of(container):
    image_id = run(*docker, "inspect", "--format", "{{.Image}}", container)
    if not image_id:
        return []
    return [d.split("@", 1)[1] for d in json.loads(run(*docker, "image", "inspect", "--format", "{{json .RepoDigests}}", image_id) or "[]") if "@" in d]
def digest_check(name, container, core):
    want = (rel.get("images") or {}).get(name, {}).get("digest")
    if not want:
        return
    have = digests_of(container) if container else []
    check(f"image {name}", want, want if want in have else (",".join(have) or f"no running container{' ' + container if container else ''}"), core)
try:
  check("wizard-app-manager commit", rel["components"]["wizard-app-manager"]["commit"], run("git", "-C", wam_dir, "rev-parse", "HEAD"), True)
  dirty = run("git", "-C", wam_dir, "status", "--porcelain", "--untracked-files=no")
  check("App Manager checkout clean", "clean", "clean" if not dirty else "modified: " + " ".join(dirty.split()[:6]), True)
  running_names = run(*docker, "ps", "--format", "{{.Names}}").split()
  if stock:   # Runtipi's own image runs: say which one, never compare it with the App Manager's
      img = run(*docker, "inspect", "--format", "{{.Config.Image}}", "runtipi") if "runtipi" in running_names else ""
      check("stock Runtipi", "ghcr.io/runtipi/runtipi", img.split(":", 1)[0] or "no running container runtipi", True)
  else:
      digest_check("wizard-app-manager", "runtipi" if "runtipi" in running_names else "", True)
  names = run(*docker, "ps", "--format", "{{.Names}}").split()
  def container_for(app):
      # Exact Runtipi project boundary, not a substring that can match another app/test stack.
      matches = [n for n in names if n.startswith(app + "_wizardapps-")]
      return matches[0] if len(matches) == 1 else ""
  image_apps = []
  if "wizard-ux" in (rel.get("images") or {}):
      image_apps = [("wizard-agent-service", "agent-service", "wizard-agent-service"),
                    ("wizard-ux", "shell", "wizard-ux")]
  else:
      image_apps = [("wizard-shell", "shell", "wizard-shell")]
  for image_name, slot, fallback in image_apps:
      app_id = ((rel.get("default_apps") or {}).get(slot) or {}).get("app", fallback)
      container = container_for(app_id)
      want = (rel.get("images") or {}).get(image_name, {}).get("digest")
      if install_rc == "0" and mode == "alongside" and want and container and want not in digests_of(container):
          import shutil
          wam = os.path.expanduser("~/.local/bin/wam")
          wam = wam if os.access(wam, os.X_OK) else (shutil.which("wam") or wam)
          print(f"updating {app_id} to the release's image", flush=True)
          queued = True
          try:
              subprocess.run([wam, "app", "update", app_id], timeout=900)
          except (OSError, subprocess.TimeoutExpired) as e:
              queued = False
              print(f"note: {wam} app update {app_id} failed: {e}", flush=True)
          for _ in range(int(os.environ.get("WIZARD_SHELL_WAIT", "60")) if queued else 0):
              names = run(*docker, "ps", "--format", "{{.Names}}").split()
              container = container_for(app_id)
              if container and want in digests_of(container):
                  break
              time.sleep(5)
      digest_check(image_name, container, mode == "alongside")
      if mode == "alongside" and checks[-1]["name"] == f"image {image_name}" and not checks[-1]["ok"]:
          checks[-1]["remedy"] = f"~/.local/bin/wam app update {app_id}, then re-run this command"
  # app update regenerates apps.json. Re-read it AFTER all queued core updates; the pre-update
  # projection otherwise falsely reports old source commits even when the new images are running.
  try:
      apps = {a["id"]: a for a in json.load(open(os.path.expanduser("~/.wizard-os/apps.json"))).get("apps", [])}
  except (OSError, ValueError):
      apps = {}
  # wizard-app-manager#1180: an update moves an installed Hermes only when the release pins exactly the lock's approved
  # promotion (#1224: hermes_promotion.due -> hermes_lock.promoted) or WIZARD_HERMES_PROMOTION names it
  # (hermes_lock.authorize). Otherwise (frozen lock, no promotion, a release on another pin) it leaves Hermes alone on
  # purpose, so a Hermes on another recipe is drift then, not a failed update. The lock that gated the update is the
  # pinned checkout's own (hermes_lock.load: wam/hermes-lock.json, then releases/); the fetched one is the fallback.
  lock = {}
  for lock_path in (os.path.join(wam_dir, "wam", "hermes-lock.json"), os.path.join(wam_dir, "releases", "hermes-lock.json"),
                    pins_path + ".lock"):
      try:
          lock = json.load(open(lock_path))
          break
      except (OSError, ValueError):
          continue
  lock = lock if isinstance(lock, dict) else {}
  promo = lock.get("promotion") if isinstance(lock.get("promotion"), dict) else {}
  approved = bool(promo.get("id")) and lock.get("state") == "approved"
  def pins_lock():   # hermes_lock._pins(rel, lock hermes, lock agent_recipe)
      pin, recipe = lock.get("hermes") or {}, lock.get("agent_recipe") or {}
      agent = (rel.get("default_apps") or {}).get("agent")
      return isinstance(rel.get("hermes"), dict) and isinstance(agent, dict) and isinstance(pin, dict) \
          and isinstance(recipe, dict) and all(rel["hermes"].get(k) == pin.get(k) for k in ("tag", "commit", "image")) \
          and all(agent.get(k) == recipe.get(k) for k in ("app", "repo", "commit"))
  hermes_moves = approved and (os.environ.get("WIZARD_HERMES_PROMOTION") == promo.get("id") or pins_lock())
  for slot, d in (rel.get("default_apps") or {}).items():
      if not d or (mode == "alongside" and d.get("alongside")):
          continue
      app_id = d.get("app") or f"<no app for {slot}>"
      a = apps.get(app_id)
      check(f"default app {slot}", f"{app_id} {d.get('index_version')}",
            f"{app_id} {a.get('version')}" if a else f"{app_id} not installed", False)
      if d.get("commit"):   # stock: the store's commit may differ from the release's; shown as drift, not a failure
          have = (a or {}).get("commit")
          kept = app_id == "hermes-agent" and bool(have) and have != d["commit"] and not hermes_moves
          # wizard-os#1851: an update leaves a default the box installed from another repo alone on purpose ("not moved
          # to the release's source", cli.release_updates). Failing the update on it could never be fixed by a retry,
          # so it is drift. The shell, Agent Service and Hermes stay strict: the release needs exactly those. So does a
          # WizardOS install from a repo the release `replaces`: the update should have moved it, so that move failed.
          own = (a or {}).get("repo")
          replaced = isinstance(d.get("replaces"), list) and str(own).lower() in [str(r).lower() for r in d["replaces"]] \
              and (a or {}).get("source") in (None, "standard", "stock-store")
          other = slot not in ("shell", "agent-service", "agent") and bool(have) and have != d["commit"] \
              and isinstance(own, str) and bool(d.get("repo")) and own.lower() != d["repo"].lower() \
              and not replaced
          check(f"default app source {slot}", d["commit"], have or "not installed", not stock and not kept and not other)
          if other:
              checks[-1]["remedy"] = (f"this box installed {app_id} from {own}, so the update left it alone; the release's "
                                      f"copy is {d['repo']} (`wam uninstall {app_id}` keeps its data, the next update "
                                      "puts the release's copy in)")
          if kept:
              checks[-1]["remedy"] = ("kept on purpose: an update leaves an installed Hermes alone (shared Hermes lock)"
                                      + (f"; WIZARD_HERMES_PROMOTION={promo['id']} moves it" if promo.get("id")
                                         and lock.get("state") == "approved" else ""))
except Exception as e:   # never leave a run without a record
    check("read-back", "completed", f"error: {type(e).__name__}: {e}"[:200], True)
core_bad = [c for c in checks if c["core"] and not c["ok"]]
drift = [c for c in checks if not c["core"] and not c["ok"]]
status = ("install-failed" if install_rc != "0" else "mismatch" if core_bad else "drift" if drift else "pinned")
rec = {"release": rel.get("version"), "mode": mode, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
       "status": status, "install_rc": int(install_rc), "checks": checks}
write(rec)
print(f"\nWizardOS {rel.get('version')}: what runs vs the release")
for c in checks:
    print(f"  {'PASS' if c['ok'] else ('FAIL' if c['core'] else 'DRIFT')}  {c['name']}: {c['observed']}"
          + ("" if c["ok"] else f" (release: {c['expected']})") + (f"\n        fix: {c['remedy']}" if c.get("remedy") else ""))
print(f"  -> {status}; recorded in {out_path}")
sys.exit(1 if core_bad else (3 if drift and strict == "1" else 0))
PY
rm -f "$HOME/.wizard-os/agent-safe.active"
[ "$rc" -ne 0 ] || report_wizard_url
if [ "$rc" -eq 0 ] && [ "$vrc" -eq 0 ]; then deferred_restart; api_watchdog; fi
[ "$rc" -eq 0 ] || exit "$rc"
exit "$vrc"
