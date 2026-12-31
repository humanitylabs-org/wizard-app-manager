"""Execute install.sh only in an allowlisted PATH with fake privileged/provider commands."""
import json
import re
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[1]


def sandbox(tmp_path, docker_access=True, before=None, **extra_env):
    home = tmp_path / "home"
    root = home / "runtipi"
    (root / "user-config").mkdir(parents=True)
    (root / ".env").write_text("NGINX_PORT=8480\n")
    (root / "docker-compose.yml").write_text("services: {}\n")
    (root / "user-config/tipi-compose.yml").write_text(
        "services:\n  runtipi-reverse-proxy:\n    ports: !override\n      - 127.0.0.1:8480:80\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("bash", "sh", "cat", "mkdir", "cp", "chmod", "rm", "date", "dirname", "seq", "grep", "cut", "sed",
                 "mv", "mktemp", "find", "env", "tail", "tr", "xargs"):
        (bin_dir / name).symlink_to(shutil.which(name))
    calls = tmp_path / "calls"

    def tool(name, body):
        target = bin_dir / name
        target.write_text("#!/bin/bash\nset -eu\n" + body)
        target.chmod(0o755)

    tool("id", 'case "${1:-}" in -un) echo sandbox;; *) echo 1000;; esac\n')
    tool("sudo", 'printf "sudo %s\\n" "$*" >> "$CALLS"; export MOCK_SUDO=1; exec "$@"\n')
    tool("docker", '''printf "docker sudo=%s %s\\n" "${MOCK_SUDO:-0}" "$*" >> "$CALLS"
if [ "$1" = info ] && [ "$DOCKER_ACCESS" = 0 ]; then exit 1; fi
if [ "$1" != info ] && [ "$DOCKER_ACCESS" = 0 ] && [ "${MOCK_SUDO:-0}" != 1 ]; then exit 1; fi
if [ "$1" = image ]; then exit 1; fi
# Model Compose's interrupted recreate: both the canonical name and a temporary
# replacement exist. Only service-scoped rm clears them; unrelated apps survive.
case "$*" in
  *"rm --stop --force wizard-release-index")
    [ "${INDEX_REMOVE_RC:-0}" = 0 ] || exit "$INDEX_REMOVE_RC"
    rm -f "$HOME/stale-release-index";;
  *"up -d --force-recreate --wait wizard-release-index")
    if [ -f "$HOME/stale-release-index" ]; then echo 'Conflict: runtipi-wizard-release-index-1' >&2; exit 1; fi;;
esac
case "$*" in *"status = 'running'"*) printf '%s' "${RUNNING_ROWS:-}";; esac
# `docker ps --filter name=^runtipi$`: the base's main container runs unless BASE_DOWN=n says the first n checks fail
if [ "$1" = ps ]; then
  n=$(grep -c "^docker sudo=.* ps " "$CALLS" || true)
  [ "$n" -le "${BASE_DOWN:-0}" ] || echo runtipi
fi
''')
    for name in ("systemctl", "loginctl", "chown"):  # chown: the stand-in id says uid 1000, which the runner isn't
        tool(name, f'printf "{name} %s\\n" "$*" >> "$CALLS"\n')
    # HEALTH=down makes every health check fail (the App Manager never comes up).
    # The Runtipi setup download: write a stand-in setup script (creates the base's .env) to curl's -o target.
    tool("curl", '''printf "curl %s\\n" "$*" >> "$CALLS"
case "$*" in *setup.runtipi.io*)
  # DROP_SETUP=n: the first n downloads lose the connection, like the TLS reset in wizard-app-manager#868.
  if [ "$(grep -c setup.runtipi.io "$CALLS")" -le "${DROP_SETUP:-0}" ]; then
    echo "curl: (35) TLS connect error: error:0A0000F4:SSL routines::unexpected message" >&2; exit 35; fi
  out=""; prev=""; for a in "$@"; do [ "$prev" = -o ] && out="$a"; prev="$a"; done
  if [ -n "${SETUP_RC:-}" ]; then printf '#!/bin/bash\\necho Installing runtipi...\\nexit %s\\n' "$SETUP_RC" > "$out"; exit 0; fi
  printf '#!/bin/bash\\ncp "$CURL_HOME/.curlrc" "$HOME/seen-curlrc"\\nmkdir -p runtipi && echo NGINX_PORT=8480 > runtipi/.env && echo "services: {}" > runtipi/docker-compose.yml\\n' > "$out"
  exit 0;; esac
[ "${HEALTH:-up}" = up ]
''')
    tool("tailscale", '''printf "tailscale %s\\n" "$*" >> "$CALLS"
[ "$1" = status ] && echo '{"BackendState":"Running"}'
''')
    tool("git", "exit 0\n")
    tool("sleep", "exit 0\n")
    # The stand-in `wam`: logs the call; `bootstrap` prints $BOOTSTRAP_OUT (default: every app installed).
    tool("python3", '''if [ "${1:-}" = -m ] && [ "${2:-}" = wam ]; then
  printf "wam %s\\n" "$*" >> "$CALLS"
  if [ "${3:-}" = bootstrap ]; then
    if [ -n "${BOOTSTRAP_OUT:-}" ]; then printf '%s\\n' "$BOOTSTRAP_OUT"; else echo '{"installed": [], "failed": {}}'; fi
    exit "${BOOTSTRAP_RC:-0}"
  fi
  if [ "${3:-} ${4:-}" = "stock-move check" ] && [ -n "${CHECK_RCS:-}" ]; then    # one exit code per call
    n=$(grep -c "stock-move check" "$CALLS"); rc=$(echo "$CHECK_RCS" | cut -d" " -f"$n")
    [ "$rc" = 0 ] || echo "the engine is behind" >&2
    exit "$rc"
  fi
  if [ "${3:-}" = runtipi-base ]; then
    [ -z "${BASE_ERR:-}" ] || { echo "$BASE_ERR" >&2; exit 2; }
    printf '{\n  "upgraded": %s\n}\n' "${BASE_UPGRADED:-false}"
  fi
  if [ "${3:-}" = troubleshooter ]; then exit "${TROUBLESHOOTER_RC:-0}"; fi
  if [ "${3:-}" = recover ]; then
    if [ -n "${RECOVER_OUT:-}" ]; then printf '%s\\n' "$RECOVER_OUT"; else echo '{"started": [], "failed": {}, "core": []}'; fi
  fi
  exit 0
fi
exec "PYEXE" "$@"
'''.replace("PYEXE", sys.executable))
    env = {"PATH": str(bin_dir), "HOME": str(home), "USER": "sandbox", "TMPDIR": str(tmp_path),
           "CALLS": str(calls), "DOCKER_ACCESS": str(int(docker_access)), "RUNTIPI_ROOT": str(root),
           "PYTHONDONTWRITEBYTECODE": "1", **extra_env}
    if before:
        before(home)
    p = subprocess.run(["bash", str(REPO / "install.sh")], env=env, capture_output=True, text=True, timeout=60)
    outcome_file = home / ".wizard-os/install-outcome.json"
    outcome = json.loads(outcome_file.read_text()) if outcome_file.is_file() else None
    return p, home, root, calls, outcome


