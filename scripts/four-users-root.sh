#!/usr/bin/env bash
# four-users-root.sh: the root-only half of the WizardOS four-user layout. Run as root by get.sh (fresh installs and
# reruns on a four-user box) and by migrate.sh (a running single-user box). Idempotent; every step checks first.
#
#   four-users-root.sh prepare <apps-user>   before the apps account's install phase: accounts, layout file, sudoers
#                                            (no NOPASSWD:ALL; repair wrapper), agent homes, Hermes home + app-data
#                                            symlink, firewall unit, /proc hidepid, Tailscale socket lock
#   four-users-root.sh finish  <apps-user>   after wam is installed: the Hermes home (moved in if an app created it),
#                                            Files ACLs, firewall reload (app ports from apps.json), OS-patch helper
#
# Accounts: <apps-user> (wizard-apps) owns Docker, Runtipi, wam and the app data and has no blanket sudo;
# wizard-app-access (the box's agent: Hermes app runs as its uid, home /home/wizard-app-access/.hermes),
# wizard-no-app-access (no app access: no docker/sudo/app data; only the app ports in /etc/wizard-users/policy),
# wizard-machine-access (sudo only for /usr/local/sbin/wizard-machine-access-ctl, fixed wam verbs run as <apps-user>).
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "four-users-root.sh: run as root" >&2; exit 2; }
ACTION=${1:?prepare|finish}; APPS=${2:?apps user}
APPACC=${WIZARD_APP_ACCESS_USER:-wizard-app-access} NOAPP=${WIZARD_NO_APP_ACCESS_USER:-wizard-no-app-access} MACHINE=${WIZARD_MACHINE_ACCESS_USER:-wizard-machine-access}
CONF=/etc/wizard-users STORE=wizardapps
id "$APPS" >/dev/null 2>&1 || { echo "four-users-root.sh: no account $APPS" >&2; exit 2; }
AUID=$(id -u "$APPS"); AGID=$(id -g "$APPS"); AHOME=$(getent passwd "$APPS" | cut -d: -f6)
RT=$AHOME/runtipi HAPP=$AHOME/runtipi/app-data/$STORE/hermes-agent
say() { printf '[four-users] %s\n' "$*"; }
as_apps() {
  runuser -u "$APPS" -- env -i HOME="$AHOME" USER="$APPS" LOGNAME="$APPS" XDG_RUNTIME_DIR="/run/user/$AUID" \
    DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$AUID/bus" PATH="$AHOME/.local/bin:/usr/local/bin:/usr/bin:/bin" "$@"
}
need_pkg() { command -v "$1" >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y -qq "$2" >/dev/null; }

accounts() {
  for u in "$APPACC" "$NOAPP" "$MACHINE"; do
    if ! id "$u" >/dev/null 2>&1; then useradd -m -s /bin/bash -U "$u"; say "created $u ($(id -u "$u"))"; fi
    chmod 700 "$(getent passwd "$u" | cut -d: -f6)"
    for g in docker sudo adm; do gpasswd -d "$u" "$g" >/dev/null 2>&1 || true; done
  done
  install -d -m 755 "$CONF"
  printf '%s\n' "$APPACC" "$NOAPP" "$MACHINE" > "$CONF/agents"          # get.sh: these ~/.hermes are not "existing Hermes"
  printf 'APPS_USER=%s\nAPP_ACCESS_USER=%s\nNO_APP_ACCESS_USER=%s\nMACHINE_ACCESS_USER=%s\n' "$APPS" "$APPACC" "$NOAPP" "$MACHINE" > "$CONF/layout"
  chmod 644 "$CONF/agents" "$CONF/layout"                           # wam/agent_user.py reads APP_ACCESS_USER
  chmod 700 "$AHOME"
  usermod -aG docker "$APPS"
  for u in "$NOAPP" "$MACHINE"; do
    h=$(getent passwd "$u" | cut -d: -f6)/.hermes
    install -d -o "$u" -g "$u" -m 700 "$h"
    [ -f "$h/config.yaml" ] || { printf '# %s Hermes home. MCP servers: only apps the owner allows (/etc/wizard-users/policy).\nmcp_servers: {}\n' "$u" > "$h/config.yaml"
      chown "$u:$u" "$h/config.yaml"; chmod 600 "$h/config.yaml"; }
  done
}

