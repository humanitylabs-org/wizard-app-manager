"""Recover only the installer's own interrupted clean checkout, never developer edits."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from wam import updates
from test_release_pins import box, git, STUB_INSTALL
from test_updates import _base, _dead_pid, _pin, _ok_runner


def cut_checkout(box):
    script = box['src'] / 'install.sh'
    # The first run zeroes tracked data then hard-kills only its sandbox parent.
    script.write_text('''#!/bin/bash
if [ ! -f "$HOME/cut-once" ]; then
  touch "$HOME/cut-once"
  : > "$WAM_DIR/install.sh"
  kill -KILL "$PPID"
  exit 0
fi
''' + STUB_INSTALL)
    git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qam', 'cut fixture', cwd=box['src'])
    release = box['rel'] / '9.9.9.json'
    rel = json.loads(release.read_text())
    rel['components']['wizard-app-manager']['commit'] = git('rev-parse', 'HEAD', cwd=box['src'])
    release.write_text(json.dumps(rel))
    p, _ = box['run']()
    assert p.returncode == -9, p.stdout + p.stderr
    assert (box['home'] / 'wam/install.sh').read_bytes() == b''
    receipt = box['home'] / '.wizard-os/managed-checkout.json'
    return receipt


@pytest.mark.parametrize('reboot', [False, True])
def test_killed_pinned_installer_repairs_tracked_files_and_finishes(box, reboot):
    receipt = cut_checkout(box)
    if reboot:
        st = json.loads(receipt.read_text())
        st.update(boot_id='previous-boot', pid=os.getpid())  # PID reuse on another boot
        receipt.write_text(json.dumps(st))
    keep = box['home'] / 'wam/owner-note.txt'
    keep.write_text('must survive')
    runtime = keep.parent / 'runtime'; runtime.mkdir()
    (runtime / 'state').write_text('ignored owner data')
    (keep.parent / '.git/info/exclude').write_text('runtime/\n')
    p, rec = box['run']()
    assert p.returncode == 0, p.stdout + p.stderr
    assert 'Recovered tracked App Manager files' in p.stdout
    assert rec['status'] == 'pinned' and rec['release'] == '9.9.9'
    assert git('status', '--porcelain', '--untracked-files=no', cwd=keep.parent) == ''
    assert keep.read_text() == 'must survive'
    assert (runtime / 'state').read_text() == 'ignored owner data'
    assert not receipt.exists()


@pytest.mark.parametrize('bad', ['missing', 'malformed', 'live', 'wrong-path', 'wrong-target', 'wrong-repo',
                                 'unpinned', 'dev-sha'])
def test_recovery_never_erases_unproven_or_developer_changes(box, bad):
    receipt = cut_checkout(box)
    st = json.loads(receipt.read_text())
    extra = {}
    if bad == 'missing': receipt.unlink()
    elif bad == 'malformed': receipt.write_text('not-json')
    elif bad == 'unpinned':
        (receipt.parent / 'release.json').write_text('{"status":"unpinned","reason":"WAM_REF=main"}')
    elif bad == 'dev-sha':
        extra['WAM_REF'] = git('rev-parse', 'HEAD', cwd=box['src'])
    else:
        st.update({'live': {'pid': os.getpid()}, 'wrong-path': {'directory': '/not-this-checkout'},
                   'wrong-target': {'target': 'a' * 40}, 'wrong-repo': {'repo': 'other'}}[bad])
        receipt.write_text(json.dumps(st))
    p, _ = box['run'](**extra)
    assert p.returncode != 0 and 'has local changes' in p.stderr
    assert (box['home'] / 'wam/install.sh').read_bytes() == b''


def test_completed_run_retires_proof_so_later_developer_edits_are_refused(box):
    p, _ = box['run']()
    assert p.returncode == 0
    receipt = box['home'] / '.wizard-os/managed-checkout.json'
    assert not receipt.exists()
    script = box['home'] / 'wam/install.sh'
    script.write_text('developer work\n')
    p, _ = box['run']()
    assert p.returncode == 1 and 'has local changes' in p.stderr
    assert script.read_text() == 'developer work\n'


def test_unreadable_git_index_is_refused_without_overwriting_checkout(box):
    p, _ = box['run']()
    assert p.returncode == 0
    checkout = box['home'] / 'wam'
    (checkout / '.git/index').write_bytes(b'corrupt-index')
    p, _ = box['run']()
    assert p.returncode == 1 and 'Cannot verify App Manager checkout' in p.stderr
    assert (checkout / '.git/index').read_bytes() == b'corrupt-index'
    assert not (box['home'] / '.wizard-os/managed-checkout.json').exists()


@pytest.mark.parametrize('have', [None, '0.3.32', '0.3.33'])
def test_failed_retry_before_readback_is_visible_with_reason_and_retry_target(tmp_path, have):
    h = tmp_path / 'wos'; h.mkdir()
    if have: _pin(h, have)
    (h / 'install-status.json').write_text(json.dumps({'state': 'failed', 'exit_code': 1,
        'message': 'App Manager checkout has local changes; pinned install refused.'}))
    (h / 'release-pins.json').write_text(json.dumps({'version': '0.3.33',
        'components': {'wizard-app-manager': {'commit': 'a' * 40}}}))
    st = updates.status(h, (tmp_path / 'offline').as_uri())
    assert st['failed'] is True and 'local changes' in st['failure_reason']
    assert st['installed'] == have and st['interrupted'] is False and st['installing'] is False
    calls = []
    assert updates.apply(h, (tmp_path / 'offline').as_uri(), _ok_runner(calls))['started'] is True
    assert 'WIZARD_RELEASE=0.3.33' in calls[0][-1]
    _pin(h, '0.3.33')
    (h / 'install-status.json').write_text('{"state":"done"}')
    st = updates.status(h, _base(tmp_path, '0.3.33'))
    assert st['failed'] is False and st['failure_reason'] is None


def test_failed_status_without_message_still_has_exit_reason(tmp_path):
    h = tmp_path / 'wos'; h.mkdir()
    _pin(h, '0.3.32')
    (h / 'install-status.json').write_text('{"state":"failed","exit_code":7}')
    st = updates.status(h, _base(tmp_path, '0.3.33'))
    assert st['failed'] and 'exit 7' in st['failure_reason']


def test_detached_status_records_real_failure_line_and_clears_it_on_success(tmp_path):
    h = tmp_path / 'wos'; h.mkdir()
    _pin(h, '0.3.32')
    status = h / 'install-status.json'
    status.write_text('{"state":"running"}')
    log = h / 'install.log'
    log.write_text('Installing WizardOS 0.3.33\n\x1b[31mcheckout has local changes; refusing pinned install.\x1b[0m\n')
    source = (Path(__file__).resolve().parents[1] / 'get.sh').read_text()
    code = source.split("STATUS_PY='\n", 1)[1].split("\n'\ninstall_status()", 1)[0]
    subprocess.run([sys.executable, '-c', code, str(status), str(log), 'end', '1'], check=True)
    st = updates.status(h, _base(tmp_path, '0.3.33'))
    assert st['failed'] and st['failure_reason'] == 'checkout has local changes; refusing pinned install.'
    subprocess.run([sys.executable, '-c', code, str(status), str(log), 'end', '0'], check=True)
    st = updates.status(h, _base(tmp_path, '0.3.33'))
    assert st['failed'] is False and st['failure_reason'] is None


def _target_adds_file(box):
    """A completed install, then a new release whose commit adds a file; return the cut receipt path."""
    p, _ = box['run']()
    assert p.returncode == 0, p.stdout + p.stderr
    checkout = box['home'] / 'wam'
    before = git('rev-parse', 'HEAD', cwd=checkout)
    (box['src'] / 'added.sh').write_text('echo complete\n')
    git('add', 'added.sh', cwd=box['src'])
    git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'target adds a file', cwd=box['src'])
    target = git('rev-parse', 'HEAD', cwd=box['src'])
    release = box['rel'] / '9.9.9.json'
    rel = json.loads(release.read_text())
    rel['components']['wizard-app-manager']['commit'] = target
    release.write_text(json.dumps(rel))
    receipt = box['home'] / '.wizard-os/managed-checkout.json'
    # The write-ahead receipt as `managed_checkout begin` left it, then a cut mid-checkout.
    receipt.write_text(json.dumps({'directory': str(checkout.resolve()), 'target': target, 'repo': str(box['src']),
                                   'before': before, 'pid': _dead_pid(), 'boot_id': None}))
    (checkout / 'added.sh').write_text('ech')                # half-written new file, untracked after reset
    return checkout, target, receipt


@pytest.mark.parametrize('tracked_dirty', [True, False])
def test_cut_checkout_whose_target_adds_a_file_recovers(box, tracked_dirty):
    checkout, target, receipt = _target_adds_file(box)
    if tracked_dirty:
        (checkout / 'install.sh').write_text('')
    keep = checkout / 'owner-note.txt'
    keep.write_text('must survive')
    p, rec = box['run']()
    assert p.returncode == 0, p.stdout + p.stderr
    assert 'untracked working tree files would be overwritten' not in p.stderr
    assert git('rev-parse', 'HEAD', cwd=checkout) == target
    assert (checkout / 'added.sh').read_text() == 'echo complete\n'
    assert keep.read_text() == 'must survive'
    assert rec['status'] == 'pinned' and not receipt.exists()


def test_untracked_target_path_without_proof_is_never_forced(box):
    checkout, _, receipt = _target_adds_file(box)
    receipt.unlink()                                         # no installer proof: a developer's own file
    p, _ = box['run']()
    assert p.returncode != 0
    assert (checkout / 'added.sh').read_text() == 'ech'


@pytest.mark.parametrize('tail,expected', [
    ('fatal: unable to access https://oscar:ghp_abcdefghijklmnopqrstuvwx@github.com/x.git/: 403\n'
     '\nWizardOS 0.3.33: what runs vs the release\n  FAIL  read-back: error\n  -> install-failed; recorded in /h/release.json\n',
     'fatal: unable to access https://***@github.com/x.git/: 403'),
    ('pull failed: token=supersecretvalue123 for https://r.test/p?sig=abc&x=1\n',
     'pull failed: token=*** for https://r.test/p?sig=***&x=1'),
    ('step one\nlast plain line\n', 'last plain line'),
])
def test_failure_reason_prefers_real_error_and_redacts_credentials(tmp_path, tail, expected):
    h = tmp_path / 'wos'; h.mkdir()
    status = h / 'install-status.json'
    status.write_text('{"state":"running"}')
    log = h / 'install.log'
    log.write_text(tail)
    source = (Path(__file__).resolve().parents[1] / 'get.sh').read_text()
    code = source.split("STATUS_PY='\n", 1)[1].split("\n'\ninstall_status()", 1)[0]
    subprocess.run([sys.executable, '-c', code, str(status), str(log), 'end', '1'], check=True)
    reason = json.loads(status.read_text())['failure_reason']
    assert reason == expected
    assert 'ghp_' not in reason and 'supersecret' not in reason and 'recorded in' not in reason


def _end_reason(tmp_path, text):
    h = tmp_path / 'wos-reason'; h.mkdir(exist_ok=True)
    status = h / 'install-status.json'
    status.write_text('{"state":"running"}')
    log = h / 'install.log'
    log.write_text(text)
    source = (Path(__file__).resolve().parents[1] / 'get.sh').read_text()
    code = source.split("STATUS_PY='\n", 1)[1].split("\n'\ninstall_status()", 1)[0]
    subprocess.run([sys.executable, '-c', code, str(status), str(log), 'end', '1'], check=True)
    return json.loads(status.read_text())['failure_reason']


def test_broken_pipe_noise_never_hides_the_local_changes_refusal(tmp_path):
    """wizard-app-manager#1164: the old refusal line had no hit word, so a later broken-pipe line won."""
    reason = _end_reason(tmp_path, 'Installing WizardOS 0.3.449\n'
        '/home/wizard/wizard-app-manager has local changes; a pinned install would run them. '
        'Commit/stash them, or use WAM_REF for a dev checkout.\n'
        '/home/wizard/.wizard-os/get.sh: line 161: printf: write error: Broken pipe\n')
    assert 'has local changes' in reason and 'Broken pipe' not in reason


