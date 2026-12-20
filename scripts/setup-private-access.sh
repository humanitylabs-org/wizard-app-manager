#!/usr/bin/env bash
# WizardOS host integration: Tailscale is the default private-access provider.
# This is NOT an ordinary store container: the daemon belongs on the host.
# Does not expose ports, enable Funnel/SSH, advertise routes, or change an existing tailnet.
#
# Every state:
#   not installed        -> the official https://tailscale.com/install.sh, then as "logged out"
#   logged out / never   -> `tailscale up` in the background (no terminal needed); its sign-in link is printed as the
#                           one owner action ("[wizard-os] owner-action: ..." for the detached status), kept current,
#                           and waited for (WIZARD_TAILSCALE_WAIT seconds: 1800 for a detached or terminal install,
#                           1 otherwise, so a plain `| bash` from an agent with a command timeout never hangs here)
#   connected            -> reused as is: never re-authenticated, no settings changed
#   stopped by the owner -> left alone
# Once connected, MagicDNS and HTTPS certificates (needed for the private https:// links) are checked; when off, the
# exact admin link is given and the install finishes box-only. No auth keys are used or printed.
set -euo pipefail

provider="${WIZARD_PRIVATE_ACCESS:-tailscale}"
case "$provider" in
  cloudflare|none)
    echo "Private access: $provider selected; leaving Tailscale unchanged."
    exit 0
    ;;
  tailscale) ;;
  *) echo "Unknown WIZARD_PRIVATE_ACCESS=$provider (use tailscale, cloudflare or none)" >&2; exit 1 ;;
esac

if [ "$(id -u)" -eq 0 ]; then
  root() { "$@"; }
else
  root() {
    # Use the supported operator interface when sudo is unavailable; never prompt or retry a
    # failed `up` as a second user, since its exact preservation diagnostic must remain intact.
    if [ "$1" = tailscale ] && ! sudo -n true 2>/dev/null; then
      "$@"
    else
      sudo -n "$@"
    fi
  }
fi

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
if ! command -v tailscale >/dev/null; then
  echo "Installing Tailscale (private access)"
  script="$(mktemp)"
  trap 'rm -f "$script"' EXIT
  wizard_fetch https://tailscale.com/install.sh "$script"
  root sh "$script"
  rm -f "$script"
  trap - EXIT
fi
# A running, administrator-prepared daemon needs no second elevation from its named owner.
systemctl is-active --quiet tailscaled || root systemctl enable --now tailscaled
# Tailscale's own auto-update as found (#1757; acted on after the sign-in step below): on|off|unset|unknown.
auto_update() {
  { root tailscale debug prefs 2>/dev/null || true; } | python3 -c '
import json, sys
try: a = (json.load(sys.stdin).get("AutoUpdate") or {}).get("Apply", None)
except (ValueError, AttributeError): a = "?"
print("on" if a is True else "off" if a is False else "unset" if a is None else "unknown")'
}
auto_update_was="$(auto_update)"

ADMIN_DNS="https://login.tailscale.com/admin/dns"
# status_field <field>: BackendState | AuthURL | serve (MagicDNS and HTTPS certificates: on|magicdns-off|https-off)
status_field() {
  { root tailscale status --json 2>/dev/null || true; } | python3 -c '
import json, sys
try: d = json.load(sys.stdin)
except ValueError: d = {}
f = sys.argv[1]
if f == "serve":
    t = d.get("CurrentTailnet") or {}
    print("magicdns-off" if t.get("MagicDNSEnabled") is False else "https-off" if not d.get("CertDomains") else "on")
else:
    print(d.get(f) or ("Unknown" if f == "BackendState" else ""))' "$1"
}
state() { status_field BackendState; }

current="$(state)"
for _ in 1 2 3 4 5; do   # a just-started daemon reports NoState/Starting for a moment
  case "$current" in NoState|Starting) sleep 1; current="$(state)" ;; *) break ;; esac
done

wait_s="${WIZARD_TAILSCALE_WAIT:-}"
if [ -z "$wait_s" ]; then
  if [ "${WIZARD_DETACHED:-0}" = 1 ] || (: </dev/tty) 2>/dev/null; then wait_s=1800; else wait_s=1; fi
