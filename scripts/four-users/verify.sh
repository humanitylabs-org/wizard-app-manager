#!/usr/bin/env bash
# verify.sh: prove the four-user layout on the box with real commands, run as each user. Root runs it; it changes
# nothing. Prints PASS/FAIL lines plus the command's own output excerpt; exit code = number of FAILs.
set -uo pipefail
[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 2; }
APPS=wizard-apps APPACC=wizard-app-access NOAPP=wizard-no-app-access MACHINE=wizard-machine-access
AHOME=$(getent passwd $APPS | cut -d: -f6); AUID=$(id -u $APPS)
RT=$AHOME/runtipi
FAIL=0
as() { local u=$1; shift; runuser -u "$u" -- env -i HOME="$(getent passwd "$u" | cut -d: -f6)" USER="$u" \
  PATH=/usr/local/sbin:/usr/local/bin:/usr/bin:/bin bash -c "$*" 2>&1; }
# expect <ok|fail> <user> <label> <command>: ok = command must succeed, fail = must be refused
expect() {
  local want=$1 u=$2 label=$3 cmd=$4 out rc
  out=$(as "$u" "$cmd"); rc=$?
  if { [ "$want" = ok ] && [ $rc -eq 0 ]; } || { [ "$want" = fail ] && [ $rc -ne 0 ]; }; then r=PASS; else r=FAIL; FAIL=$((FAIL+1)); fi
  printf '%s  %-14s %-52s rc=%s | %s\n' "$r" "$u" "$label" "$rc" "$(echo "$out" | tr '\n' ' ' | cut -c1-110)"
}
port() { curl -s -o /dev/null -m 4 -w '%{http_code}' "http://127.0.0.1:$1/" ; }
# One app tool (MCP) port to test with: Messenger's when it is installed, else the first app port the app-access account
# may open that no-app-access may not. Never a port nothing listens on: a refusal there would prove nothing.
nftset() { nft list set inet wizard_users "$1" 2>/dev/null | tr -cs '0-9' '\n' | grep -E '^[0-9]{4,5}$'; }
TPORT= TNAME=
for p in 9245 $(nftset app_access_ports); do
  nftset no_app_access_ports | grep -qx "$p" && continue
  TNAME=$(docker ps --format '{{.Names}} {{.Ports}}' | grep "127.0.0.1:$p->" | awk '{print $1}' | head -1)
  [ -n "$TNAME" ] && { TPORT=$p; break; }
done
[ -n "$TPORT" ] || { echo "FAIL  no running app tool port to test the firewall with"; FAIL=$((FAIL+1)); TPORT=9245; }
TIN=$(docker ps --filter "name=^$TNAME\$" --format '{{.Ports}}' | grep -o "127.0.0.1:$TPORT->[0-9]*" | sed 's/.*>//')
TIP=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' "$TNAME" | awk '{print $1}')
echo "testing the firewall with $TNAME: 127.0.0.1:$TPORT, container $TIP:$TIN"
curl -sS -m 4 -o /dev/null "http://127.0.0.1:$TPORT/" && curl -sS -m 4 -o /dev/null "http://$TIP:$TIN/" \
  && echo "PASS  root reaches both (so a refusal below is the wall)" || { echo "FAIL  root cannot reach the test port"; FAIL=$((FAIL+1)); }