def test_dirty_checkout_refusal_is_the_recorded_reason(box, tmp_path):
    p, _ = box['run']()
    assert p.returncode == 0
    (box['home'] / 'wam/install.sh').write_text('developer work\n')
    p, _ = box['run']()
    assert p.returncode == 1
    log = p.stdout + p.stderr + 'get.sh: line 161: printf: write error: Broken pipe\nRolled back.\n'
    reason = _end_reason(tmp_path, log)
    assert reason.startswith('Refusing update: the App Manager on this box (')
    assert "has local changes, so the update didn't run" in reason


def test_gateway_probe_keeps_broken_pipe_out_of_the_log():
    source = (Path(__file__).resolve().parents[1] / 'get.sh').read_text()
    probe = source.split('is_gateway_pid() {', 1)[1].split('\n}', 1)[0]
    assert "printf '%s\\n' \"$argv\" |" not in probe
    assert probe.count('2>/dev/null |') == 2


INSTALL_FAILED_TAIL = (
    'Installing WizardOS 0.3.515 (App Manager 2420b0247747)\n'
    'WizardOS did NOT finish installing:\n'
    '  - the Wizard shell / Agent Service did not install, so WizardOS can\'t be used: wizard-ux: pull timed out\n'
    '  - wam doctor reported FAIL lines (above)\n'
    'Re-run the same curl command once it is fixed. Recorded in /home/wizard/.wizard-os/install-outcome.json.\n')


