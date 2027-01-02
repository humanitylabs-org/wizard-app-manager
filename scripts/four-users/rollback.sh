#!/usr/bin/env bash
# rollback.sh: undo migrate.sh on the box (root). Idempotent. Puts back: the owner's old name, NOPASSWD:ALL sudoers
# and the maintenance rule as they were, the Hermes home inside app-data owned by the apps uid, the Hermes override,
# no firewall table, no repair wrapper. The three new accounts are removed (KEEP_USERS=1 keeps them and their homes).
# The faster, exact alternative on the test VM is the qcow2 snapshot `installed-stock`.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 2; }
APPS=wizard-apps APPACC=wizard-app-access NOAPP=wizard-no-app-access MACHINE=wizard-machine-access STORE=wizardapps
BK=${WIZARD_USERS_BACKUP:-/var/lib/wizard-users/backup}
[ -f "$BK/done" ] || { echo "no backup at $BK: migrate.sh never ran here" >&2; exit 2; }
# The account migrate.sh renamed (OLD_USER there, not always `wizard`): its own record says which one.
read -r OLD _ < "$BK/owner.txt" || true
[[ "${OLD:-}" =~ ^[a-z_][a-z0-9_-]*$ ]] && [ "$OLD" != "$APPS" ] || { echo "$BK/owner.txt does not name the account to go back to; nothing changed" >&2; exit 2; }
T0=$(date +%s); step() { printf '\n[%3ss] == %s\n' "$(( $(date +%s) - T0 ))" "$*"; }
if id "$APPS" >/dev/null 2>&1; then CUR=$APPS; else CUR=$OLD; fi
AUID=$(id -u "$CUR"); AHOME=$(getent passwd "$CUR" | cut -d: -f6)
# This stops every process of the owner account. Started from inside its own session or one of its services (a nightly
# timer, `sudo` in its SSH login), it would end itself half way.
if [ "$CUR" = "$APPS" ] && grep -q "/user-$AUID\.slice/" "${SELF_CGROUP:-/proc/self/cgroup}"; then
  echo "start this outside $CUR's own session, so that it survives: systemd-run --collect --pipe --wait bash $(realpath "$0")" >&2; exit 2