sudoers() {
  rm -f /etc/sudoers.d/90-wizard-wizard /etc/sudoers.d/90-wizard-"$APPS"
  if [ -f /etc/sudoers.d/wizard-os-maintenance ] && ! grep -q "^$APPS " /etc/sudoers.d/wizard-os-maintenance; then
    sed -i -E "s/^[a-z_][a-z0-9_-]* ALL=/$APPS ALL=/" /etc/sudoers.d/wizard-os-maintenance   # renamed owner
  fi
  install -d -m 755 /usr/local/sbin
  local t; t=$(mktemp /usr/local/sbin/.wizard-machine-access-ctl.XXXXXX)
  cat > "$t" <<EOF
#!/bin/bash
# wizard-machine-access-ctl: the only thing $MACHINE may run with sudo. Runs a fixed set of wam verbs as $APPS.
# Never a shell, never wam flags from the caller, app ids checked against a strict pattern. Logged to syslog.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
AUID=\$(id -u $APPS); AHOME=\$(getent passwd $APPS | cut -d: -f6)
wam() { runuser -u $APPS -- env -i HOME="\$AHOME" USER=$APPS LOGNAME=$APPS XDG_RUNTIME_DIR=/run/user/\$AUID \\
  DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/\$AUID/bus PATH="\$AHOME/.local/bin:/usr/local/bin:/usr/bin:/bin" \\
  "\$AHOME/.local/bin/wam" "\$@"; }
app() { [[ "\${1:-}" =~ ^[a-z0-9][a-z0-9-]{0,62}(:[a-z0-9-]{1,40})?\$ ]] || { echo "bad app id" >&2; exit 2; }; }
verb=\${1:-}; [ \$# -le 2 ] || { echo "too many arguments" >&2; exit 2; }
logger -t wizard-machine-access-ctl "by \${SUDO_USER:-?}: \$*"
case "\$verb" in
  doctor)   wam doctor ;;
  apps)     wam apps ;;
  slots)    wam slots ;;
  start)    app "\${2:-}"; wam app start "\$2" ;;
  stop)     app "\${2:-}"; wam app stop "\$2" ;;
  restart)  app "\${2:-}"; wam app stop "\$2"; wam app start "\$2" ;;
  update)   app "\${2:-}"; wam app update "\$2" ;;
  install)  app "\${2:-}"; wam install "\$2" ;;
  start-all) wam app start-all ;;
  runtipi-restart) wam restart ;;
  *) echo "usage: wizard-machine-access-ctl doctor|apps|slots|start-all|runtipi-restart|start|stop|restart|update|install <app>" >&2; exit 2 ;;
esac
EOF
  chown root:root "$t"; chmod 755 "$t"; mv -f "$t" /usr/local/sbin/wizard-machine-access-ctl
  t=$(mktemp /etc/sudoers.d/.91-wizard-machine-access.XXXXXX)
  printf '%s ALL=(root) NOPASSWD: /usr/local/sbin/wizard-machine-access-ctl\n' "$MACHINE" > "$t"; chmod 440 "$t"
  if visudo -cqf "$t"; then mv -f "$t" /etc/sudoers.d/91-wizard-machine-access; else rm -f "$t"; exit 1; fi
  visudo -cq
}