fi
case "$wait_s" in ''|*[!0-9]*) wait_s=1800 ;; esac

if [ "$current" = "NeedsLogin" ]; then
  echo "Tailscale is installed. Open the sign-in link below to connect this box to YOUR tailnet."
  echo "Use the same Tailscale account on your phone or laptop. No shared team account is used."
  out="$(mktemp)"
  deadline=$(( $(date +%s) + wait_s ))
  # The line above promises a link, so a short wait (1 s for a fresh install) still waits for the link itself: the
  # daemon needs a few seconds to get it from Tailscale (wizard-app-manager#808: the install said "Open the sign-in
  # link below" and showed none). Bounded, and it never waits for the sign-in itself.
  link_deadline=$(( $(date +%s) + ${WIZARD_TAILSCALE_LINK_WAIT:-30} ))
  # `up --timeout` can refuse existing non-default preferences. Replay only the
  # CLI's explicit preservation command as argv, never shell code. `login` is NOT
  # a fallback: it switches to an empty profile and silently resets preferences.
  start_up() {
    local left=$(( deadline - $(date +%s) > 1 ? deadline - $(date +%s) : 1 ))
    (
      if ! root tailscale up --timeout="${left}s" >"$out" 2>&1; then
        local -a preserved=()
        mapfile -d '' -t preserved < <(python3 - "$out" <<'PY'
import pathlib, shlex, sys
text = pathlib.Path(sys.argv[1]).read_text()
if "non-default" not in text:
    sys.exit(0)
for line in text.splitlines():
    if not line.strip().startswith("tailscale up "):
        continue
    try:
        args = shlex.split(line.strip())
    except ValueError:
        break
    # Current official output uses --name=value or boolean --name. Fail closed
    # on unknown output shapes and never accept reset, reauth, or credentials.
    forbidden = {"--reset", "--force-reauth", "--auth-key", "--client-secret", "--id-token"}
    if args[:2] == ["tailscale", "up"] and all(
        a.startswith("--") and a.split("=", 1)[0] not in forbidden for a in args[2:]
    ):
        for arg in args[2:]:
            sys.stdout.write(arg + "\0")
    break
PY
)
        if [ "${#preserved[@]}" -gt 0 ]; then
          root tailscale up "${preserved[@]}" >>"$out" 2>&1 && : > "$out.ok"
        fi
      else
        : > "$out.ok"
      fi
    ) &
    up_pid=$!
  }
  # wait_running <seconds>: the owner approved (or `up` said so) but the daemon can take a moment to report Running.
  wait_running() {
    local end=$(( $(date +%s) + $1 ))
    while [ "$(date +%s)" -lt "$end" ]; do
      current="$(state)"; [ "$current" = Running ] && return 0
      sleep 2
    done
    current="$(state)"; [ "$current" = Running ]
  }
  start_up
  shown=""
  while :; do
    current="$(state)"
    [ "$current" = Running ] && break
    link="$(status_field AuthURL)"
    [ -n "$link" ] || link="$(grep -o 'https://login\.tailscale\.com/[^[:space:]]*' "$out" 2>/dev/null | tail -1 || true)"
    if [ -n "$link" ] && [ "$link" != "$shown" ]; then
      echo "Tailscale sign-in link:"
      echo "$link"
      echo "[wizard-os] owner-action: Open this link to connect your Wizard to your Tailscale: $link"
      shown="$link"
    fi
    if [ "$(date +%s)" -ge "$deadline" ]; then
      [ -z "$shown" ] && [ "$(date +%s)" -lt "$link_deadline" ] || break
    fi
    if ! kill -0 "$up_pid" 2>/dev/null; then
      current="$(state)"; [ "$current" = Running ] && break
      if [ "$wait_s" -le 1 ]; then
        # A short wait never starts a second `up`, but `up --timeout=1s` can exit before the daemon has the link:
        # keep reading it from the daemon until the link wait ends (Codex P1). Not when `up` refused to start a
        # sign-in at all (non-default settings it could not safely replay): no link is coming then.
        [ ! -f "$out.ok" ] && grep -q 'non-default' "$out" 2>/dev/null && break
        [ -z "$shown" ] && [ "$(date +%s)" -lt "$link_deadline" ] || break
        sleep 2; continue
      fi
      # `up` finished successfully: the login went through. Never start another `up` after that (it can begin a
      # new sign-in and leave the just-approved one looking unfinished); keep polling for Running until the deadline.
      if [ -f "$out.ok" ]; then sleep 2; continue; fi
      start_up   # `up` gave up early (or its link expired): a fresh link while the owner still has time
    fi
    sleep 2
  done
  # Out of time right after a link was shown: the owner may have just approved it. Give the daemon a short grace
  # period to report Running instead of finishing box-only seconds before it connects.
  if [ "$current" != Running ] && [ -n "$shown" ] && [ "$wait_s" -gt 1 ]; then
    wait_running "${WIZARD_TAILSCALE_GRACE:-90}" || true
  fi
  # Connected: let `up` finish on its own. Out of time: stop the CLI (the daemon keeps the pending login, so the
  # same link still works later; nothing is reset).
  [ "$current" = Running ] || kill "$up_pid" 2>/dev/null || true
  wait "$up_pid" 2>/dev/null || true
  current="$(state)"
  # Still signed out: the daemon keeps the pending sign-in, so its link still works after this script is done. Read it
  # back from the daemon (or what `up` printed) so the owner always gets it, also when it came too late for the loop.
  if [ "$current" = NeedsLogin ]; then
    pending="$(status_field AuthURL)"
    [ -n "$pending" ] || pending="$(grep -o 'https://login\.tailscale\.com/[^[:space:]]*' "$out" 2>/dev/null | tail -1 || true)"
    [ -n "$pending" ] || pending="$shown"
  fi
  rm -f "$out" "$out.ok"
  [ -z "$shown" ] || echo "[wizard-os] owner-action-done"
  if [ "$current" != "Running" ] && [ "$current" != "NeedsLogin" ]; then
    echo "Tailscale could not connect (state $current). Existing networking was not reset." >&2
    exit 1
  fi
