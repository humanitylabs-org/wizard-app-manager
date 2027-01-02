#!/usr/bin/env bash
# migrate.sh: turn a single-user WizardOS box (fresh mode: user `wizard` owns Docker, Runtipi, wam, all app data,
# NOPASSWD:ALL sudo, and the Hermes app container runs as uid 1000) into four users:
#   wizard-apps    the old `wizard` account renamed (same uid, same home path): Docker group, Runtipi, wam, app data.
#                  Loses NOPASSWD:ALL; keeps only the os-patch allowlist wam already installed.
#   wizard-app-access the box's own agent. Hermes home moves to /home/wizard-app-access/.hermes (0700, owned by it) and the
#                  Hermes engine container is remapped to its uid (HERMES_UID). Host processes of this user may
#                  reach the app MCP ports only (nft meta skuid).
#   wizard-no-app-access   no app access: own 0700 home and Hermes home, no docker, no sudo, cannot read app data or
#                  other homes; nft allows only the app ports listed in /etc/wizard-users/policy (owner's choice).
#   wizard-machine-access   approved repairs only: no docker, no app data; sudo only for /usr/local/sbin/wizard-machine-access-ctl, a
#                  root-owned wrapper that runs a fixed set of wam verbs as wizard-apps.
# Run as root on the box. Idempotent: every step checks its state first. Backup of everything changed goes to
# /var/lib/wizard-users/backup (rollback.sh uses it). Prints timestamps per step.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 2; }

OLD=${OLD_USER:-wizard}
APPS=wizard-apps APPACC=wizard-app-access NOAPP=wizard-no-app-access MACHINE=wizard-machine-access
STATE=/var/lib/wizard-users
BK=$STATE/backup
CONF=/etc/wizard-users
STORE=wizardapps
# A box whose owner is also in a sudo group (an account made by hand; the installer's own `wizard` is not): after the
# rename wizard-apps could still run anything with its password. APPS_SUDO=drop takes it out of the group, and is
# refused when nothing else could administer the machine. The default keeps it and says so; verify.sh reports it.
APPS_SUDO=${APPS_SUDO:-keep}
case "$APPS_SUDO" in keep|drop) ;; *) echo "APPS_SUDO must be keep or drop" >&2; exit 2 ;; esac
# A re-run after an interrupted one: the account's old name is in the record, whatever OLD_USER says now.
if [ -s "$BK/owner.txt" ]; then read -r was _ < "$BK/owner.txt" || true; [ "${was:-$APPS}" = "$APPS" ] || OLD=$was; fi
T0=$(date +%s)
step() { printf '\n[%3ss] == %s\n' "$(( $(date +%s) - T0 ))" "$*"; }

# Which account owns the box now? (first run: $OLD; re-run: $APPS)
if id "$APPS" >/dev/null 2>&1; then OWNER=$APPS
elif id "$OLD" >/dev/null 2>&1; then OWNER=$OLD
else echo "neither $OLD nor $APPS exists; not a WizardOS fresh box" >&2; exit 2; fi
AUID=$(id -u "$OWNER"); AGID=$(id -g "$OWNER")
AHOME=$(getent passwd "$OWNER" | cut -d: -f6)
RT=$AHOME/runtipi
HAPP=$RT/app-data/$STORE/hermes-agent
OVR=$RT/user-config/$STORE/hermes-agent/docker-compose.yml
[ -f "$RT/.env" ] || { echo "no Runtipi at $RT" >&2; exit 2; }
# Only fresh-mode boxes (rootful Docker, Hermes in the hermes-agent app). An alongside box (host Hermes) or rootless
# Docker is a different layout that was never rehearsed: refuse before changing anything.
if [ -f "$AHOME/.wizard-os/alongside.json" ] || grep -qE '"mode": *"alongside"' "$AHOME/.wizard-os/release.json" 2>/dev/null; then
  echo "this box runs WizardOS alongside a host Hermes; the four-user migration supports fresh-mode boxes only" >&2; exit 2