hermes_home() {  # the app-access agent's Hermes home, and the app-data path the Hermes app mounts pointing at it
  local PH PUID PGID moved=0
  PH=$(getent passwd "$APPACC" | cut -d: -f6)/.hermes; PUID=$(id -u "$APPACC"); PGID=$(id -g "$APPACC")
  install -d -o "$AUID" -g "$AGID" "$RT/app-data/$STORE" "$HAPP" 2>/dev/null || install -d "$HAPP"
  if [ -d "$HAPP/data" ] && [ ! -L "$HAPP/data" ]; then   # an app (or the stock layout) made a real folder there
    if [ -d "$PH" ] && [ -z "$(ls -A "$PH" 2>/dev/null)" ]; then rmdir "$PH"; fi
    [ -e "$PH" ] && mv "$PH" "$PH.empty-$(date +%s)"
    mv "$HAPP/data" "$PH"; moved=1
  fi
  install -d -o "$PUID" -g "$PGID" -m 700 "$PH"
  [ -L "$HAPP/data" ] || ln -s "$PH" "$HAPP/data"
  [ "$moved" = 1 ] && chown -R "$PUID:$PGID" "$PH"
  chown "$PUID:$PGID" "$PH"; chmod 700 "$PH"
  # wam (as the apps uid, Docker group = root-equivalent anyway) reads the agent's config.yaml from the host and
  # traverses /home/<app-access> to reach it through the symlink; "other" (the other two) stays at 0.
  need_pkg setfacl acl
  setfacl -R -m "u:$AUID:rwX" -m "d:u:$AUID:rwX" -m "d:u:$PUID:rwX" "$PH"
  setfacl -m "u:$AUID:x" "$(dirname "$PH")"
  chmod o-rwx "$PH"
  echo "$moved"
}

files_acl() {  # Files shares the app-access agent's engine mounts (Inbox, Imported rw; Downloads ro)
  local M=$RT/media PUID; PUID=$(id -u "$APPACC")
  for d in Inbox Imported; do [ -d "$M/$d" ] && setfacl -R -m "u:$PUID:rwX" -m "d:u:$PUID:rwX" -m "d:u:$AUID:rwX" "$M/$d"; done
  [ -d "$M/Downloads" ] && setfacl -R -m "u:$PUID:rX" -m "d:u:$PUID:rX" "$M/Downloads"
  return 0
}