elif [ "$current" = Unknown ] || [ "$current" = NoState ] || [ "$current" = Starting ]; then
  echo "Tailscale status is unavailable (state $current). Check sudo systemctl status tailscaled; existing networking was not reset." >&2
  exit 1
elif [ "$current" != "Running" ]; then
  echo "Tailscale already has state $current; leaving its settings alone. Run sudo tailscale up when ready."
fi
# Tailscale keeps itself up to date (wizard-app-manager#1757): a box left on its install-day Tailscale missed every
# later security fix. Runs on every install and every WizardOS update, so existing boxes get it on their next
# update. Only Tailscale's own `set --auto-update`, and only when it was never set: an owner who turned it off by
# hand (Apply false) keeps it off. Restarts nothing, never touches sign-in, state or Serve. After the sign-in step:
# `tailscale up` on a node that never signed in replaces every preference, so set before it, it would not stick.
# Where Tailscale can't update itself the set fails or doesn't stick; `wam tailscale` / os.sh status then flag an old
# version instead.
case "$(auto_update)/$auto_update_was" in
  */off)   # turned off by hand: kept off, also when a first `tailscale up` above reset it
    [ "$(auto_update)" = off ] || root tailscale set --auto-update=false >/dev/null 2>&1 || true
    echo "Tailscale auto-update: turned off on this box by hand; left off." ;;
  unset/*)
    if root tailscale set --auto-update >/dev/null 2>&1 && [ "$(auto_update)" = on ]; then
      echo "Tailscale auto-update: on (Tailscale installs its own updates from now on)."
    else
      echo "Tailscale auto-update: not available on this box; WizardOS status flags an old Tailscale instead."
    fi ;;
esac
serve=""
[ "$current" != Running ] || serve="$(status_field serve)"

# certs_work: the tailnet can issue this box an HTTPS certificate right now (the private https:// links need one).
# CertDomains alone can lag the admin switch; a real `tailscale cert` into a private temp dir proves it, and
# tailscaled caches the certificate for Serve. Nothing is kept on disk.
certs_work() {
  local dom tmp ok=1
  dom="$({ root tailscale status --json 2>/dev/null || true; } | python3 -c 'import json,sys
try: print((json.load(sys.stdin).get("CertDomains") or [""])[0])
except ValueError: print("")')"
  [ -n "$dom" ] || return 1
  tmp="$(mktemp -d)"
  root tailscale cert --cert-file "$tmp/c.pem" --key-file "$tmp/k.pem" "$dom" >/dev/null 2>&1 && ok=0
  rm -rf "$tmp"
  return "$ok"
}
# MagicDNS/HTTPS certificates off (every brand-new tailnet): one explicit owner action, then continue by itself as
# soon as a certificate can be issued. Detached/terminal installs wait like the sign-in does; others note it.
if [ "$current" = Running ] && [ "$serve" != on ] && [ "$wait_s" -gt 1 ]; then
  what="MagicDNS"; [ "$serve" = https-off ] && what="HTTPS certificates"
  echo "Private access: Tailscale connected, but $what is off on your tailnet, so there is no private Wizard link yet."
  echo "Turn on MagicDNS and HTTPS Certificates here (one time); the install continues by itself:"
  echo "$ADMIN_DNS"
  echo "[wizard-os] owner-step: Your Tailscale network needs HTTPS turned on once, so your Wizard gets its private https link. Open this page, turn on MagicDNS and HTTPS Certificates, and the install continues by itself: $ADMIN_DNS"
  deadline=$(( $(date +%s) + wait_s )); certs_ok=""
  while :; do
    serve="$(status_field serve)"
    if [ "$serve" = on ] && certs_work; then certs_ok=1; break; fi
    [ "$(date +%s)" -lt "$deadline" ] || break
    sleep "${WIZARD_CERT_POLL_SECS:-10}"
  done
  echo "[wizard-os] owner-action-done"
  if [ -n "$certs_ok" ]; then
    echo "Private access: HTTPS certificates are on; continuing."
  elif [ "$serve" = on ]; then
    serve=https-off   # switched on, but no certificate could be issued in time: still no private link
  fi
fi

home="${WIZARD_OS_HOME:-$HOME/.wizard-os}"
mkdir -p "$home"
# Store only the provider and connection state, never credentials. Atomic so readers see a complete record.
python3 - "$home/private-access.json" "$current" "$serve" <<'PY'
import json, os, pathlib, sys, tempfile
path = pathlib.Path(sys.argv[1])
record = {"provider": "tailscale", "runtime": "host", "state": sys.argv[2], "installed": True}
if sys.argv[3]:
    record["serve_ready"] = sys.argv[3] == "on"
fd, name = tempfile.mkstemp(prefix=".private-access-", dir=path.parent)
try:
    with os.fdopen(fd, "w") as f:
        json.dump(record, f, indent=2)
        f.write("\n")
    os.replace(name, path)
finally:
    if os.path.exists(name): os.unlink(name)
PY
if [ "$current" = "Running" ] && [ "$serve" != on ]; then
  what="MagicDNS"; [ "$serve" = https-off ] && what="HTTPS certificates"
  echo "Private access: Tailscale connected, but $what is off on your tailnet, so there are no private links yet."
  echo "Turn on MagicDNS and HTTPS certificates here, then run the install command again:"
  echo "$ADMIN_DNS"
  echo "[wizard-os] note: $what is off on your tailnet. Turn on MagicDNS and HTTPS certificates at $ADMIN_DNS, then run the install command again. Until then WizardOS is box-only."
elif [ "$current" = "Running" ]; then
  echo "Private access: Tailscale connected (existing settings preserved)."
elif [ -n "${pending:-}" ]; then
  echo "Private access: Tailscale preinstalled, not connected yet. Open this sign-in link to connect it:"
  echo "$pending"
  # Kept in the install status after the install ends (the owner-action above is cleared when this script moves on).
  echo "[wizard-os] login-pending: $pending"
  echo "[wizard-os] note: Tailscale is not connected yet, so WizardOS is box-only. Open the Tailscale sign-in link to connect it, then run the install command again."
else
  echo "Private access: Tailscale preinstalled, not connected yet. Later: sudo tailscale up"
  echo "[wizard-os] note: Tailscale is not connected yet, so WizardOS is box-only. Connect it, then run the install command again."
fi