echo "== accounts"
for u in $APPS $APPACC $NOAPP $MACHINE; do printf '%-15s %s  home=%s\n' "$u" "$(id "$u")" "$(stat -c '%a %U' "$(getent passwd "$u" | cut -d: -f6)")"; done
echo "sudoers.d: $(ls /etc/sudoers.d | tr '\n' ' ')"
grep -rh NOPASSWD /etc/sudoers.d | sed 's/^/  rule: /' | cut -c1-160
# Every sudo rule each account has, as sudo itself resolves them: also through a group (sudo, wheel) and also the ones
# that ask for a password. `sudo -n true` below cannot see those.
sudo_only() {  # sudo_only <user> <extended regex of the whole allowed rule, or - for none>
  local all bad; all=$(LC_ALL=C sudo -l -U "$1" 2>&1)
  echo "$all" | grep -qE 'may run the following|is not allowed to run sudo' || { echo "FAIL  sudo does not say what $1 may run: $(echo "$all" | head -1)"; FAIL=$((FAIL+1)); return; }
  bad=$(echo "$all" | grep -E '^ +\(' | sed 's/^ *//' | { [ "$2" = - ] && cat || grep -vxE "$2"; } | tr '\n' ';')
  if [ -z "$bad" ]; then echo "PASS  $1 has no sudo rule beyond what the layout gives it"
  else echo "FAIL  $1 may also run with sudo: $bad (groups: $(id -nG "$1"))"; FAIL=$((FAIL+1)); fi
}
OSP='/usr/local/libexec/wizard-os/os-patch( [^,]*)?'
sudo_only $APPS "\(root\) NOPASSWD: $OSP(, $OSP)*"
sudo_only $MACHINE '\(root\) NOPASSWD: /usr/local/sbin/wizard-machine-access-ctl'
sudo_only $APPACC -; sudo_only $NOAPP -
po=,$(findmnt -no OPTIONS /proc),; miss=
for o in nosuid nodev noexec hidepid=invisible; do case "$po" in *,$o,*) ;; *) miss="$miss $o" ;; esac; done
[ -z "$miss" ] && echo "PASS  /proc is mounted hidden and with its usual protections" || { echo "FAIL  /proc is mounted without:$miss"; FAIL=$((FAIL+1)); }
for u in $APPACC $NOAPP $MACHINE; do   # groups that are as good as root, or that read system files
  g=$(id -nG "$u" | tr ' ' '\n' | grep -xE 'root|sudo|wheel|admin|docker|disk|shadow|adm|systemd-journal|lxd|incus|incus-admin|libvirt|wizard-proc|wizard-tailscale' | tr '\n' ' ')
  [ -z "$g" ] && echo "PASS  $u is in no powerful group" || { echo "FAIL  $u is in: $g"; FAIL=$((FAIL+1)); }
done

echo; echo "== wizard-no-app-access: no docker, no sudo, no app data, no other homes, only allowed ports"
expect fail $NOAPP "docker ps"                                   "docker ps"
expect fail $NOAPP "docker socket directly"                       "curl -s --unix-socket /var/run/docker.sock http://x/containers/json"
expect fail $NOAPP "sudo -n true"                                 "sudo -n true"
expect fail $NOAPP "list app data (runtipi/app-data)"            "ls $RT/app-data/wizardapps"
expect fail $NOAPP "read Messenger keyring dir"                   "ls $RT/app-data/wizardapps/messenger/data/keyrings"
expect fail $NOAPP "read wam api-token"                           "cat $AHOME/.wizard-os/api-token"
expect fail $NOAPP "read the app-access Hermes home"               "ls /home/$APPACC/.hermes"
expect fail $NOAPP "read the machine-access home"                              "ls /home/$MACHINE"
expect fail $NOAPP "app tool port $TPORT (not allowed)"           "curl -sS -m 4 -o /dev/null http://127.0.0.1:$TPORT/"
expect fail $NOAPP "app container IP $TIP:$TIN"          "curl -sS -m 4 -o /dev/null http://$TIP:$TIN/"
expect fail $NOAPP "Runtipi 8480"                                 "curl -sS -m 4 -o /dev/null http://127.0.0.1:8480/"
expect fail $NOAPP "wam API 7790"                                 "curl -sS -m 4 -o /dev/null http://127.0.0.1:7790/"
expect fail $NOAPP "Hermes dashboard 9119"                        "curl -sS -m 4 -o /dev/null http://127.0.0.1:9119/"
expect fail $NOAPP "Agent Service 8797"                           "curl -sS -m 4 -o /dev/null http://127.0.0.1:8797/"
OWN_IP=$(hostname -I 2>/dev/null | awk '{print $1}')
expect fail $NOAPP "same port via the box's own address $OWN_IP"  "curl -sS -m 4 -o /dev/null http://${OWN_IP:-127.0.0.2}:$TPORT/"
expect fail $NOAPP "IPv6 loopback ::1:$TPORT"                       "curl -sS -m 4 -o /dev/null http://[::1]:$TPORT/"
expect ok   $NOAPP "Transcriber 8791 (owner allowed)"            "curl -sS -m 4 -o /dev/null -w %{http_code} http://127.0.0.1:8791/"
expect ok   $NOAPP "internet (https://deb.debian.org)"          "curl -sS -m 8 -o /dev/null -w %{http_code} https://deb.debian.org/"
expect ok   $NOAPP "own Hermes home 0700"                         "stat -c '%a %U' ~/.hermes"