fi
AGENT_UIDS=$(for u in $APPACC $NOAPP $MACHINE; do id -u "$u" 2>/dev/null || true; done)
RT=$AHOME/runtipi HAPP=$RT/app-data/$STORE/hermes-agent OVR=$RT/user-config/$STORE/hermes-agent/docker-compose.yml
as_apps() { local u; u=$(id -un "$AUID"); runuser -u "$u" -- env -i HOME="$AHOME" USER="$u" LOGNAME="$u" \
  XDG_RUNTIME_DIR="/run/user/$AUID" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$AUID/bus" \
  PATH="$AHOME/.local/bin:/usr/local/bin:/usr/bin:/bin" "$@"; }

# Runtipi can lose a stop (seen once: 300 s of waiting, app still up). The agent's home must not move under a running
# agent: after 120 s its containers are stopped directly, and if one is still there nothing goes on.
stop_agent() {
  as_apps timeout 120 wam app stop "hermes-agent:$STORE" && ! agent_up && return 0
  echo "note: the app's own stop did not finish; stopping its containers directly"
  docker ps -q --filter "name=^hermes-agent_$STORE-" | xargs -r docker stop -t 60 >/dev/null || true
  ! agent_up || { echo "the agent does not stop; its home was not moved" >&2; return 1; }
}
agent_up() { docker ps --format '{{.Names}}' | grep -q "^hermes-agent_$STORE-"; }

step "1. stop the Hermes app"
if agent_up; then stop_agent; fi   # Docker down (a migration cut off half way): nothing runs, nothing to stop

step "2. Hermes home back into app-data, owned by uid $AUID; override restored"
PH=/home/$APPACC/.hermes
if [ -L "$HAPP/data" ]; then
  PH=$(readlink "$HAPP/data"); touch "$BK/agent-home-moved"; rm "$HAPP/data"; mv "$PH" "$HAPP/data"
elif [ -f "$BK/agent-home-moved" ] && [ -d "$PH" ]; then
  # cut off between the move and the link (either direction). An empty folder in the old place is not the home.
  [ ! -e "$HAPP/data" ] || rmdir "$HAPP/data" ||
    { echo "two agent homes, $PH and $HAPP/data: nothing was moved or deleted" >&2; exit 1; }
  mv "$PH" "$HAPP/data"
fi
[ -d "$HAPP/data" ] || { echo "the agent's home is neither in $HAPP/data nor in $PH; nothing was deleted" >&2; exit 1; }
setfacl -bR "$HAPP/data" 2>/dev/null || true
# what the agent saved there while it had its own account goes to the owner: that account is about to be removed
for d in Inbox Imported Downloads; do
  [ -d "$RT/media/$d" ] || continue
  setfacl -bR "$RT/media/$d" 2>/dev/null || true
  for i in $AGENT_UIDS; do find "$RT/media/$d" -uid "$i" -exec chown -h "$AUID:$AUID" {} +; done
done
chown -R "$AUID:$AUID" "$HAPP/data"; chmod 777 "$HAPP/data"
[ -f "$BK/hermes-override.yml" ] && install -o "$AUID" -g "$AUID" -m 644 "$BK/hermes-override.yml" "$OVR"

step "3. firewall table, unit and repair wrapper removed"
systemctl disable --now wizard-users-firewall.service 2>/dev/null || true
nft delete table inet wizard_users 2>/dev/null || true
rm -f /etc/systemd/system/wizard-users-firewall.service /usr/local/sbin/wizard-users-firewall \
      /usr/local/sbin/wizard-machine-access-ctl /etc/sudoers.d/91-wizard-machine-access
rm -rf /etc/wizard-users
# four-users-root.sh: /proc hidepid, the Tailscale socket drop-in and their groups
sed -i -E '/^proc\s+\/proc\s+proc\s+\S*hidepid=invisible/d' /etc/fstab
PO=rw,nosuid,nodev,noexec,relatime,hidepid=off,gid=0
if [ -s "$BK/fstab-proc" ]; then   # the box had a line of its own
  grep -qxFf "$BK/fstab-proc" /etc/fstab || cat "$BK/fstab-proc" >> /etc/fstab
  PO=$PO,$(awk 'NR==1{print $4}' "$BK/fstab-proc")
fi
mount -o "remount,$PO" /proc || echo "note: /proc gets its old options at the next restart" >&2
rm -f /etc/systemd/system/tailscaled.service.d/50-wizard-users.conf
rmdir /etc/systemd/system/tailscaled.service.d 2>/dev/null || true
[ -S /run/tailscale/tailscaled.sock ] && chgrp root /run/tailscale/tailscaled.sock && chmod 0666 /run/tailscale/tailscaled.sock
groupdel wizard-proc 2>/dev/null || true; groupdel wizard-tailscale 2>/dev/null || true
systemctl daemon-reload

step "4. rename $APPS -> $OLD (Docker and the user manager stop for it)"
if [ "$CUR" = "$APPS" ]; then
  systemctl stop docker.socket docker.service
  systemctl stop "user@$AUID.service" || true
  pkill -u "$AUID" || true; sleep 2; pkill -9 -u "$AUID" || true
  usermod -l "$OLD" "$APPS"
fi
# on their own: this script or migrate.sh can have been cut off right after the user's own rename
if getent group "$APPS" >/dev/null && ! getent group "$OLD" >/dev/null; then groupmod -n "$OLD" "$APPS"; fi
rm -f "/var/lib/systemd/linger/$APPS"
if grep -qx "$OLD" "$BK/linger.txt" 2>/dev/null; then touch "/var/lib/systemd/linger/$OLD"; fi

step "5. sudoers as they were"
rm -f /etc/sudoers.d/90-wizard-* /etc/sudoers.d/wizard-os-maintenance
cp -a "$BK/sudoers.d/." /etc/sudoers.d/
visudo -cq
if [ -f "$BK/admin-groups" ]; then   # APPS_SUDO=drop took the account out of these
  while read -r g; do usermod -aG "$g" "$OLD"; done < "$BK/admin-groups"
fi
[ -s "$BK/home-mode" ] && chmod "$(cat "$BK/home-mode")" "$AHOME"
# Tailscale knows its operator by name (migrate.sh changed it with the rename)
if command -v tailscale >/dev/null && [ "$(tailscale debug prefs 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin).get("OperatorUser") or "")' 2>/dev/null)" = "$APPS" ]; then
  tailscale set --operator="$OLD" && echo "tailscale operator: $APPS -> $OLD" || true
fi

step "6. new accounts"
if [ "${KEEP_USERS:-0}" != 1 ]; then
  for u in $APPACC $NOAPP $MACHINE; do id "$u" >/dev/null 2>&1 && { pkill -9 -u "$u" || true; userdel -r "$u" 2>/dev/null || userdel "$u"; }; done
fi

step "7. Docker, the user manager and Hermes back"
systemctl start docker.socket docker.service
systemctl start "user@$AUID.service"
for _ in $(seq 1 60); do [ -S "/run/user/$AUID/bus" ] && break; sleep 1; done
for _ in $(seq 1 120); do [ "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8480/ || true)" != 000 ] && break; sleep 2; done
# the app network the stop removed must exist before the start (same as migrate.sh step 9)
as_apps wam network reconcile >/dev/null || true
as_apps wam app start "hermes-agent:$STORE" || true
for _ in $(seq 1 60); do docker exec hermes-agent_wizardapps-hermes-agent-engine-1 id -u hermes 2>/dev/null | grep -qx "$AUID" && break; sleep 2; done
echo "engine hermes uid: $(docker exec hermes-agent_wizardapps-hermes-agent-engine-1 id -u hermes 2>/dev/null || echo 'not running')"
docker exec hermes-agent_wizardapps-hermes-agent-engine-1 id -u hermes 2>/dev/null | grep -qx "$AUID" ||
  { echo "accounts and files are back, but the agent did not start; its backup is kept in $BK: run this again" >&2; exit 1; }
rm -rf /var/lib/wizard-users
printf '\nrollback.sh done in %ss\n' "$(( $(date +%s) - T0 ))"