@pytest.mark.parametrize("docker_access", [True, False])
def test_existing_install_uses_consistent_docker_privileges(tmp_path, docker_access):
    p, home, root, calls, outcome = sandbox(tmp_path, docker_access)
    assert p.returncode == 0, p.stdout + p.stderr
    log = calls.read_text().splitlines()
    docker_calls = [line for line in log if line.startswith("docker ")]
    assert docker_calls[0] == "docker sudo=0 info"
    actual = [line.split(" ", 2)[2] for line in docker_calls[1:]]
    assert actual[0] == ("compose -p runtipi -f docker-compose.yml -f user-config/tipi-compose.yml up -d --no-recreate "
                         "--wait runtipi-db runtipi-queue")
    assert actual[1].startswith("exec runtipi-db psql ") and "status = 'running'" in actual[1]
    assert actual[2].startswith("exec runtipi-db psql ")
    assert actual[3:] == [
        "image inspect ghcr.io/humanitylabs-org/wizard-app-manager:latest",
        "pull ghcr.io/humanitylabs-org/wizard-app-manager:latest",
        "compose -p runtipi -f docker-compose.yml -f user-config/tipi-compose.yml up -d --no-deps runtipi",
        "compose -p runtipi -f docker-compose.yml -f user-config/tipi-compose.yml up -d --no-recreate --no-deps "
        "runtipi-reverse-proxy",
        "rm -f wizard-store wizard-skin",
    ]
    privilege = "0" if docker_access else "1"
    assert all(line.startswith(f"docker sudo={privilege} ") for line in docker_calls[1:])
    assert "tailscale up" not in "\n".join(log)
    assert any("is-active --quiet tailscaled" in line for line in log)
    assert not any("enable --now tailscaled" in line for line in log)
    assert json.loads((home / ".wizard-os/private-access.json").read_text())["state"] == "Running"
    assert log.index("tailscale status --json") < log.index("docker sudo=0 info")
    compose = (root / "user-config/tipi-compose.yml").read_text()
    assert "ports: !override" in compose and "127.0.0.1:8480:80" in compose
    assert "image: ghcr.io/humanitylabs-org/wizard-app-manager:latest" in compose
    assert any(line.startswith("wam -m wam bootstrap") for line in log)
    # wizard-os#28: a clean run says so, and records it
    assert outcome is not None
    assert (outcome["status"], outcome["failed"], outcome["degraded"]) == ("ok", [], [])
    assert "WizardOS is installed (box-only" in p.stdout


