"""Ordinary WizardOS updates move an existing box to the approved Hermes behind wizard/hermes-promotion-updates
(wizard-app-manager#1185). No real runtime, Agent Service or network is touched."""
import copy
import json
import shutil
from types import SimpleNamespace

import pytest
from wam import cli, feature_switches, hermes_lock, hermes_promotion, quick_update, release_pins, updates

LOCK = hermes_lock.load()
OLD = LOCK['previous'][0]


def release(hermes=None, recipe=None):
    h, r = hermes or LOCK['hermes'], recipe or LOCK['agent_recipe']
    return {'version': '9.9.9', 'hermes': {k: h[k] for k in ('tag', 'commit', 'image')},
            'default_apps': {'agent': {k: r[k] for k in ('app', 'repo', 'commit', 'index_version')},
                             'files': {'app': 'files', 'repo': 'example/files', 'commit': 'b' * 40}}}


def frozen():
    doc = copy.deepcopy(LOCK)
    doc['state'], doc['promotion'] = 'frozen', None
    return doc


def package(base, commit, version, repo):
    base.mkdir(parents=True, exist_ok=True)
    (base / '.wizard-commit').write_text(commit + '\n')
    (base / '.wizard-source').write_text(json.dumps({'repo': repo}))
    (base / 'wizard.md').write_text(f'---\nid: {base.name}\nversion: {version}\n---\n')
    (base / 'config.json').write_text(json.dumps({'version': version, 'form_fields': []}))


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A box whose hermes-agent runs the older recipe; the release pins the lock's approved one."""
    monkeypatch.delenv('WIZARD_HERMES_PROMOTION', raising=False)
    state = {'release': release(), 'switch': True, 'calls': []}
    monkeypatch.setattr(release_pins, 'load', lambda: state['release'])
    monkeypatch.setattr(cli, 'installed_ids', lambda rt: {'hermes-agent', 'files'})
    monkeypatch.setattr(hermes_promotion, 'switch_state',
                        lambda home=None, timeout=10: state['calls'].append(('switch', hermes_promotion.SWITCH))
                        or state['switch'])
    package(tmp_path / 'apps' / cli.STORE / 'hermes-agent', OLD['agent_recipe']['commit'],
            OLD['agent_recipe']['index_version'], OLD['agent_recipe']['repo'])
    package(tmp_path / 'apps' / cli.STORE / 'files', 'a' * 40, '0.1.0', 'example/files')

    def prepare(c, app, **k):
        row = next(r for r in state['release']['default_apps'].values() if r['app'] == app)
        package(tmp_path / 'repos' / cli.STORE / 'apps' / app, row['commit'], row.get('index_version', '0.2.0'),
                row['repo'])
        return {'id': app}
    monkeypatch.setattr(cli, 'resolve_any', prepare)

    def inner(c, app, backup=True, timeout=None, allow_host_access=False, settings=None, promotion=None):
        if app == 'hermes-agent':   # the real gate _app_update runs before it touches anything
            try:
                hermes_promotion.authorize(promotion)
            except ValueError as e:
                raise SystemExit(str(e)) from None
        state['calls'].append(('update', app, promotion))
        shutil.copytree(tmp_path / 'repos' / cli.STORE / 'apps' / app, tmp_path / 'apps' / cli.STORE / app,
                        dirs_exist_ok=True)
        return {'status': 'running'}
    monkeypatch.setattr(cli, '_app_update', inner)
    rt = SimpleNamespace(app=lambda urn: {'app': {'status': 'running', 'config': {}}}, req=lambda *a, **k: None)
    c = SimpleNamespace(runtipi=lambda: rt, runtipi_root=tmp_path, home=tmp_path / 'home')
    state.update(c=c, rt=rt, root=tmp_path)
    return state


def installed(box, app='hermes-agent'):
    return (box['root'] / 'apps' / cli.STORE / app / '.wizard-commit').read_text().strip()