fi
if [ -S "/run/user/$AUID/docker.sock" ] || ! [ -S /var/run/docker.sock ]; then
  echo "rootless (or no system) Docker; the four-user migration supports rootful Docker only" >&2; exit 2
fi
# This stops every process of the owner account. Started from inside its own session or one of its services (a nightly
# timer, `sudo` in its SSH login), it would end itself half way.
if [ "$OWNER" = "$OLD" ] && grep -q "/user-$AUID\.slice/" "${SELF_CGROUP:-/proc/self/cgroup}"; then
  echo "start this outside $OWNER's own session, so that it survives: systemd-run --collect --pipe --wait bash $(realpath "$0")" >&2; exit 2
fi
admin_groups() { local g; for g in sudo wheel admin; do id -nG "$1" | tr ' ' '\n' | grep -x "$g" || true; done; }
other_admin() {  # a way to administer the machine that is not $OWNER: prints it, or fails
  local g u
  for g in sudo wheel admin; do
    for u in $(getent group "$g" | cut -d: -f4 | tr ',' ' '); do
      case "$u" in "$OWNER"|"$OLD"|"$APPS"|"$APPACC"|"$NOAPP"|"$MACHINE") continue ;; esac
      [ "$(passwd -S "$u" 2>/dev/null | awk '{print $2}')" = P ] && { echo "$u (group $g, has a password)"; return 0; }
    done
  done
  if [ -s /root/.ssh/authorized_keys ] && sshd -T 2>/dev/null | grep -qE '^permitrootlogin (yes|without-password|prohibit-password)$'; then
    echo "root by SSH key"; return 0; fi
  [ "$(passwd -S root 2>/dev/null | awk '{print $2}')" = P ] && { echo "root's password"; return 0; }
  return 1
}
if [ "$APPS_SUDO" = drop ] && [ -n "$(admin_groups "$OWNER")" ] && ! other_admin >/dev/null; then
  echo "APPS_SUDO=drop: $OWNER is the only account that can administer this machine. Set up another way first; nothing was changed." >&2; exit 2
fi
# This removes the owner account's passwordless sudo. Where that is the only way to administer the machine, stop here.
if [ "$OWNER" = "$OLD" ] && ! other_admin >/dev/null &&
   ! { [ -n "$(admin_groups "$OWNER")" ] && [ "$(passwd -S "$OWNER" 2>/dev/null | awk '{print $2}')" = P ]; }; then
  echo "after this nobody could administer the machine: $OWNER loses its passwordless sudo and has no password, and there is no other administrator. Set one up first; nothing was changed." >&2; exit 2
fi
install -d -m 700 "$STATE" "$BK"

as_apps() {  # run a command as the apps owner with its user bus
  local u; u=$(id -un "$AUID")
  runuser -u "$u" -- env -i HOME="$AHOME" USER="$u" LOGNAME="$u" XDG_RUNTIME_DIR="/run/user/$AUID" \
    DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$AUID/bus" PATH="$AHOME/.local/bin:/usr/local/bin:/usr/bin:/bin" "$@"
}

# Runtipi can lose a stop (seen once: 300 s of waiting, app still up). The agent's home must not move under a running
# agent: after 120 s its containers are stopped directly, and if one is still there nothing goes on.
stop_agent() {
  as_apps timeout 120 wam app stop "hermes-agent:$STORE" && ! agent_up && return 0
  echo "note: the app's own stop did not finish; stopping its containers directly"
  docker ps -q --filter "name=^hermes-agent_$STORE-" | xargs -r docker stop -t 60 >/dev/null || true
  ! agent_up || { echo "the agent does not stop; its home was not moved" >&2; return 1; }
}
agent_up() { docker ps --format '{{.Names}}' | grep -q "^hermes-agent_$STORE-"; }