echo; echo "== wizard-machine-access: only the allowlisted wrapper"
expect ok   $MACHINE "sudo -n -l lists only the wrapper"            "sudo -n -l | grep -A3 'may run' ; sudo -n -l | grep -c NOPASSWD | grep -qx 1"
expect ok   $MACHINE "sudo wizard-machine-access-ctl apps"                   "sudo -n /usr/local/sbin/wizard-machine-access-ctl apps | tail -3"
expect ok   $MACHINE "sudo wizard-machine-access-ctl restart transcriber"    "sudo -n /usr/local/sbin/wizard-machine-access-ctl restart transcriber:wizardapps | grep -o '\"status\": \"[a-z]*\"'"
expect fail $MACHINE "wrapper refuses injection 'x;id'"             "sudo -n /usr/local/sbin/wizard-machine-access-ctl stop 'x;id'"
expect fail $MACHINE "wrapper refuses unknown verb (uninstall)"     "sudo -n /usr/local/sbin/wizard-machine-access-ctl uninstall files"
expect fail $MACHINE "wrapper refuses extra args"                   "sudo -n /usr/local/sbin/wizard-machine-access-ctl install files --allow-host-access"
expect fail $MACHINE "sudo -n bash"                                 "sudo -n bash -c id"
expect fail $MACHINE "sudo -n -u wizard-apps id"                    "sudo -n -u $APPS id"
expect fail $MACHINE "sudo -n wam directly"                         "sudo -n $AHOME/.local/bin/wam apps"
expect fail $MACHINE "docker ps"                                    "docker ps"
expect fail $MACHINE "list app data"                                "ls $RT/app-data/wizardapps"
expect fail $MACHINE "read the app-access Hermes home"               "ls /home/$APPACC/.hermes"
expect fail $MACHINE "app tool port $TPORT"                          "curl -sS -m 4 -o /dev/null http://127.0.0.1:$TPORT/"

echo; echo "== wizard-app-access (host user; Hermes itself runs in the app container as this uid)"
expect fail $APPACC "docker ps"                                     "docker ps"
expect fail $APPACC "sudo -n true"                                  "sudo -n true"
expect fail $APPACC "list app data"                                 "ls $RT/app-data/wizardapps"
expect fail $APPACC "read the no-app-access home"                               "ls /home/$NOAPP"
expect ok   $APPACC "own Hermes home (config.yaml)"                 "stat -c '%a %U %n' ~/.hermes ~/.hermes/config.yaml"
expect ok   $APPACC "app tool port $TPORT (allowed)"   "curl -sS -m 4 -o /dev/null -w %{http_code} http://127.0.0.1:$TPORT/"
expect fail $APPACC "Runtipi 8480 (not an app MCP port)"           "curl -sS -m 4 -o /dev/null http://127.0.0.1:8480/"
expect fail $APPACC "wam API 7790"                                  "curl -sS -m 4 -o /dev/null http://127.0.0.1:7790/"
E=hermes-agent_wizardapps-hermes-agent-engine-1
printf 'INFO  Hermes engine: %s | gateway procs as hermes: %s\n' "$(docker exec $E id hermes 2>&1)" \
  "$(docker exec $E sh -c 'ps -eo user,args | grep -c "^hermes .*gateway"' 2>&1)"
w=$(docker exec -u hermes $E sh -c 'touch /opt/wizard-files/Inbox/.w && rm /opt/wizard-files/Inbox/.w && echo yes' 2>&1 | tail -1)
[ "$w" = yes ] && echo "PASS  Hermes engine (uid $(docker exec -u hermes $E id -u)) writes Files Inbox" || { echo "FAIL  Hermes engine cannot write Files Inbox: $w"; FAIL=$((FAIL+1)); }
# wam/agent_link.py EDIT, as the agent's uid (wam agent-user; was a hard-coded 1000): read config.yaml, mkstemp in
# HERMES_HOME, os.replace. Same steps on a scratch name.
PUID=$(id -u $APPACC)
AU=$(runuser -u $APPS -- env -i HOME="$AHOME" PATH="$AHOME/.local/bin:/usr/bin:/bin" wam agent-user 2>/dev/null | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["uid"], d["configured"])' 2>/dev/null)
[ "$AU" = "$PUID True" ] && echo "PASS  wam agent-user: the agent runs as uid $PUID (a setting from /etc/wizard-users/layout, not a hand edit)" || { echo "FAIL  wam agent-user says '$AU', want '$PUID True'"; FAIL=$((FAIL+1)); }
[ "$(docker exec $E id -u hermes 2>/dev/null)" = "$PUID" ] && echo "PASS  Hermes engine user hermes = uid $PUID" || { echo "FAIL  Hermes engine uid is not $PUID"; FAIL=$((FAIL+1)); }
OV=$RT/user-config/wizardapps/hermes-agent/docker-compose.yml
grep -q '^x-wizard-agent-user:' "$OV" && echo "PASS  HERMES_UID is wam's own marked block (x-wizard-agent-user) in the Hermes override" || { echo "FAIL  no x-wizard-agent-user block in $OV"; FAIL=$((FAIL+1)); }
w=$(docker exec -u "$PUID:$(id -g $APPACC)" $E sh -c 'cat /opt/data/config.yaml >/dev/null && t=$(mktemp /opt/data/.verify.XXXXXX) && mv "$t" /opt/data/.verify-probe && rm /opt/data/.verify-probe && echo yes' 2>&1)
[ "$w" = yes ] && echo "PASS  wam's docker exec -u $PUID can read config.yaml and atomically replace files in the Hermes home" || { echo "FAIL  uid $PUID cannot do wam's config edit: $w"; FAIL=$((FAIL+1)); }

