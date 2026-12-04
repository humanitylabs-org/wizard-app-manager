"""wizard-os#1251: an Agent Service update on an alongside box stopped the whole WizardOS update with "could not
record alongside mode (wam alongside)" when the new image couldn't be downloaded in that step."""
import json
import subprocess
from pathlib import Path

import pytest

from wam import alongside, cli
from wam.backup import dockercli

NEW = "ghcr.io/humanitylabs-org/wizard-agent-service@sha256:" + "6" * 64
OLD = "ghcr.io/humanitylabs-org/wizard-agent-service@sha256:" + "3" * 64
DOWNLOAD_FAILED = (f"Unable to find image '{NEW}' locally\n"
                   f"docker: Error response from daemon: failed to resolve reference \"{NEW}\": failed to do request: "
                   "Head \"https://ghcr.io/v2/x/manifests/y\": dial tcp 140.82.0.1:443: connect: connection timed out\n"
                   "Run 'docker run --help' for more information\n")


@pytest.fixture
def docker_box(monkeypatch):
    """A Docker with `local` images on the box; running an image that isn't there needs a download that fails."""
    monkeypatch.setattr(dockercli, "docker", lambda *a, **k: ["docker"])
    state = {"local": {OLD}, "runs": []}

    def run(argv, **kw):
        if argv[1:3] == ["image", "inspect"]:
            return subprocess.CompletedProcess(argv, 0 if argv[-1] in state["local"] else 1, "", "")
        state["runs"].append(argv)
        image = argv[argv.index("sh") + 3]
        if image in state["local"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 125, "", DOWNLOAD_FAILED)

    monkeypatch.setattr(subprocess, "run", run)
    return state


def test_media_handover_uses_the_image_already_on_the_box(tmp_path, docker_box):
    assert alongside.adopt_media(tmp_path, NEW, "1001:1001", fallbacks=[OLD]) is True
    assert OLD in docker_box["runs"][-1] and NEW not in docker_box["runs"][-1]


def test_state_handover_uses_the_image_already_on_the_box(tmp_path, docker_box):
    (tmp_path / "app-data" / "wizardapps" / "wizard-agent-service" / "data").mkdir(parents=True)
    assert alongside.adopt_state(tmp_path, "wizardapps", "wizard-agent-service", NEW, rootless=True,
                                 fallbacks=["bad image;rm", OLD]) is True
    assert OLD in docker_box["runs"][-1]


def test_new_pin_wins_when_it_is_already_there(tmp_path, docker_box):
    docker_box["local"].add(NEW)
    assert alongside.adopt_media(tmp_path, NEW, "1001:1001", fallbacks=[OLD]) is True
    assert NEW in docker_box["runs"][-1]


def test_failed_download_says_docker_s_reason(tmp_path, docker_box):
    docker_box["local"].clear()
    with pytest.raises(SystemExit) as e:
        alongside.adopt_media(tmp_path, NEW, "1001:1001", fallbacks=[OLD])
    assert "connection timed out" in str(e.value.code) and "docker run --help" not in str(e.value.code)


def test_a_stalled_download_is_a_reason_not_a_traceback(tmp_path, monkeypatch):
    monkeypatch.setattr(dockercli, "docker", lambda *a, **k: ["docker"])

    def run(argv, **kw):
        if argv[1:3] == ["image", "inspect"]:
            return subprocess.CompletedProcess(argv, 1, "", "")
        raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(SystemExit, match="did not finish within 5 minutes"):
        alongside.adopt_media(tmp_path, NEW, "1001:1001")