# ---- wizard-os#28: the installer never reports success over a failed required step

def test_a_failed_link_fails_the_install_and_leaves_hermes_alone(tmp_path):
    # Alongside mode with a Hermes home that has no config: the real `wizard link` refuses, so the install fails.
    hermes = tmp_path / "hermes"
    hermes.mkdir()
    (hermes / "SOUL.md").write_text("sentinel\n")
    p, home, root, calls, outcome = sandbox(tmp_path, WIZARD_MODE="alongside", HERMES_HOME=str(hermes))
    assert p.returncode == 1, p.stdout + p.stderr
    assert outcome["status"] == "failed"
    assert any("'wizard link' failed" in f for f in outcome["failed"])
    # wizard-os#1418: the failure says why (the box's update report has no "message above" to point at)
    assert any("'wizard link' failed: no Hermes config at" in f for f in outcome["failed"]), outcome["failed"]
    assert not any("its message is above" in f for f in outcome["failed"])
    assert "WizardOS did NOT finish installing" in p.stderr
    assert "WizardOS is installed" not in p.stdout
    assert sorted(x.name for x in hermes.iterdir()) == ["SOUL.md"]   # nothing written into the owner's Hermes


def test_failed_default_apps_are_reported_as_degraded(tmp_path):
    boot = json.dumps({"installed": ["files"], "failed": {"transcriber": "image pull denied"}})
    p, home, root, calls, outcome = sandbox(tmp_path, BOOTSTRAP_OUT=boot, BOOTSTRAP_RC="1")
    assert p.returncode == 0, p.stdout + p.stderr        # default: unattended image builds keep going
    assert outcome["status"] == "degraded"
    assert outcome["degraded"] == ["some default apps did not install: transcriber: image pull denied"]
    assert "not everything is working" in p.stdout and "transcriber: image pull denied" in p.stdout
    assert "WizardOS is installed (box-only" not in p.stdout
    p, *_ = sandbox(tmp_path / "strict", BOOTSTRAP_OUT=boot, BOOTSTRAP_RC="1", WIZARD_STRICT="1")
    assert p.returncode == 3


@pytest.mark.parametrize("state, notes", [
    ("kept", ["agent runtime helper: a hand-installed helper stays"]), ("ready", [])])
def test_a_hand_installed_runtime_helper_is_a_note_not_a_fault(tmp_path, state, notes):   # #1917
    def helper(home):
        (home / ".wizard-os").mkdir(parents=True, exist_ok=True)
        (home / ".wizard-os/agent-runtime.json").write_text(
            json.dumps({"state": state, "reason": "a hand-installed helper stays"}))
    boot = json.dumps({"installed": [], "failed": {"browser": "timeout"}})
    p, *_, outcome = sandbox(tmp_path, before=helper, BOOTSTRAP_OUT=boot, BOOTSTRAP_RC="1")
    assert p.returncode == 0, p.stdout + p.stderr
    assert outcome["notes"] == notes and outcome["degraded"] == ["some default apps did not install: browser: timeout"]
    assert ("Note: agent runtime helper: a hand-installed" in p.stdout) == bool(notes)


def test_an_app_manager_that_never_answers_fails_the_install(tmp_path):
    p, home, root, calls, outcome = sandbox(tmp_path, HEALTH="down", WIZARD_HEALTH_TRIES="2")
    assert p.returncode == 1, p.stdout + p.stderr
    assert outcome["status"] == "failed"
    assert any("health check" in f for f in outcome["failed"])
    assert not any(line.startswith("wam -m wam bootstrap") for line in calls.read_text().splitlines())


def owner_hermes(tmp_path):
    hermes = tmp_path / "hermes"
    hermes.mkdir()
    (hermes / "config.yaml").write_text("model:\n  default: some/model\n")
    (hermes / ".env").write_text("OPENROUTER_API_KEY=x\n")
    return hermes, {p.name: p.read_bytes() for p in hermes.iterdir()}


def test_a_failed_install_never_links_the_owners_hermes(tmp_path):
    # PR19 review P2: App Manager down -> FAILED; alongside must not link Hermes to a gateway that isn't up.
    hermes, before = owner_hermes(tmp_path)
    p, home, root, calls, outcome = sandbox(tmp_path, HEALTH="down", WIZARD_HEALTH_TRIES="2",
                                            WIZARD_MODE="alongside", HERMES_HOME=str(hermes))
    assert p.returncode == 1, p.stdout + p.stderr
    assert outcome["status"] == "failed"
    assert "your Hermes" in p.stdout and "was not touched" in p.stdout
    log = calls.read_text().splitlines()
    assert not any(line.startswith("wam -m wam alongside") for line in log)
    assert {x.name: x.read_bytes() for x in hermes.iterdir()} == before
    assert not (home / ".wizard-os/linked.json").exists()