step "0. backup of sudoers, passwd/group, override (once)"
if [ ! -f "$BK/done" ]; then
  rm -rf "$BK"; install -d -m 700 "$BK"   # a copy cut off half way is taken again
  cp -a /etc/sudoers.d "$BK/sudoers.d"
  cp -a /etc/passwd /etc/group /etc/shadow /etc/gshadow "$BK/"
  [ -f "$OVR" ] && cp -a "$OVR" "$BK/hermes-override.yml"
  ls /var/lib/systemd/linger > "$BK/linger.txt" 2>/dev/null || true
  echo "$OWNER $AUID $AHOME" > "$BK/owner.txt"
  stat -c %a "$AHOME" > "$BK/home-mode"
  grep -E '^proc[[:space:]]+/proc[[:space:]]' /etc/fstab > "$BK/fstab-proc" || true
  sync -f "$BK"; touch "$BK/done"; sync -f "$BK"   # "done" must never survive a power cut that the copies did not
fi
# A migration that fails or is interrupted part way puts the single-user box back itself. Not on a box that already
# finished one: there a failed re-run only makes sure the services run. After a power cut nothing can run here: run
# this script again (it continues), or rollback.sh.
put_back() {
  local rc=$?; trap - EXIT; trap '' INT TERM HUP   # a second signal must not stop the undo half way
  [ "$rc" -eq 0 ] && return 0
  if [ -f "$STATE/complete" ]; then
    echo "migrate.sh failed (exit $rc) on a box that is already migrated: starting its services again" >&2
    systemctl start docker.socket docker.service "user@$AUID.service" || true
  else
    echo "migrate.sh failed (exit $rc): putting the single-user box back" >&2
    if bash "$(dirname "$0")/rollback.sh"; then echo "migrate.sh: the box is back as it was before; nothing was migrated" >&2
    else echo "migrate.sh: putting it back failed too; run rollback.sh again" >&2; fi
  fi
  exit "$rc"
}
trap put_back EXIT; trap 'exit 130' INT; trap 'exit 143' TERM; trap 'exit 129' HUP

step "1. the three new accounts (homes 0700, no extra groups)"
mkuser() {  # mkuser name: system-wide normal account, home 0700, no sudo/docker groups
  if ! id "$1" >/dev/null 2>&1; then useradd -m -s /bin/bash -U "$1"; echo "created $1 ($(id -u "$1"))"; fi
  chmod 700 "$(getent passwd "$1" | cut -d: -f6)"
  for g in docker sudo adm; do gpasswd -d "$1" "$g" >/dev/null 2>&1 || true; done
}
for u in $APPACC $NOAPP $MACHINE; do mkuser "$u"; done
# root-owned list of the box's own agent accounts (proposed os.sh reads it so their ~/.hermes are not "existing Hermes")
install -d -m 755 /etc/wizard-users; printf '%s\n' $APPACC $NOAPP $MACHINE > /etc/wizard-users/agents
PUID=$(id -u $APPACC); PGID=$(id -g $APPACC)

step "2. stop the Hermes app (its container must not come back with the old uid)"
if docker ps --format '{{.Names}}' | grep -q '^hermes-agent_wizardapps-hermes-agent-engine-1$' \
   && ! grep -Eq "^ +HERMES_UID: ['\"]?${PUID}['\"]?\s*$" "$OVR" 2>/dev/null; then
  stop_agent
fi

step "3. rename $OLD -> $APPS (same uid $AUID, same home $AHOME); needs every uid-$AUID process stopped"
if [ "$OWNER" = "$OLD" ]; then
  echo "downtime starts: $(date +%T)"
  systemctl stop docker.socket docker.service
  systemctl stop "user@$AUID.service" || true
  pkill -u "$AUID" || true; sleep 2; pkill -9 -u "$AUID" || true
  usermod -l "$APPS" "$OLD"
  OWNER=$APPS
  RENAMED=1
