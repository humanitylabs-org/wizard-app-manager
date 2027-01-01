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
RT=$AHOME/runtipi HAPP=$RT/app-data/$STORE/hermes-agent OVR=$RT/user-config/$STORE/hermes-agent/docker-compose.yml
as_apps() { local u; u=$(id -un "$AUID"); runuser -u "$u" -- env -i HOME="$AHOME" USER="$u" LOGNAME="$u" \
  XDG_RUNTIME_DIR="/run/user/$AUID" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$AUID/bus" \
  PATH="$AHOME/.local/bin:/usr/local/bin:/usr/bin:/bin" "$@"; }

step "1. stop the Hermes app"
docker ps --format '{{.Names}}' | grep -q '^hermes-agent_wizardapps-hermes-agent-engine-1$' && as_apps wam app stop "hermes-agent:$STORE" || true

step "2. Hermes home back into app-data, owned by uid $AUID; override restored"
if [ -L "$HAPP/data" ]; then
  src=$(readlink "$HAPP/data"); rm "$HAPP/data"; mv "$src" "$HAPP/data"
fi
setfacl -bR "$HAPP/data" 2>/dev/null || true
for d in Inbox Imported Downloads; do setfacl -bR "$RT/media/$d" 2>/dev/null || true; done
chown -R "$AUID:$AUID" "$HAPP/data"; chmod 777 "$HAPP/data"
[ -f "$BK/hermes-override.yml" ] && install -o "$AUID" -g "$AUID" -m 644 "$BK/hermes-override.yml" "$OVR"

step "3. firewall table, unit and repair wrapper removed"
systemctl disable --now wizard-users-firewall.service 2>/dev/null || true
nft delete table inet wizard_users 2>/dev/null || true
rm -f /etc/systemd/system/wizard-users-firewall.service /usr/local/sbin/wizard-users-firewall \
      /usr/local/sbin/wizard-machine-access-ctl /etc/sudoers.d/91-wizard-machine-access
rm -rf /etc/wizard-users
# four-users-root.sh: /proc hidepid, the Tailscale socket drop-in and their groups
sed -i -E '/^proc\s+\/proc\s+proc\s+defaults,hidepid=invisible/d' /etc/fstab
mount -o remount,hidepid=off /proc 2>/dev/null || true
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
  usermod -l "$OLD" "$APPS"; groupmod -n "$OLD" "$APPS"
  [ -e "/var/lib/systemd/linger/$APPS" ] && mv "/var/lib/systemd/linger/$APPS" "/var/lib/systemd/linger/$OLD"
fi

step "5. sudoers as they were"
rm -f /etc/sudoers.d/90-wizard-* /etc/sudoers.d/wizard-os-maintenance
cp -a "$BK/sudoers.d/." /etc/sudoers.d/
visudo -cq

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
rm -rf /var/lib/wizard-users
printf '\nrollback.sh done in %ss\n' "$(( $(date +%s) - T0 ))"
