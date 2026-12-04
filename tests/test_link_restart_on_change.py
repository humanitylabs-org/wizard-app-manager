"""wizard-os#1345: every WizardOS update relinks the host Hermes (`wizard link --restart` in install.sh), and the relink
restarted the gateway every time, even when nothing Hermes loads had changed. A box on For testers got a graceful
(SIGUSR1) gateway restart for every release: about 48 in ten hours on 4 Dec. A relink now restarts only while a change
it made (wizard-os plugin files, config.yaml, .env) is not loaded yet by the running gateway."""
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from wam import builder_bundle as bb


def load_cli(name):
    loader = importlib.machinery.SourceFileLoader(name, str(bb.SOURCE / 'wizard-cli/wizard'))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@pytest.fixture
def homes(tmp_path, monkeypatch):
    osh, hh = tmp_path / 'os', tmp_path / 'hermes'
    hh.mkdir()
    (hh / 'config.yaml').write_text('# owner comment\nmodel: my-model\n')
    monkeypatch.setenv('WIZARD_OS_HOME', str(osh))
    monkeypatch.setenv('PATH', str(Path(sys.executable).parent) + os.pathsep + os.environ['PATH'])
    return osh, hh


@pytest.fixture
def cli(homes, monkeypatch):
    """The CLI with `hermes` stubbed: records restart requests; `busy` makes Hermes refuse them (a live chat turn)."""
    w = load_cli('wizard_test_restart_on_change')
    calls = SimpleNamespace(restarts=0, busy=False)

    def run(home, *args, **kwargs):
        if args[:2] == ('gateway', 'restart'):
            calls.restarts += 1
            return SimpleNamespace(returncode=1 if calls.busy else 0)
        if args[:2] == ('plugins', 'install'):
            plugin = home / 'plugins' / w.PLUGIN_NAME
            plugin.mkdir(parents=True, exist_ok=True)
            ref = args[args.index('--ref') + 1] if '--ref' in args else 'none'
            (plugin / 'plugin.yaml').write_text(f'name: wizard-os\nref: {ref}\n')
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(w, 'run_hermes', run)
    monkeypatch.setattr(w, 'switch_on', lambda tid: False)
    return w, calls


def linked(w, hh, ref='aaaa'):
    """A box linked earlier (the record a finished `wizard link` leaves), without needing Hermes' config editor."""
    plugin = hh / 'plugins' / w.PLUGIN_NAME
    plugin.mkdir(parents=True)
    (plugin / 'plugin.yaml').write_text(f'name: wizard-os\nref: {ref}\n')
    (hh / 'config.yaml').write_text(
        'model: my-model\nmcp_servers:\n  wizard:\n    url: http://127.0.0.1:8796/wizard/mcp\n    lazy: true\n'
        f'skills:\n  external_dirs: []\nplugins:\n  enabled: [{w.PLUGIN_NAME}]\n')
    Path(os.environ['WIZARD_OS_HOME']).mkdir(parents=True, exist_ok=True)
    rec = {'linked': True, 'state': 'linked', 'version': 2, 'hermes_home': str(hh), 'backup': str(hh.parent / 'bk'),
           'edits': [], 'env_added': [], 'plugin_installed': True, 'plugin_ref': ref,
           'plugin_sha256': w.plugin_fingerprint(hh), 'notes': []}
    w.save_record(rec)
    return rec


def ns(hh, ref='aaaa', restart=True):
    return SimpleNamespace(hermes_home=str(hh), restart=restart, plugin_source=None, plugin_ref=ref, gateway=None)


@pytest.fixture
def relink(homes, cli, monkeypatch):
    """`wizard link` on an already linked box, the bundle install stubbed (it never touches Hermes' files)."""
    osh, hh = homes
    w, calls = cli
    monkeypatch.setattr(w, 'builder_module', lambda: SimpleNamespace(
        check_collisions=lambda *a: None, install=lambda *a, **k: {'system_skills': str(osh / 'system-skills')}))
    monkeypatch.setattr(w, 'hcfg_set', lambda home, key, value: None)
    linked(w, hh)
    started = {'at': None}
    monkeypatch.setattr(w, 'gateway_started_at', lambda home: started['at'], raising=False)
    return w, calls, hh, started


def test_update_that_changes_nothing_hermes_loads_does_not_restart_the_gateway(relink):
    w, calls, hh, _ = relink
    for _ in range(3):   # three WizardOS releases in a row that only move the shell
        out = w.cmd_link(ns(hh))
        assert out['already_linked'] and out['gateway_restarted'] is False
        assert out['gateway_restart_skipped'] and out['restart_needed'] is False and 'next' not in out
    assert calls.restarts == 0


def test_update_that_moves_the_plugin_restarts_once(relink):
    w, calls, hh, _ = relink
    out = w.cmd_link(ns(hh, ref='bbbb'))
    assert out['gateway_restarted'] is True and calls.restarts == 1
    w.cmd_link(ns(hh, ref='bbbb'))
    w.cmd_link(ns(hh, ref='bbbb'))
    assert calls.restarts == 1


def test_a_refused_restart_is_retried_by_the_next_update_until_it_lands(relink):
    w, calls, hh, _ = relink
    calls.busy = True
    out = w.cmd_link(ns(hh, ref='bbbb'))
    assert out['gateway_restarted'] is False and out['restart_needed'] is True and 'next' in out
    calls.busy = False
    assert w.cmd_link(ns(hh, ref='bbbb'))['gateway_restarted'] is True   # nothing new, but not loaded yet
    assert w.cmd_link(ns(hh, ref='bbbb'))['gateway_restarted'] is False
    assert calls.restarts == 2


def test_a_change_loaded_by_someone_elses_restart_is_not_restarted_again(relink):
    """An agent-run install links without --restart and schedules the restart itself; the owner may restart too."""
    w, calls, hh, started = relink
    out = w.cmd_link(ns(hh, ref='bbbb', restart=False))
    assert out['restart_needed'] is True and calls.restarts == 0
    started['at'] = time.time() + 1   # the gateway started after the change
    out = w.cmd_link(ns(hh, ref='bbbb'))
    assert out['gateway_restarted'] is False and calls.restarts == 0
    assert 'unloaded_since' not in w.link_record()


def test_gateway_start_time_comes_from_its_pid_file(tmp_path, cli):
    w, _ = cli
    assert w.gateway_started_at(tmp_path) is None   # no gateway.pid: unknown
    proc = subprocess.Popen(['sleep', '30'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        (tmp_path / 'gateway.pid').write_text(json.dumps({'pid': proc.pid, 'kind': 'hermes-gateway'}))
        if not Path(f'/proc/{proc.pid}/stat').exists():
            pytest.skip('no /proc here')
        assert abs(w.gateway_started_at(tmp_path) - time.time()) < 5
        (tmp_path / 'gateway.pid').write_text(str(proc.pid))   # older gateways wrote a bare pid
        assert abs(w.gateway_started_at(tmp_path) - time.time()) < 5
    finally:
        proc.kill()
        proc.wait()


def test_a_newer_change_is_not_taken_as_loaded_by_a_restart_before_it(relink):
    """Codex P2: a pending change, then a restart, then another change: the restart loaded only the first one."""
    w, calls, hh, started = relink
    calls.busy = True
    w.cmd_link(ns(hh, ref='bbbb'))                  # change 1, the restart is refused
    started['at'] = time.time()                     # someone restarts the gateway (it loads bbbb)
    time.sleep(0.01)
    calls.busy = False
    out = w.cmd_link(ns(hh, ref='cccc'))            # change 2 lands after that restart
    assert out['gateway_restarted'] is True