fi
# on their own: an earlier run can have been cut off right after the line above
if getent group "$OLD" >/dev/null && ! getent group "$APPS" >/dev/null; then groupmod -n "$APPS" "$OLD"; fi
rm -f "/var/lib/systemd/linger/$OLD"
loginctl enable-linger "$APPS" 2>/dev/null || touch "/var/lib/systemd/linger/$APPS"
usermod -aG docker "$APPS"
# Tailscale remembers its operator by NAME: a box whose operator was `wizard` must name wizard-apps now, or wam's
# non-root tailscale calls (links, serve) fail and the installer asks for an administrator approval on the next update.
if command -v tailscale >/dev/null && [ "$(tailscale debug prefs 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin).get("OperatorUser") or "")' 2>/dev/null)" = "$OLD" ]; then
  tailscale set --operator="$APPS" && echo "tailscale operator: $OLD -> $APPS"
fi

step "4. sudoers: no NOPASSWD:ALL for anyone; apps keeps the os-patch allowlist; machine access gets its repair wrapper"
rm -f "/etc/sudoers.d/90-wizard-$OLD" "/etc/sudoers.d/90-wizard-$APPS"
if [ -f /etc/sudoers.d/wizard-os-maintenance ] && grep -q "^$OLD " /etc/sudoers.d/wizard-os-maintenance; then
  sed -i "s/^$OLD /$APPS /" /etc/sudoers.d/wizard-os-maintenance