def _end_reason_with_outcome(tmp_path, text, outcome, started='2026-11-30T19:00:00Z'):
    h = tmp_path / 'wos-outcome'; h.mkdir(exist_ok=True)
    status = h / 'install-status.json'
    status.write_text(json.dumps({'state': 'running', 'started_at': started}))
    (h / 'install.log').write_text(text)
    if outcome is not None:
        (h / 'install-outcome.json').write_text(json.dumps(outcome))
    source = (Path(__file__).resolve().parents[1] / 'get.sh').read_text()
    code = source.split("STATUS_PY='\n", 1)[1].split("\n'\ninstall_status()", 1)[0]
    subprocess.run([sys.executable, '-c', code, str(status), str(h / 'install.log'), 'end', '1'], check=True)
    return json.loads(status.read_text())['failure_reason']


def test_failed_install_reason_comes_from_this_runs_outcome(tmp_path):
    """wizard-os#1171: the report said only 'Re-run the same curl command once it is fixed. Recorded in ...'."""
    reason = _end_reason_with_outcome(tmp_path, INSTALL_FAILED_TAIL, {
        'status': 'failed', 'at': '2026-11-30T19:09:00Z',
        'failed': ['the App Manager did not answer its health check within 2 minutes',
                   'could not install the wizard command token=supersecret'],
        'degraded': ['wam doctor reported FAIL lines (above)']})
    assert reason == ('the App Manager did not answer its health check within 2 minutes; '
                      'could not install the wizard command token=***')


def test_stale_outcome_falls_back_to_the_logged_failure_list(tmp_path):
    reason = _end_reason_with_outcome(tmp_path, INSTALL_FAILED_TAIL, {
        'status': 'failed', 'at': '2026-11-29T08:00:00Z', 'failed': ['an older run'], 'degraded': []})
    assert reason == ("the Wizard shell / Agent Service did not install, so WizardOS can't be used: "
                      "wizard-ux: pull timed out; wam doctor reported FAIL lines (above)")
    assert 'Re-run' not in reason and 'older run' not in reason


def test_no_outcome_never_reports_the_closing_advice(tmp_path):
    assert 'Re-run' not in _end_reason_with_outcome(tmp_path, INSTALL_FAILED_TAIL, None)
    degraded = ('note: could not set up the nightly update timer\n'
                'WizardOS is installed, but not everything is working:\n'
                '  - wam doctor reported FAIL lines (above)\n'
                "Re-run the same curl command to retry; 'wam doctor' shows the current state.\n")
    reason = _end_reason_with_outcome(tmp_path, degraded, {'status': 'degraded', 'at': '2026-11-30T19:09:00Z',
                                                          'failed': [], 'degraded': ['x']})
    assert reason == 'wam doctor reported FAIL lines (above)'