@pytest.mark.parametrize('automatic', [False, True])
def test_approved_promotion_moves_hermes_without_the_env_var(box, monkeypatch, automatic):
    if automatic:   # Automatic runs the installer with the opt-in blanked (updates.apply / quick_update)
        monkeypatch.setenv('WIZARD_HERMES_PROMOTION', '')
    failed = {}
    assert cli.release_updates(box['c'], box['rt'], failed) == ['hermes-agent', 'files']
    assert not failed
    assert installed(box) == LOCK['agent_recipe']['commit']
    assert ('update', 'hermes-agent', LOCK['promotion']['id']) in box['calls']
    assert ('switch', hermes_promotion.SWITCH) in box['calls']


def test_switch_off_keeps_todays_behaviour(box):
    box['switch'] = False
    assert cli.release_updates(box['c'], box['rt'], {}) == ['files']
    assert installed(box) == OLD['agent_recipe']['commit']


def test_frozen_lock_leaves_hermes_and_never_asks_the_switch(box, monkeypatch):
    monkeypatch.setattr(hermes_lock, 'load', lambda path=None: hermes_lock.validate(frozen()))
    assert cli.release_updates(box['c'], box['rt'], {}) == ['files']
    assert installed(box) == OLD['agent_recipe']['commit']
    assert ('switch', hermes_promotion.SWITCH) not in box['calls']


@pytest.mark.parametrize('which', ['previous', 'mix'])
def test_a_release_not_on_the_approved_pin_leaves_hermes(box, which):
    box['release'] = (release(OLD['hermes'], OLD['agent_recipe']) if which == 'previous'
                      else release(OLD['hermes'], LOCK['agent_recipe']))
    assert cli.release_updates(box['c'], box['rt'], {}) == ['files']
    assert installed(box) == OLD['agent_recipe']['commit']


def test_explicit_opt_in_still_works_with_the_switch_off(box, monkeypatch):
    box['switch'] = False
    monkeypatch.setenv('WIZARD_HERMES_PROMOTION', LOCK['promotion']['id'])
    assert cli.release_updates(box['c'], box['rt'], {}) == ['hermes-agent', 'files']


def test_app_update_takes_only_the_locks_own_promotion(monkeypatch):
    monkeypatch.delenv('WIZARD_HERMES_PROMOTION', raising=False)
    reached = []
    c = SimpleNamespace(runtipi=lambda: reached.append(1) or (_ for _ in ()).throw(RuntimeError('reached runtime')))
    with pytest.raises(RuntimeError, match='reached runtime'):
        cli._app_update(c, 'hermes-agent', promotion=LOCK['promotion']['id'])
    for bad in (None, '', 'hermes-v9.9.9'):
        with pytest.raises(SystemExit, match='paused'):
            cli._app_update(c, 'hermes-agent', promotion=bad)
    monkeypatch.setattr(hermes_lock, 'load', lambda path=None: hermes_lock.validate(frozen()))
    with pytest.raises(SystemExit, match='paused'):
        cli._app_update(c, 'hermes-agent', promotion=LOCK['promotion']['id'])
    assert reached == [1]


def test_runtime_client_sends_the_handed_over_promotion(monkeypatch):
    from wam.runtipi import Runtipi
    monkeypatch.delenv('WIZARD_HERMES_PROMOTION', raising=False)
    client = object.__new__(Runtipi)
    calls = []
    monkeypatch.setattr(client, 'req', lambda *a, **kw: calls.append(a))
    client.update('hermes-agent:wizardapps', promotion=LOCK['promotion']['id'])
    assert calls[-1][2] == {'performBackup': True, 'hermesPromotion': LOCK['promotion']['id']}
    with pytest.raises(ValueError, match='paused'):
        client.update('hermes-agent:wizardapps', promotion='hermes-v9.9.9')
    assert len(calls) == 1


def test_promoted_needs_the_exact_hermes_and_recipe():
    assert hermes_lock.promoted(release(), LOCK) == LOCK['promotion']['id']
    assert hermes_lock.promoted(release(), frozen()) is None
    assert hermes_lock.promoted(release(OLD['hermes'], OLD['agent_recipe']), LOCK) is None
    no_agent = release()
    del no_agent['default_apps']['agent']
    assert hermes_lock.promoted(no_agent, LOCK) is None
    no_hermes = release()
    del no_hermes['hermes']
    assert hermes_lock.promoted(no_hermes, LOCK) is None
    assert hermes_lock.promoted(None, LOCK) is None


# --- running work: the update counts as touching Hermes -------------------------------------------------------