firewall_unit() {
  need_pkg nft nftables
  install -d -m 755 "$CONF"
  if [ ! -f "$CONF/policy" ]; then
    cat > "$CONF/policy" <<'EOF'
# Which local TCP ports each agent's host processes may open (space separated). Everything else on this host
# (any local address) and every private/Tailscale/container address is refused. Internet stays open.
# APP_ACCESS_PORTS=auto: every app MCP port in the apps account's ~/.wizard-os/apps.json (as `wam apps` writes it).
APP_ACCESS_PORTS=auto
# No app access: only the apps the owner allows (default: Transcriber only).
NO_APP_ACCESS_PORTS="8791"
# Machine access works through sudo wizard-machine-access-ctl (runs as the apps account); its own processes reach no app.
MACHINE_ACCESS_PORTS=""
EOF
  fi
  cat > /usr/local/sbin/wizard-users-firewall <<EOF
#!/bin/bash
# Build and load table inet wizard_users from $CONF/policy. Docker's own tables are never touched.
set -euo pipefail
. $CONF/policy
if [ "\$APP_ACCESS_PORTS" = auto ]; then
  APP_ACCESS_PORTS=\$(python3 -c 'import json,sys,re
try: d=json.load(open(sys.argv[1]))
except Exception: d={}
a=d.get("apps",d); a=a.values() if isinstance(a,dict) else a
print(" ".join(sorted({m.group(1) for v in a if isinstance(v,dict) and isinstance(v.get("mcp"),dict)
  for m in [re.search(r"127\.0\.0\.1:(\d+)/", str(v["mcp"].get("url","")))] if m})))' $AHOME/.wizard-os/apps.json)
fi
set_of() { local s; s=\$(echo \$* | tr ' ' ','); [ -n "\$s" ] && echo "elements = { \$s }" || true; }
chain() {  # chain name ports-set-name
  cat <<CH
  chain \$1 {
    oifname "lo" tcp dport @\$2 accept
    oifname "lo" ip daddr 127.0.0.53 meta l4proto { tcp, udp } th dport 53 accept
    oifname "lo" counter reject
    ip daddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 100.64.0.0/10, 169.254.0.0/16 } counter reject
    ip6 daddr { fc00::/7, fe80::/10 } counter reject
    accept
  }
CH
}
{
cat <<HEAD
table inet wizard_users
delete table inet wizard_users
table inet wizard_users {
  set app_access_ports { type inet_service; \$(set_of \$APP_ACCESS_PORTS) }
  set no_app_access_ports { type inet_service; \$(set_of \$NO_APP_ACCESS_PORTS) }
  set machine_access_ports { type inet_service; \$(set_of \$MACHINE_ACCESS_PORTS) }
  chain out {
    # before Docker's output DNAT (-100), so the original 127.0.0.1:<port> is what is matched
    type filter hook output priority -160; policy accept;
    meta skuid $(id -u "$NOAPP") jump no_app_access
    meta skuid $(id -u "$MACHINE") jump machine_access
    meta skuid $(id -u "$APPACC") jump app_access
  }
HEAD
chain no_app_access no_app_access_ports; chain machine_access machine_access_ports; chain app_access app_access_ports
echo "}"
} > $CONF/firewall.nft
nft -f $CONF/firewall.nft
echo "wizard_users loaded: app-access=[\$APP_ACCESS_PORTS] no-app-access=[\$NO_APP_ACCESS_PORTS] machine-access=[\$MACHINE_ACCESS_PORTS]"
EOF
  chmod 755 /usr/local/sbin/wizard-users-firewall
  cat > /etc/systemd/system/wizard-users-firewall.service <<'EOF'
[Unit]
Description=Per-user egress walls for the WizardOS agents (table inet wizard_users)
After=network-pre.target
Before=network-online.target docker.service
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/wizard-users-firewall
ExecStop=/usr/sbin/nft delete table inet wizard_users
[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable wizard-users-firewall.service >/dev/null 2>&1
  systemctl restart wizard-users-firewall.service
  systemctl --no-pager -n0 status wizard-users-firewall.service | sed -n 3p
}

proc_and_tailscale() {
  # /proc hidepid=invisible: the agents see only their own processes (no other users' command lines or environment
  # names). Exempt group wizard-proc: the apps account (root-equivalent through Docker anyway) and polkitd, which
  # must read requesters' /proc entries. nosuid,nodev,noexec are systemd's own options for /proc: a remount drops what
  # it does not name. Root (logind, Docker, get.sh's Hermes detection) is never restricted.
  getent group wizard-proc >/dev/null || groupadd -r wizard-proc
  usermod -aG wizard-proc "$APPS"
  id polkitd >/dev/null 2>&1 && usermod -aG wizard-proc polkitd
  local pg; pg=$(getent group wizard-proc | cut -d: -f3)
  if ! grep -qE '^proc\s+/proc\s' /etc/fstab; then
    printf 'proc /proc proc nosuid,nodev,noexec,relatime,hidepid=invisible,gid=%s 0 0\n' "$pg" >> /etc/fstab
  else
    sed -i -E "s#^proc\s+/proc\s+proc\s+\S+#proc /proc proc nosuid,nodev,noexec,relatime,hidepid=invisible,gid=$pg#" /etc/fstab
  fi
  mount -o remount,rw,nosuid,nodev,noexec,relatime,hidepid=invisible,gid="$pg" /proc
  # Tailscale: the LocalAPI socket is 0666 by default, so any account could read the tailnet (`tailscale status`:
  # devices, names, addresses). Only the operator (the apps account) and root may talk to it now.
  if command -v tailscale >/dev/null && systemctl cat tailscaled >/dev/null 2>&1; then
    getent group wizard-tailscale >/dev/null || groupadd -r wizard-tailscale
    usermod -aG wizard-tailscale "$APPS"
    install -d -m 755 /etc/systemd/system/tailscaled.service.d
    cat > /etc/systemd/system/tailscaled.service.d/50-wizard-users.conf <<'EOF'
# WizardOS four users: only root and the wizard-tailscale group (the apps account, Tailscale's operator) may use the
# LocalAPI socket. tailscaled creates it 0666 at start; narrow it as soon as it exists.
[Service]
ExecStartPost=/bin/sh -c 'for i in $(seq 1 100); do [ -S /run/tailscale/tailscaled.sock ] && break; sleep 0.1; done; chgrp wizard-tailscale /run/tailscale/tailscaled.sock && chmod 0660 /run/tailscale/tailscaled.sock'
EOF
    # A box not yet on a tailnet (NeedsLogin) keeps no prefs across a tailscaled restart, so the operator set below
    # was gone after a reboot (VM test). Set it again on every start; harmless when it is already set.
    printf "ExecStartPost=-/bin/sh -c 'sleep 1; /usr/bin/tailscale set --operator=%s'\n" "$APPS" \
      >> /etc/systemd/system/tailscaled.service.d/50-wizard-users.conf
    systemctl daemon-reload
    if [ -S /run/tailscale/tailscaled.sock ]; then   # running now: narrow it without a restart (no tailnet blip)
      chgrp wizard-tailscale /run/tailscale/tailscaled.sock && chmod 0660 /run/tailscale/tailscaled.sock
    fi
    local op; op=$(tailscale debug prefs 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin).get("OperatorUser") or "")' 2>/dev/null || true)
    [ "$op" = "$APPS" ] || { tailscale set --operator="$APPS" && say "tailscale operator: ${op:-none} -> $APPS"; }
  fi
}

maint_helper() {  # the OS-patch helper and its one sudoers line for the apps account (wam maintain setup, as root)
  local W; W=$(sed -n 's/^cd "\(.*\)" && exec.*/\1/p' "$AHOME/.local/bin/wam" 2>/dev/null | head -1)
  [ -n "$W" ] && [ -f "$W/wam/maintain.py" ] || { say "maintenance helper: wam not installed yet"; return 0; }
  [ -f "$AHOME/.wizard-os/maintenance.json" ] && grep -q '"helper_removed": *true' "$AHOME/.wizard-os/maintenance.json" &&
    { say "maintenance helper: removed by the owner, left out"; return 0; }
  (cd "$W" && SUDO_USER="$APPS" python3 -m wam maintain setup --json 2>&1 | python3 -c 'import json,sys
try: d=json.load(sys.stdin); print("maintenance helper:", d.get("helper"), d.get("state") or "", d.get("reason") or "")
except Exception: print("maintenance helper: unreadable answer")') || true
}

case "$ACTION" in
  prepare)
    # before the apps account's user manager starts (groups are read then); the Hermes home is linked here only when
    # the Hermes app already exists (a rerun): on a new box `finish` moves the folder the app's install made.
    accounts; sudoers; firewall_unit; proc_and_tailscale
    [ -e "$HAPP/data" ] && hermes_home >/dev/null
    say "prepared: $APPS owns the apps (no blanket sudo); agents $APPACC $NOAPP $MACHINE" ;;
  finish)
    accounts; sudoers
    moved=$(hermes_home)
    # the agent's uid as wam's own override block (wam agent-user; an older wam without it keeps a hand edit)
    if as_apps wam agent-user status >/dev/null 2>&1; then
      as_apps wam agent-user sync | python3 -c 'import json,sys; d=json.load(sys.stdin); print("[four-users] agent user:", d["uid"], "override changed:", d.get("changed"))'
    fi
    E=hermes-agent_wizardapps-hermes-agent-engine-1
    if docker ps --format '{{.Names}}' | grep -qx "$E" &&
       { [ "$moved" = 1 ] || [ "$(docker exec "$E" id -u hermes 2>/dev/null)" != "$(id -u "$APPACC")" ]; }; then
      say "restarting the Hermes app as $APPACC ($(id -u "$APPACC"))"
      as_apps wam app stop "hermes-agent:$STORE" >/dev/null; as_apps wam network reconcile >/dev/null || say "note: wam network reconcile reports a problem (see it with: wam network reconcile)"
      as_apps wam app start "hermes-agent:$STORE" >/dev/null
      for _ in $(seq 1 60); do [ "$(docker exec "$E" id -u hermes 2>/dev/null)" = "$(id -u "$APPACC")" ] && break; sleep 2; done
    fi
    docker ps --format '{{.Names}}' | grep -qx "$E" && say "Hermes engine uid: $(docker exec "$E" id -u hermes 2>/dev/null)"
    files_acl; firewall_unit; proc_and_tailscale; maint_helper
    say "finished" ;;
  *) echo "usage: four-users-root.sh prepare|finish <apps-user>" >&2; exit 2 ;;
esac