echo; echo "== the private parent folders are the wall (Runtipi opens app data to everyone: a+rwx on every install/update/start)"
# App data is 0777 by design, wizard-requests included, so what keeps the agents out is the apps home (0700) above it.
closed() {  # closed <dir>: nothing for group/others, and no ACL entry for anyone but the apps account
  local m x; m=$(stat -c %a "$1"); x=$(getfacl -cpn "$1" 2>/dev/null | grep -E '^(user|group):[0-9]+:' | grep -v "^user:$AUID:" | tr '\n' ' ')
  if [ -z "$x" ] && getfacl -cp "$1" 2>/dev/null | grep -qx 'other::---' && getfacl -cp "$1" | grep -qx 'group::---'; then echo "PASS  $1 is closed to everyone else ($m)"
  else echo "FAIL  $1 is open: mode $m $x"; FAIL=$((FAIL+1)); fi
}
closed "$AHOME"; closed "/home/$APPACC"
ow=$(find "$RT/app-data" -perm -0002 ! -type l 2>/dev/null | wc -l); rq=$(find "$RT/app-data" -maxdepth 3 -name wizard-requests -perm -0777 | wc -l)
echo "INFO  app-data holds $ow world-writable entries ($rq of them wizard-requests folders)"
probe=$(find "$RT/app-data" -type f -perm -0006 2>/dev/null | head -1)
if [ -n "$probe" ]; then
  for u in $APPACC $NOAPP $MACHINE; do
    expect fail $u "read a 0666 app-data file by its full path"     "head -c1 '$probe'"
    expect fail $u "write beside it (open for append)"              ": >> '$probe'"
  done
fi
[ "$(stat -c %a "$(readlink -f "$RT/app-data/wizardapps/hermes-agent/data")" | tail -c 2)" = 0 ] \
  && echo "PASS  the agent home behind the app-data link gives others nothing" || { echo "FAIL  the agent home is open to others"; FAIL=$((FAIL+1)); }
PU=$(id -u $APPACC)
for u in $NOAPP $MACHINE $APPACC; do   # the whole disk, not only the known paths
  who="-uid $AUID -o -uid $PU"; [ "$u" = $APPACC ] && who="-uid $AUID"
  expect fail $u "any file of the other accounts it can open" \
    "find / \\( -path /proc -o -path /sys \\) -prune -o \\( $who \\) ! -type l \\( -readable -o -writable \\) -print 2>/dev/null | grep -m5 ."
done

echo; echo "== process and tailnet privacy (gap 6)"
echo "INFO  /proc: $(findmnt -no OPTIONS /proc)"
expect fail $NOAPP "sees no other user's processes (ps)"           "ps -eo user= | grep -vx $NOAPP | sort -u | grep ."
expect fail $NOAPP "read root's cmdline (/proc/1/cmdline)"         "cat /proc/1/cmdline"
expect fail $NOAPP "read the apps account's processes"             "pgrep -u $APPS -a | grep ."
expect fail $APPACC  "sees no other user's processes (ps)"           "ps -eo user= | grep -vx $APPACC | sort -u | grep ."
expect fail $MACHINE "sees no other user's processes (ps)"           "ps -eo user= | grep -vx $MACHINE | sort -u | grep ."
expect ok   $APPS  "apps account still sees all processes (wizard-proc gid)" "ps -eo user= | sort -u | grep -qx root"
if command -v tailscale >/dev/null; then
  echo "INFO  tailscaled socket: $(stat -c '%a %U:%G' /run/tailscale/tailscaled.sock)"
  expect fail $NOAPP "tailscale status (LocalAPI socket)"            "tailscale status --json"
  expect fail $APPACC  "tailscale status (LocalAPI socket)"            "tailscale status --json"
  expect fail $MACHINE "tailscale status (LocalAPI socket)"            "tailscale status --json"
  expect ok   $APPS  "tailscale status (operator)"                   "tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)[\"BackendState\"])'"
  op=$(tailscale debug prefs | python3 -c 'import json,sys; print(json.load(sys.stdin).get("OperatorUser") or "")')
  [ "$op" = "$APPS" ] && echo "PASS  Tailscale operator is $APPS" || { echo "FAIL  Tailscale operator is '$op'"; FAIL=$((FAIL+1)); }