def test_a_failed_shell_or_agent_service_fails_the_install(tmp_path):
    # PR19 review P2: the shell / agent-service spots are the only way to use WizardOS.
    # read the spot defaults, so the test follows wam/defaults.json (shell + agent-service are separate apps now)
    spots = json.loads((REPO / "wam/defaults.json").read_text())["slots"]
    shell, service = spots["shell"]["app"], spots["agent-service"]["app"]
    boot = json.dumps({"installed": ["files"], "failed": {shell: "image pull denied", "browser": "timeout"}})
    p, home, root, calls, outcome = sandbox(tmp_path, BOOTSTRAP_OUT=boot, BOOTSTRAP_RC="1")
    assert p.returncode == 1, p.stdout + p.stderr
    assert outcome["status"] == "failed"
    assert outcome["failed"] == ["the Wizard shell / Agent Service did not install, so WizardOS can't be used: "
                                 f"{shell}: image pull denied"]
    assert outcome["degraded"] == ["some default apps did not install: browser: timeout"]
    assert "WizardOS did NOT finish installing" in p.stderr
    boot = json.dumps({"installed": [shell], "failed": {service: "health check timed out"}})
    p, home, root, calls, outcome = sandbox(tmp_path / "service", BOOTSTRAP_OUT=boot, BOOTSTRAP_RC="1")
    assert p.returncode == 1, p.stdout + p.stderr
    assert outcome["failed"] == ["the Wizard shell / Agent Service did not install, so WizardOS can't be used: "
                                 f"{service}: health check timed out"]


def test_the_outcome_path_is_printed_only_when_it_was_written(tmp_path):
    # PR19 review P3: the outcome write is best-effort; don't point the owner at a file that isn't there.
    def block(home):
        (home / ".wizard-os/install-outcome.json").mkdir(parents=True)   # a directory: the write fails
    p, home, root, calls, outcome = sandbox(tmp_path, before=block, HEALTH="down", WIZARD_HEALTH_TRIES="2")
    assert p.returncode == 1, p.stdout + p.stderr
    assert "WizardOS did NOT finish installing" in p.stderr
    assert "Recorded in" not in p.stderr
    p, *_ = sandbox(tmp_path / "ok", HEALTH="down", WIZARD_HEALTH_TRIES="2")
    assert "Recorded in" in p.stderr


# ---- An agent's own bundled python3 (no PyYAML) first on PATH must not break the install (demo root run, 0.3.0)

def test_a_python3_without_yaml_first_on_path_is_skipped(tmp_path):
    system = tmp_path / "system-python3"
    block = tmp_path / "noyaml"

    def agent_python_first(home):
        (tmp_path / "bin" / "python3").rename(system)    # the sandbox's stand-in python3 becomes "the system one"
        block.mkdir()
        (block / "yaml.py").write_text("raise ImportError('No module named yaml')\n")
        bad = tmp_path / "bin" / "python3"               # a real Python that cannot import yaml, like Hermes' bundled one
        bad.write_text('#!/bin/bash\nprintf "agent-python %s\\n" "$*" >> "$CALLS"\n'
                       f'PYTHONPATH="{block}" exec "{sys.executable}" "$@"\n')
        bad.chmod(0o755)

    p, home, root, calls, outcome = sandbox(tmp_path, before=agent_python_first, WIZARD_PYTHON=str(system))
    assert p.returncode == 0, p.stdout + p.stderr
    log = calls.read_text()
    assert "agent-python -m wam " not in log            # no wam work ran under the yaml-less python
    assert "wam " in log
    assert f'exec "{system}" -m wam' in (home / ".local/bin/wam").read_text()
    unit = (home / ".config/systemd/user/wizard-app-manager-api.service").read_text()
    assert f"ExecStart={system} -m wam serve" in unit
    assert (home / ".local/bin/wizard").read_text().splitlines()[0] == f"#!{system}"


# ---- wam#95: records survive, base and app containers are gone

def test_a_rerun_recreates_missing_base_containers_before_the_app_manager(tmp_path):
    p, home, root, calls, outcome = sandbox(tmp_path, RUNNING_ROWS="files:wizardapps\nwizard-ux:wizardapps\n")
    assert p.returncode == 0, p.stdout + p.stderr
    log = calls.read_text().splitlines()
    base = next(i for i, l in enumerate(log) if l.endswith("--no-recreate --wait runtipi-db runtipi-queue"))
    manager = next(i for i, l in enumerate(log) if l.endswith("up -d --no-deps runtipi"))
    proxy = next(i for i, l in enumerate(log) if l.endswith("--no-recreate --no-deps runtipi-reverse-proxy"))
    intent = next(i for i, l in enumerate(log) if "status = 'running'" in l)
    assert base < intent < manager < proxy
    # Installed apps whose containers vanished are started after the App Manager answers, before bootstrap; only the
    # apps recorded running before the App Manager's status sync could mark them stopped.
    rec = next(i for i, l in enumerate(log) if l.startswith("wam -m wam recover"))
    assert log[rec] == "wam -m wam recover --running files:wizardapps --running wizard-ux:wizardapps"
    assert rec < next(i for i, l in enumerate(log) if l.startswith("wam -m wam bootstrap"))
    assert outcome["status"] == "ok"