fi
gone=$(grep -lE "^[[:space:]]*$OLD[[:space:]]" /etc/sudoers /etc/sudoers.d/* 2>/dev/null | tr '\n' ' ' || true)
[ -z "$gone" ] || echo "note: sudo rules in ${gone}name $OLD, which no longer exists: they do nothing now (rollback.sh makes them work again)"
AG=$(admin_groups "$APPS")
if [ -n "$AG" ] && [ "$APPS_SUDO" = drop ]; then
  for g in $AG; do grep -qx "$g" "$BK/admin-groups" 2>/dev/null || echo "$g" >> "$BK/admin-groups"; gpasswd -d "$APPS" "$g" >/dev/null; done
  echo "$APPS left the group(s) $(echo $AG); this machine is administered through: $(other_admin)"
elif [ -n "$AG" ]; then
  echo "note: $APPS is still in the group(s) $(echo $AG): with its password it can run anything as root. APPS_SUDO=drop takes it out."
fi
install -d -m 755 /usr/local/sbin
cat > /usr/local/sbin/wizard-machine-access-ctl.new <<EOF
#!/bin/bash
# wizard-machine-access-ctl: the only thing wizard-machine-access may run with sudo. Runs a fixed set of wam verbs as $APPS.
# Never a shell, never wam flags from the caller, app ids checked against a strict pattern.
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
install -o root -g root -m 755 /usr/local/sbin/wizard-machine-access-ctl.new /usr/local/sbin/wizard-machine-access-ctl
rm -f /usr/local/sbin/wizard-machine-access-ctl.new
printf '%s ALL=(root) NOPASSWD: /usr/local/sbin/wizard-machine-access-ctl\n' "$MACHINE" > /etc/sudoers.d/91-wizard-machine-access.new
chmod 440 /etc/sudoers.d/91-wizard-machine-access.new
visudo -cqf /etc/sudoers.d/91-wizard-machine-access.new && mv -f /etc/sudoers.d/91-wizard-machine-access.new /etc/sudoers.d/91-wizard-machine-access
visudo -cq

step "5. Hermes home -> /home/$APPACC/.hermes (0700, uid $PUID); app path becomes a symlink; engine runs as $PUID"
PH=/home/$APPACC/.hermes
# cut off between the move and the link: the home is already in $PH; an empty folder in its old place is not the home
if [ -f "$BK/agent-home-moved" ] && [ -d "$PH" ] && [ ! -L "$HAPP/data" ] && [ -d "$HAPP/data" ]; then
  rmdir "$HAPP/data" || { echo "two agent homes, $PH and $HAPP/data: nothing was moved or deleted" >&2; exit 1; }
fi
if [ -d "$HAPP/data" ] && [ ! -L "$HAPP/data" ]; then
  [ -e "$PH" ] && mv "$PH" "$PH.empty-$(date +%s)"
  touch "$BK/agent-home-moved"; sync -f "$BK"   # from here on rollback.sh looks for the agent's home in $PH as well
  mv "$HAPP/data" "$PH"
  ln -s "$PH" "$HAPP/data"
fi
[ -L "$HAPP/data" ] || ln -s "$PH" "$HAPP/data"
chown -R "$PUID:$PGID" "$PH"; chmod 700 "$PH"
# wam (as the apps uid) still reads/edits config.yaml from the host and through `docker exec -u 1000:1000`
# (wam/agent_link.py, doctor). wizard-apps holds Docker, so it is root-equivalent anyway: an ACL for it hides nothing
# that matters, and "other" (wizard-no-app-access, wizard-machine-access) stays at 0.
command -v setfacl >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -y -qq acl >/dev/null
setfacl -R -m "u:$AUID:rwX" -m "d:u:$AUID:rwX" -m "d:u:$PUID:rwX" "$PH"
setfacl -m "u:$AUID:x" "/home/$APPACC"   # traverse only, to reach .hermes through the app-data symlink
chmod o-rwx "$PH"
# HERMES_UID/GID in the engine's environment (the release compose says 1000). Text edit: the file has !override
# tags that a plain YAML loader refuses, and wam keeps the parts of this file it did not write.
python3 - "$OVR" "$PUID" "$PGID" <<'PY'
import os, re, sys
p, uid, gid = sys.argv[1:]
lines = open(p).read().split("\n")
out, in_eng, in_env, done = [], False, False, False
for i, l in enumerate(lines):
    if re.match(r"^  [A-Za-z0-9_-]+:\s*$", l):
        in_eng = l.strip() == "hermes-agent-engine:"; in_env = False
    elif re.match(r"^\S", l):
        in_eng = in_env = False
    if in_eng and re.match(r"^      HERMES_[UG]ID:", l):
        continue    # written below; also the ones an earlier, cut off run wrote (a key twice and Docker refuses the file)
    out.append(l)
    if in_eng and l == "    environment:" and not done:
        out += [f'      HERMES_UID: "{uid}"', f'      HERMES_GID: "{gid}"']; done = True
if not done:
    sys.exit("no environment: block under hermes-agent-engine in " + p)
st, tmp = os.stat(p), p + ".four-users-tmp"
with open(tmp, "w") as f:                            # whole or not at all, also when the power goes
    f.write("\n".join(out)); f.flush(); os.fsync(f.fileno())
os.chown(tmp, st.st_uid, st.st_gid); os.chmod(tmp, st.st_mode & 0o7777)
os.replace(tmp, p)
print("override: HERMES_UID/GID =", uid, gid)
PY

step "5b. Files shares the app-access agent's engine mounts (Inbox, Imported rw; Downloads ro): ACL for uid $PUID"
M=$RT/media
for d in Inbox Imported; do [ -d "$M/$d" ] && setfacl -R -m "u:$PUID:rwX" -m "d:u:$PUID:rwX" -m "d:u:$AUID:rwX" "$M/$d"; done
[ -d "$M/Downloads" ] && setfacl -R -m "u:$PUID:rX" -m "d:u:$PUID:rX" "$M/Downloads"

step "6. no-app-access + machine-access Hermes homes (0700, skeleton only: no model sign-in here)"
for u in $NOAPP $MACHINE; do
  h=/home/$u/.hermes
  install -d -o "$u" -g "$u" -m 700 "$h"
  [ -f "$h/config.yaml" ] || { printf '# %s Hermes home (rehearsal skeleton). MCP servers: only apps the owner allows.\nmcp_servers: {}\n' "$u" > "$h/config.yaml"; chown "$u:$u" "$h/config.yaml"; chmod 600 "$h/config.yaml"; }
done

step "7. per-user egress firewall (nft meta skuid), persisted as wizard-users-firewall.service"
install -d -m 755 "$CONF"
if [ ! -f "$CONF/policy" ]; then
  cat > "$CONF/policy" <<'EOF'
# Which local TCP ports each agent's host processes may open (space separated). Everything else on this host
# (any local address) and every private/Tailscale/container address is refused. Internet stays open.
# APP_ACCESS_PORTS=auto: every app MCP port in wizard-apps' ~/.wizard-os/apps.json (as `wam apps` writes it).
APP_ACCESS_PORTS=auto
# No app access: only the apps the owner allows (rehearsal: Transcriber only).
NO_APP_ACCESS_PORTS="8791"
# Machine access works through sudo wizard-machine-access-ctl (runs as wizard-apps); its own processes reach no app.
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
d=json.load(open(sys.argv[1])); a=d.get("apps",d); a=a.values() if isinstance(a,dict) else a
print(" ".join(sorted({m.group(1) for v in a if isinstance(v,dict) and isinstance(v.get("mcp"),dict)
  for m in [re.search(r"127\.0\.0\.1:(\d+)/", str(v["mcp"].get("url","")))] if m})))' $AHOME/.wizard-os/apps.json)
fi
set_of() { local s; s=\$(echo \$* | tr ' ' ','); [ -n "\$s" ] && echo "elements = { \$s }" || true; }
chain() {  # chain name ports-set-name
  cat <<CH
  chain \$1 {
    # anything for this host itself (any of its addresses) leaves through lo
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
    meta skuid $(id -u $NOAPP) jump no_app_access
    meta skuid $(id -u $MACHINE) jump machine_access
    meta skuid $(id -u $APPACC) jump app_access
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
systemctl --no-pager -n0 status wizard-users-firewall.service | sed -n 1,3p

step "8. Docker and the apps owner's user manager back up"
systemctl start docker.socket docker.service
systemctl start "user@$AUID.service"
for _ in $(seq 1 60); do [ -S "/run/user/$AUID/bus" ] && break; sleep 1; done
for _ in $(seq 1 120); do
  [ "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8480/ || true)" != 000 ] && break; sleep 2
done
[ "${RENAMED:-0}" = 1 ] && echo "Runtipi answers again: $(date +%T)"

step "9. start the Hermes app under the new uid"
if ! docker ps --format '{{.Names}}' | grep -q '^hermes-agent_wizardapps-hermes-agent-engine-1$'; then
  # Docker can be back before wam has recreated the app's own network (stop removed it): reconcile first,
  # else start fails with "network wizard-app-hermes-agent declared as external, but could not be found".
  # It also answers 1 for a problem of any other app: said here, and not a reason to undo everything. What this app
  # needs is checked by its start, which does stop the migration.
  rec=$(as_apps wam network reconcile 2>&1) || { echo "note: wam network reconcile reports a problem:"; echo "$rec" | sed -n '/"errors": \[/,/\]/p' | cut -c1-300; }
  as_apps wam app start "hermes-agent:$STORE"
fi
for _ in $(seq 1 60); do
  docker exec hermes-agent_wizardapps-hermes-agent-engine-1 id -u hermes 2>/dev/null | grep -qx "$PUID" && break; sleep 2
done
docker exec hermes-agent_wizardapps-hermes-agent-engine-1 id -u hermes 2>/dev/null | grep -qx "$PUID" ||
  { echo "the agent did not come up as $APPACC ($PUID)" >&2; exit 1; }
echo "engine hermes uid: $(docker exec hermes-agent_wizardapps-hermes-agent-engine-1 id -u hermes 2>/dev/null || echo '?')"
echo "downtime ends (all containers started): $(date +%T)"

step "10. shared root half (four-users-root.sh finish): /proc hidepid, Tailscale socket, helper, same accounts/firewall"
# The same script get.sh runs on new boxes; idempotent. Its copy next to this script (from the fork).
FUR=${FOUR_USERS_ROOT:-$(dirname "$0")/../four-users-root.sh}
if [ -f "$FUR" ]; then bash "$FUR" finish "$APPS"; else echo "note: $FUR missing; /proc and Tailscale left as they are" >&2; fi
touch "$STATE/complete"
printf '\nmigrate.sh done in %ss\n' "$(( $(date +%s) - T0 ))"