@pytest.fixture
def status_box(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    (home / 'apps.json').write_text(json.dumps({'apps': [{'id': 'hermes-agent',
                                                          'commit': OLD['agent_recipe']['commit']}]}))
    st = {'switch': True}
    monkeypatch.setattr(hermes_promotion, 'switch_state', lambda home=None, timeout=10: st['switch'])
    monkeypatch.setattr(quick_update, 'release_doc', lambda v, base=None, **k: (release(), b'') if v else None)
    st['home'] = home
    return st


SERVICE = {'impact': 'service', 'interrupts': 'service', 'parts': ['wizard-ux'], 'reload': True}


def test_update_that_moves_hermes_waits_like_a_hermes_update(status_box):
    out = hermes_promotion.widen(status_box['home'], dict(SERVICE), '9.9.9', None)
    assert out['interrupts'] == 'hermes' and out['impact'] == 'hermes' and 'hermes-agent' in out['parts']


def test_wait_rules_unchanged_when_switch_off_or_hermes_current(status_box):
    status_box['switch'] = False
    assert hermes_promotion.widen(status_box['home'], dict(SERVICE), '9.9.9', None) == SERVICE
    status_box['switch'] = True
    (status_box['home'] / 'apps.json').write_text(json.dumps({'apps': [{'id': 'hermes-agent',
                                                                        'commit': LOCK['agent_recipe']['commit']}]}))
    assert hermes_promotion.widen(status_box['home'], dict(SERVICE), '9.9.9', None) == SERVICE
    (status_box['home'] / 'apps.json').write_text(json.dumps({'apps': []}))   # host Hermes: no app to move
    assert hermes_promotion.widen(status_box['home'], dict(SERVICE), '9.9.9', None) == SERVICE


def test_status_waits_for_agent_work_before_a_hermes_move(status_box, monkeypatch):
    monkeypatch.setenv('WIZARD_OS_HOME', str(status_box['home']))
    monkeypatch.setattr(updates, 'installed', lambda home=None: '9.9.8')
    monkeypatch.setattr(updates, 'latest', lambda base=None, **k: '9.9.9')
    monkeypatch.setattr(updates, 'impact_of', lambda *a, **k: dict(SERVICE))
    seen = []
    monkeypatch.setattr(updates, '_waiting_for', lambda home, imp: seen.append(imp and imp['interrupts']) or [])
    updates.status(status_box['home'])
    status_box['switch'] = False
    updates.status(status_box['home'])
    assert seen == ['hermes', 'service']


def test_unknown_switch_never_moves_hermes_but_keeps_the_work_gate(box, status_box):
    box['switch'] = status_box['switch'] = None              # Agent Service / Pages not answering
    assert cli.release_updates(box['c'], box['rt'], {}) == ['files']
    assert installed(box) == OLD['agent_recipe']['commit']
    # Codex P1: the installer may read it later and move Hermes, so the work gate holds already
    assert hermes_promotion.widen(status_box['home'], dict(SERVICE), '9.9.9', None)['interrupts'] == 'hermes'


class FakePages:
    def __init__(self, doc=None, error=None):
        self.doc, self.error = doc, error

    def get(self):
        if self.error:
            raise self.error
        return self.doc, None


@pytest.mark.parametrize('channel,pages,want', [
    ('stable', FakePages({'version': 1, 'tweaks': {hermes_promotion.SWITCH: {'on': True, 'at': 1}}}), False),
    ('latest', FakePages({'version': 1, 'tweaks': {hermes_promotion.SWITCH: {'on': True, 'at': 1}}}), True),
    ('latest', FakePages({'version': 1}), False),                      # look.json without it (or 404): off
    ('latest', FakePages(feature_switches.UNREADABLE), None),
    ('latest', FakePages(error=feature_switches.SwitchError('no service', 503)), None),
])
def test_switch_state_reads_off_on_and_unknown(monkeypatch, tmp_path, channel, pages, want):
    monkeypatch.setattr(feature_switches, '_channel', lambda home: channel)
    monkeypatch.setattr(feature_switches, '_pages', lambda home, timeout=10: pages)
    assert hermes_promotion.switch_state(tmp_path) is want
    assert hermes_promotion.switch_on(tmp_path) is (want is True)