def test_failed_core_recovery_fails_the_install_and_other_apps_degrade(tmp_path):
    out = json.dumps({"started": [], "failed": {"wizard-ux": "start did not finish", "files": "start_error"},
                      "core": ["wizard-ux", "wizard-agent-service"]})
    p, home, root, calls, outcome = sandbox(tmp_path, RECOVER_OUT=out)
    assert p.returncode == 1, p.stdout + p.stderr
    assert outcome["failed"] == ["the Wizard shell / Agent Service containers could not be restarted: "
                                 "wizard-ux: start did not finish"]
    assert outcome["degraded"] == ["some installed apps could not be restarted: files: start_error"]


def test_recovery_is_skipped_when_the_app_manager_never_answers(tmp_path):
    p, home, root, calls, outcome = sandbox(tmp_path, HEALTH="down")
    assert not any(l.startswith("wam -m wam recover") for l in calls.read_text().splitlines())


def test_every_install_sets_up_the_native_troubleshooter_after_the_links(tmp_path):
    p, home, root, calls, outcome = sandbox(tmp_path)
    assert p.returncode == 0, p.stdout + p.stderr
    log = [l for l in calls.read_text().splitlines() if l.startswith("wam ")]
    assert "wam -m wam troubleshooter" in log
    assert log.index("wam -m wam links") < log.index("wam -m wam troubleshooter")


def test_a_troubleshooter_problem_never_fails_the_install(tmp_path):
    p, home, root, calls, outcome = sandbox(tmp_path, TROUBLESHOOTER_RC="1")
    assert p.returncode == 0, p.stdout + p.stderr
    assert outcome["status"] == "ok"
    assert "the Troubleshooter is not fully set up" in p.stdout


def test_a_failed_install_does_not_set_up_the_troubleshooter(tmp_path):
    p, home, root, calls, outcome = sandbox(tmp_path, HEALTH="down", WIZARD_HEALTH_TRIES="1")
    assert p.returncode == 1
    assert "wam -m wam troubleshooter" not in calls.read_text()


def test_first_install_downloads_runtipi_setup_to_a_private_temp_dir(tmp_path):
    # Demo-box fresh install (0.3.23): a root-owned /tmp/runtipi-setup.sh left by an earlier install made curl exit 23
    # for the new wizard user, and the whole install failed before Runtipi existed. The download must never use a
    # fixed shared path.
    def no_base(home):
        (home / "runtipi/.env").unlink()
        (home / "runtipi/docker-compose.yml").unlink()
    p, home, root, calls, outcome = sandbox(tmp_path, before=no_base)
    assert p.returncode == 0, p.stdout + p.stderr
    log = calls.read_text().splitlines()
    dl = next(l for l in log if "setup.runtipi.io" in l)
    target = dl.split(" -o ", 1)[1]
    assert not target.startswith("/tmp/runtipi-setup.sh")
    assert target.startswith(str(tmp_path)), target          # mktemp -d under this run's TMPDIR
    # wizard-app-manager#868: the setup script's own downloads (runtipi-cli) use a curl config that retries.
    run = "sudo env CURL_HOME=" + str(Path(target).parent) + " bash " + target
    assert any(l.startswith(run) for l in log), log
    assert "retry = 5" in (home / "seen-curlrc").read_text()
    # wizard-app-manager#808: a pinned version, so the setup never asks api.github.com (anonymous rate limit).
    setup = next(l for l in log if l.startswith(run))
    assert " --version v4." in setup and "--version latest" not in setup, setup
    assert any(l.startswith("chown 1000:1000 ") for l in log), "the base is handed to the owner"
    assert (root / ".env").is_file()
    assert not Path(target).parent.exists(), "the private setup dir is removed afterwards"
    assert outcome["status"] == "ok"


def test_fresh_install_sets_up_the_store_routes_after_links(tmp_path):
    """Fresh boxes: the Store's store-data / store-install routes are set up after `wam links` (alongside boxes do it
    in their own block). Before: only alongside ran `wam store-data`, so the fresh Store had no installed status."""
    p, home, root, calls, outcome = sandbox(tmp_path)
    assert p.returncode == 0, p.stdout + p.stderr
    log = [line for line in calls.read_text().splitlines() if line.startswith("wam ")]
    names = [line.split()[3] for line in log]
    assert "store-data" in names, names
    assert names.index("links") < names.index("store-data") < names.index("troubleshooter")