def _box(tmp_path, monkeypatch, compose_image):
    monkeypatch.setenv("WIZARD_OS_HOME", str(tmp_path / "wos"))
    monkeypatch.setenv("RUNTIPI_ROOT", str(tmp_path / "runtipi"))
    monkeypatch.delenv("WIZARD_RELEASE_PINS", raising=False)
    (tmp_path / "wos").mkdir()
    comp = tmp_path / "runtipi" / "apps" / "wizardapps" / "wizard-agent-service" / "docker-compose.yml"
    comp.parent.mkdir(parents=True)
    comp.write_text(f"services:\n  wizard-agent-service:\n    image: {compose_image}\n")
    c = cli.Config()

    class RT:
        def wait_status(self, urn, want, timeout=0): return "running"
        def app(self, urn): return {"app": {"status": "running"}}
    st = {"mode": "alongside", "detected": {}, "agent": {"uid": 1001, "gid": 1001}, "shell": {"port": 8796},
          "service": {"port": 8797, "active": True}, "images": {"wizard-agent-service": NEW},
          "previous_images": {"wizard-agent-service": OLD}}
    monkeypatch.setattr(cli.Config, "runtipi", lambda self: RT())
    monkeypatch.setattr(cli, "installed_ids", lambda rt: {"wizard-agent-service"})
    monkeypatch.setattr(cli, "_alongside_apps", lambda c, rt=None: {"wizard-agent-service": "service"})
    monkeypatch.setattr(alongside, "enable", lambda *a, **k: st)
    monkeypatch.setattr(alongside, "write_shell_override", lambda *a, **k: None)
    monkeypatch.setattr(alongside, "docker_rootless", lambda: False)
    monkeypatch.setattr(cli, "host_dashboard_cmd", lambda c, rt=None: {"state": "skipped"})
    monkeypatch.setattr(cli, "claude_login_cmd", lambda c, apps: {})
    monkeypatch.setattr(cli, "registry_apps", lambda c: {})
    monkeypatch.setattr(cli, "write_registry", lambda c, rt=None: {"apps": []})
    monkeypatch.setattr(cli, "session_mounts_timer", lambda c, st: "off")
    monkeypatch.setattr(cli, "alongside_backup_room", lambda c: None)
    return c


def test_agent_service_update_needs_no_download_in_wam_alongside(tmp_path, monkeypatch, docker_box):
    # The alongside override names the pin, so the recipe image may never have been pulled: the previous pin is.
    c = _box(tmp_path, monkeypatch, "ghcr.io/humanitylabs-org/wizard-agent-service:recipe-never-pulled")
    out = cli.alongside_cmd(c, False, False, None, None)
    assert out["media_adopted"] == ["wizard-agent-service"] and "warnings" not in out
    assert OLD in docker_box["runs"][-1]


def test_a_failed_handover_is_a_warning_not_a_failed_update(tmp_path, monkeypatch, docker_box):
    docker_box["local"].clear()
    c = _box(tmp_path, monkeypatch, OLD)
    out = cli.alongside_cmd(c, False, False, None, None)   # no SystemExit: the mode stays recorded, the update goes on
    assert "media_adopted" not in out
    assert out["warnings"] == [out["warnings"][0]] and out["warnings"][0].startswith(
        "wizard-agent-service: could not give the Agent Service its attachment folders: ")
    assert "connection timed out" in out["warnings"][0]
    assert "wam app update wizard-agent-service" in out["next"]


def _install_block():
    src = (Path(__file__).resolve().parents[1] / "install.sh").read_text()
    start = src.index('  al_err="$(mktemp)"')
    end = src.index('rm -f "$al_err"\n', start) + len('rm -f "$al_err"\n')
    return src[start:end]


def _run_block(tmp_path, wam_body):
    wam = tmp_path / ".local" / "bin" / "wam"
    wam.parent.mkdir(parents=True, exist_ok=True)
    wam.write_text("#!/bin/sh\n" + wam_body)
    wam.chmod(0o755)
    script = ("set -euo pipefail\nFAILED=(); DEGRADED=()\n" + _install_block()
              + 'printf "F:%s\\n" ${FAILED[@]+"${FAILED[@]}"}; printf "D:%s\\n" ${DEGRADED[@]+"${DEGRADED[@]}"}\n')
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "TMPDIR": str(tmp_path)})


def test_install_names_why_wam_alongside_failed(tmp_path):
    out = _run_block(tmp_path, "echo 'note: something' >&2\necho 'no existing Hermes here (need the hermes command)' >&2\n"
                               "exit 1\n")
    assert "F:could not record alongside mode (wam alongside): no existing Hermes here (need the hermes command)" \
        in out.stdout, out
    assert "note: something" in out.stderr   # the log keeps everything wam said
    assert not list(tmp_path.glob("tmp.*"))


def test_install_goes_on_with_a_warning_when_a_handover_did_not_run(tmp_path):
    body = json.dumps({"mode": "alongside", "warnings": ["wizard-agent-service: could not give it: timed out"]})
    out = _run_block(tmp_path, f"echo '{body}'\n")
    assert "F:\n" in out.stdout or "F:" == out.stdout.splitlines()[0]
    assert ("D:alongside mode is recorded, but a folder hand-over did not run (tried again on the next update): "
            "wizard-agent-service: could not give it: timed out") in out.stdout, out


def test_install_still_reports_a_silent_failure_under_set_e(tmp_path):
    out = _run_block(tmp_path, "exit 1\n")   # nothing on stderr: grep finds no line (Codex P2)
    assert out.returncode == 0 and "F:could not record alongside mode (wam alongside)\n" in out.stdout, out