fi

echo; echo "== no sudo needed by wam (gap 3): wam's own root-needing paths as $APPS"
expect fail $APPS  "has no general sudo"                           "sudo -n true"
expect ok   $APPS  "wam agent-link (docker exec as the agent uid)" "cd ~ && XDG_RUNTIME_DIR=/run/user/$AUID ~/.local/bin/wam agent-link --no-restart | grep -q linked"
expect ok   $APPS  "wam maintain status (helper via its own sudoers line)" "cd ~ && ~/.local/bin/wam maintain status --json | python3 -c 'import json,sys; d=json.load(sys.stdin); h=d.get(\"helper\"); print(h); sys.exit(h != \"ready\")'"

echo; echo "== wizard-apps"
expect ok   $APPS "docker ps"                                     "docker ps -q | wc -l"
expect fail $APPS "sudo -n true (NOPASSWD:ALL gone)"              "sudo -n true"
expect ok   $APPS "sudo -n -l = os-patch allowlist only"          "sudo -n -l | grep -c os-patch"

echo; echo "== apps answer HTTP (as root, every published 127.0.0.1 port)"
total=$(docker ps -a -q | wc -l); up=$(docker ps -q | wc -l)
inits=$(docker ps -a --format '{{.Names}}|{{.Status}}' | grep -c '|Exited (0)')
bad=$(docker ps -a --format '{{.Names}}|{{.Status}}' | grep -vE '\|(Up|Exited \(0\))' | cut -d'|' -f1 | tr '\n' ' ')
echo "containers: $up running, $inits one-shot init jobs exited 0, $total total"
if [ -n "$bad" ]; then echo "FAIL  not running: $bad"; FAIL=$((FAIL+1)); else echo "PASS  every long-running container is up"; fi
unhealthy=$(docker ps --filter health=unhealthy --format '{{.Names}}' | tr '\n' ' ')
[ -z "$unhealthy" ] && echo "PASS  no unhealthy container" || { echo "FAIL  unhealthy: $unhealthy"; FAIL=$((FAIL+1)); }
for p in $(docker ps --format '{{.Ports}}' | grep -o '127.0.0.1:[0-9]*' | cut -d: -f2 | sort -un); do
  c=$(port "$p"); n=$(docker ps --format '{{.Names}} {{.Ports}}' | grep "127.0.0.1:$p->" | awk '{print $1}' | head -1)
  if [ "$c" != 000 ]; then printf 'PASS  :%-6s %s %s\n' "$p" "$c" "$n"; else printf 'FAIL  :%-6s no answer %s\n' "$p" "$n"; FAIL=$((FAIL+1)); fi
done
echo; echo "== wam doctor (as wizard-apps), FAIL lines only"
runuser -u $APPS -- env -i HOME="$AHOME" USER=$APPS XDG_RUNTIME_DIR=/run/user/$AUID DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$AUID/bus \
  PATH="$AHOME/.local/bin:/usr/bin:/bin" timeout 240 wam doctor > /tmp/doctor.out 2>&1
d=$(grep -E '^(FAIL|WARN)' /tmp/doctor.out | cut -c1-200)
echo "doctor: $(grep -c '^PASS' /tmp/doctor.out) PASS, $(grep -c '^FAIL' /tmp/doctor.out) FAIL, $(grep -c '^WARN' /tmp/doctor.out) WARN"
[ -z "$d" ] || echo "$d"
grep -q '^FAIL' /tmp/doctor.out && FAIL=$((FAIL+1))
# gap 5: the row a hand edit of HERMES_UID turned from PASS into N/A ("1 app override(s) written by hand")
h=$(grep 'No hand-written app overrides' /tmp/doctor.out | cut -c1-140)
case "$h" in PASS*) echo "PASS  doctor row kept: $h" ;; *) echo "FAIL  doctor row: ${h:-missing}"; FAIL=$((FAIL+1)) ;; esac
echo; echo "verify.sh: $FAIL failure(s)"
exit $FAIL