def test_a_failed_runtipi_base_says_why_and_stops(tmp_path):
    """wizard-app-manager#808: the base's setup exited 1 after only "Installing runtipi..." and the install went on to
    end install-failed with no reason. It now stops at once with one plain line naming the base and the exit code."""
    def no_base(home):
        (home / "runtipi/.env").unlink()
        (home / "runtipi/docker-compose.yml").unlink()
    p, home, root, calls, outcome = sandbox(tmp_path, before=no_base, SETUP_RC="1")
    assert p.returncode == 1
    assert "WizardOS install failed: the Runtipi base (v4." in p.stderr
    assert "stopped with exit code 1" in p.stderr
    assert "wam -m wam bootstrap" not in calls.read_text(), "nothing past the base runs"


def test_one_dropped_connection_no_longer_fails_a_fresh_install(tmp_path):
    """wizard-app-manager#868: on a fresh Hostinger box the Runtipi setup download hit one TLS reset (curl exit 35)
    and the whole install ended install-failed; the same command a minute later installed cleanly."""
    def no_base(home):
        (home / "runtipi/.env").unlink()
        (home / "runtipi/docker-compose.yml").unlink()
    p, home, root, calls, outcome = sandbox(tmp_path, before=no_base, DROP_SETUP="2")
    assert p.returncode == 0, p.stdout + p.stderr
    download = re.compile(r"^curl -fsSL https://setup[.]runtipi[.]io -o ")
    downloads = [l for l in calls.read_text().splitlines() if download.match(l)]
    assert len(downloads) == 3, downloads
    assert "try 1 of 5" in p.stderr and "try 2 of 5" in p.stderr
    assert (root / ".env").is_file()
    assert outcome["status"] == "ok"


def _no_base_with_cli(home):
    (home / "runtipi/.env").unlink()
    (home / "runtipi/docker-compose.yml").unlink()
    cli = home / "runtipi/runtipi-cli"          # what Runtipi's setup leaves in the base folder
    cli.write_text('#!/bin/bash\nprintf "runtipi-cli %s CURL_HOME=%s\\n" "$*" "${CURL_HOME:-}" >> "$CALLS"\n')
    cli.chmod(0o755)


def test_a_base_whose_image_pull_failed_is_started_again(tmp_path):
    """wizard-app-manager#868, seen on a clean Debian 13 box with a flaky network: `runtipi-cli start` printed
    "Failed to pull images" (one refused connection to ghcr.io), started nothing and still exited 0, so the install
    went on to a half-started base whose proxy had no config and ended install-failed."""
    p, home, root, calls, outcome = sandbox(tmp_path, before=_no_base_with_cli, BASE_DOWN="1")
    assert p.returncode == 0, p.stdout + p.stderr
    log = calls.read_text().splitlines()
    starts = [l for l in log if l.startswith("runtipi-cli start --env-file ")]
    assert len(starts) == 1 and "CURL_HOME=" + str(tmp_path) in starts[0], starts
    assert "starting it again (try 1 of 3)" in p.stderr
    assert outcome["status"] == "ok"


def test_a_base_that_never_starts_stops_the_install_with_the_reason(tmp_path):
    p, home, root, calls, outcome = sandbox(tmp_path, before=_no_base_with_cli, BASE_DOWN="99")
    assert p.returncode == 1
    assert len([l for l in calls.read_text().splitlines() if l.startswith("runtipi-cli start ")]) == 3
    assert "its containers did not start" in p.stderr
    assert "wam -m wam bootstrap" not in calls.read_text(), "nothing past the base runs"


def _setup_version(tmp_path, **env):
    def no_base(home):
        (home / "runtipi/.env").unlink()
        (home / "runtipi/docker-compose.yml").unlink()
    p, home, root, calls, outcome = sandbox(tmp_path, before=no_base, **env)
    assert p.returncode == 0, p.stdout + p.stderr
    setup = next(l for l in calls.read_text().splitlines()
                 if l.startswith("sudo env CURL_HOME=") and "runtipi-setup.sh" in l)
    return setup.split(" --version ", 1)[1].split()[0]


@pytest.mark.parametrize("image,want", [
    ("ghcr.io/humanitylabs-org/wizard-app-manager:v4.10.2-wizard.1477-c81ff5b", "v4.10.2"),
    ("ghcr.io/humanitylabs-org/wizard-app-manager:v4.12.0-wizard.1610-8a32ed51@sha256:" + "7" * 64, "v4.12.0"),
])
def test_the_base_runtipi_cli_matches_the_app_manager_image(tmp_path, image, want):
    """wizard-app-manager#867: the installer pinned runtipi-cli 4.12 while the release's App Manager image was still
    4.10-based. A 4.12 CLI signs its tokens with 4.12's CLI key, which that backend rejects, so every stock
    `runtipi-cli app stop/start` answered 401 on fresh boxes (wam, signing with JWT_SECRET, worked). The base is now
    the Runtipi the image is built on."""
    assert _setup_version(tmp_path, WAM_IMAGE=image) == want


def test_the_base_falls_back_to_the_runtipi_the_image_workflow_builds(tmp_path):
    """`:latest` names no base: use the one .github/workflows/image.yml tags today, so the two never drift apart."""
    import re
    built = set(re.findall(r"tag=(v\d+\.\d+\.\d+)-wizard\.", (REPO / ".github/workflows/image.yml").read_text()))
    assert len(built) == 1, built
    assert _setup_version(tmp_path) == built.pop()
    assert _setup_version(tmp_path / "x", WIZARD_RUNTIPI_VERSION="v4.12.1",
                          WAM_IMAGE="ghcr.io/humanitylabs-org/wizard-app-manager:v4.10.2-wizard.1-abc") == "v4.12.1"


def test_a_release_install_reads_the_base_from_the_manifest_tag(tmp_path):
    """Codex P1 on #950: get.sh hands install.sh the release image as `repo@sha256:...` (no tag), so the base comes
    from the release manifest in WIZARD_RELEASE_PINS whose digest is the one being installed."""
    latest = (REPO / "releases/latest").read_text().strip()
    rel = json.loads((REPO / f"releases/{latest}.json").read_text())
    im = rel["images"]["wizard-app-manager"]
    im["ref"] = "ghcr.io/humanitylabs-org/wizard-app-manager:v4.10.2-wizard.1477-c81ff5b"
    pins = tmp_path / "release-pins.json"
    pins.write_text(json.dumps(rel))
    digest_only = "ghcr.io/humanitylabs-org/wizard-app-manager@" + im["digest"]
    # For everyone: a For testers box (the default, wizard-os#1672) takes the release's stock Runtipi move instead.
    assert _setup_version(tmp_path / "a", WAM_IMAGE=digest_only, WIZARD_RELEASE_PINS=str(pins),
                          WIZARD_CHANNEL="stable") == "v4.10.2"
    # Another image than the release's (a WAM_IMAGE override) never borrows the release's tag.
    other = "ghcr.io/humanitylabs-org/wizard-app-manager@sha256:" + "0" * 64
    assert _setup_version(tmp_path / "b", WAM_IMAGE=other, WIZARD_RELEASE_PINS=str(pins),
                          WIZARD_CHANNEL="stable") == "v4.12.0"


def test_runtipi_base_names_the_image_s_runtipi():
    from wam.release_pins import runtipi_base
    doc = {"images": {"wizard-app-manager": {"ref": "ghcr.io/x/wam:v4.10.2-wizard.9-abc", "digest": "sha256:" + "a" * 64}}}
    assert runtipi_base("ghcr.io/x/wam:v4.12.0-wizard.1610-8a32ed51") == "v4.12.0"
    assert runtipi_base("ghcr.io/x/wam@sha256:" + "a" * 64, doc) == "v4.10.2"
    assert runtipi_base("ghcr.io/x/wam@sha256:" + "b" * 64, doc) is None
    assert runtipi_base("ghcr.io/x/wam:latest", doc) is None
    assert runtipi_base("", None) is None


BASE_IMAGE = "ghcr.io/humanitylabs-org/wizard-app-manager:v4.12.0-wizard.1610-8a32ed51"


@pytest.mark.parametrize("upgraded", ["true", "false"])
def test_an_update_brings_an_old_runtipi_base_along(tmp_path, upgraded):
    """#1918: only a fresh install picked the base, so a box installed on Runtipi 4.10 kept it forever."""
    p, home, root, calls, outcome = sandbox(tmp_path, WAM_IMAGE=BASE_IMAGE, BASE_UPGRADED=upgraded)
    assert p.returncode == 0, p.stdout + p.stderr
    log = calls.read_text().splitlines()
    at = log.index("wam -m wam runtipi-base v4.12.0")
    ups = [i for i, l in enumerate(log) if " up -d " in l]
    assert at < ups[0]
    # New base files: Compose recreates what they change. Otherwise running containers stay as they are.
    assert [("--no-recreate" in log[i]) for i in (ups[0], ups[-1])] == [upgraded == "false"] * 2
    assert ("Runtipi base updated to v4.12.0" in p.stdout) == (upgraded == "true")


def test_an_update_goes_on_when_the_base_cannot_move(tmp_path):
    p, home, root, calls, outcome = sandbox(tmp_path, WAM_IMAGE=BASE_IMAGE, BASE_ERR="docker version 27.5.1 is old")
    assert p.returncode == 0, p.stdout + p.stderr
    assert outcome["status"] == "ok" and "docker version 27.5.1 is old" in json.dumps(outcome["notes"])


def _fork(home):
    (home / "runtipi/user-config/tipi-compose.yml").write_text(f"services:\n  runtipi:\n    image: {BASE_IMAGE}\n")


def test_a_move_to_stock_gets_its_base_first(tmp_path):
    p, home, root, calls, outcome = sandbox(tmp_path, before=_fork, WIZARD_STOCK_RUNTIPI="1", BASE_UPGRADED="true")
    assert p.returncode == 0, p.stdout + p.stderr
    log = calls.read_text().splitlines()
    steps = [log.index("wam -m wam " + x) for x in ("stock-move check --base v4.12.0", "runtipi-base v4.12.0",
                                                    "stock-move to-stock", "stock-move finish")]
    assert steps == sorted(steps)


def test_a_chosen_move_to_stock_stops_when_the_base_cannot_move(tmp_path):
    p, home, root, calls, _ = sandbox(tmp_path, before=_fork, WIZARD_STOCK_RUNTIPI="1", BASE_ERR="no route to host")
    assert p.returncode == 1 and "no route to host" in p.stderr
    assert "to-stock" not in calls.read_text() and " up -d " not in calls.read_text()


def test_a_release_move_waits_when_the_base_cannot_move(tmp_path):
    pins = REPO / f"releases/{(REPO / 'releases/latest').read_text().strip()}.json"
    assert "latest" in json.loads(pins.read_text())["stock_runtipi"]["channels"]
    p, home, root, calls, _ = sandbox(tmp_path, before=_fork, WIZARD_RELEASE_PINS=str(pins), WIZARD_CHANNEL="latest",
                                      WAM_IMAGE=BASE_IMAGE, BASE_ERR="no route to host")
    assert p.returncode == 0, p.stdout + p.stderr
    assert "no route to host" in json.loads((home / ".wizard-os/stock-move-held.json").read_text())["reason"]
    assert "to-stock" not in calls.read_text()


def _wam_steps(calls):
    return [l.removeprefix("wam -m wam ") for l in calls.read_text().splitlines()
            if l.startswith("wam -m wam ") and l.split()[3] in ("stock-move", "bootstrap", "runtipi-base")]


@pytest.mark.parametrize("by", ["release", "owner"])
def test_a_box_behind_on_its_engine_updates_first_and_moves_in_the_same_run(tmp_path, by):
    """#1918: oscar-main ran the Hermes recipe before the release's. The move never moves the engine, so the ordinary
    update brings it to the release's approved one, and only then the box moves."""
    pins = REPO / f"releases/{(REPO / 'releases/latest').read_text().strip()}.json"
    env = {"WIZARD_RELEASE_PINS": str(pins), "WIZARD_CHANNEL": "latest"} if by == "release" else {"WIZARD_STOCK_RUNTIPI": "1"}
    p, home, root, calls, outcome = sandbox(tmp_path, before=_fork, WAM_IMAGE=BASE_IMAGE, CHECK_RCS="3 0 0", **env)
    assert p.returncode == 0, p.stdout + p.stderr
    assert _wam_steps(calls) == [
        "stock-move check --base v4.12.0", "runtipi-base v4.12.0", "bootstrap", "stock-move check",
        "stock-move check --base v4.12.0", "runtipi-base v4.12.0", "stock-move to-stock", "stock-move finish", "bootstrap"]
    assert outcome["status"] == "ok" and not (home / ".wizard-os/stock-move-held.json").exists()
    assert json.loads((home / ".wizard-os/stock-runtipi.json").read_text()).get("by") == (by if by == "release" else None)


@pytest.mark.parametrize("by", ["release", "owner"])
def test_a_box_whose_engine_stays_behind_is_updated_and_says_so(tmp_path, by):
    pins = REPO / f"releases/{(REPO / 'releases/latest').read_text().strip()}.json"
    env = {"WIZARD_RELEASE_PINS": str(pins), "WIZARD_CHANNEL": "latest"} if by == "release" else {"WIZARD_STOCK_RUNTIPI": "1"}
    p, home, root, calls, outcome = sandbox(tmp_path, before=_fork, WAM_IMAGE=BASE_IMAGE, CHECK_RCS="3 3", **env)
    assert p.returncode == 0, p.stdout + p.stderr
    assert _wam_steps(calls)[-1] == "stock-move check" and "to-stock" not in calls.read_text()
    said = json.loads((home / ".wizard-os/stock-move-held.json").read_text())["reason"] if by == "release" \
        else "; ".join(outcome["degraded"])
    assert "the engine is behind" in said
