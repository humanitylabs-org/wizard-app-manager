"""Ordinary WizardOS updates move an existing box to the approved Hermes on every channel, no switch
(wizard-app-manager#1185, #1210). No real runtime, Agent Service or network is touched."""
import copy
import json
import shutil
from types import SimpleNamespace

import pytest
from wam import cli, feature_switches, hermes_lock, hermes_promotion, quick_update, release_pins, updates, work

LOCK = hermes_lock.load()
OLD = LOCK['previous'][0]
# The first replaced row whose engine differs from the lock's: a row that only moved the recipe (wizard-app-store#107)
# has no mix, its engine with the new recipe is the lock itself.
MIXABLE = next(row for row in LOCK['previous'] if any(row['hermes'].get(k) != LOCK['hermes'].get(k) for k in ('tag', 'commit', 'image')))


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
    state = {'release': release(), 'calls': []}
    monkeypatch.setattr(release_pins, 'load', lambda: state['release'])
    monkeypatch.setattr(cli, 'installed_ids', lambda rt: {'hermes-agent', 'files'})
    # #1210: no box switch is read any more; a box that can't reach its Agent Service / Pages still moves
    monkeypatch.setattr(feature_switches, '_pages', lambda *a, **k: (_ for _ in ()).throw(AssertionError('switch read')))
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


@pytest.mark.parametrize('channel', ['stable', 'latest'])
@pytest.mark.parametrize('automatic', [False, True])
def test_approved_promotion_moves_hermes_on_every_channel_without_the_env_var(box, monkeypatch, automatic, channel):
    monkeypatch.setattr(feature_switches, '_channel', lambda home: channel)
    if automatic:   # Automatic runs the installer with the opt-in blanked (updates.apply / quick_update)
        monkeypatch.setenv('WIZARD_HERMES_PROMOTION', '')
    failed = {}
    assert cli.release_updates(box['c'], box['rt'], failed) == ['hermes-agent', 'files']
    assert not failed
    assert installed(box) == LOCK['agent_recipe']['commit']
    assert ('update', 'hermes-agent', LOCK['promotion']['id']) in box['calls']


def test_frozen_lock_leaves_hermes(box, monkeypatch):
    monkeypatch.setattr(hermes_lock, 'load', lambda path=None: hermes_lock.validate(frozen()))
    assert cli.release_updates(box['c'], box['rt'], {}) == ['files']
    assert installed(box) == OLD['agent_recipe']['commit']


def test_no_promotion_leaves_hermes(box, monkeypatch):
    doc = copy.deepcopy(LOCK)
    doc['promotion'] = None
    monkeypatch.setattr(hermes_lock, 'load', lambda path=None: doc)
    assert cli.release_updates(box['c'], box['rt'], {}) == ['files']
    assert installed(box) == OLD['agent_recipe']['commit']


@pytest.mark.parametrize('which', ['previous', 'mix'])
def test_a_release_not_on_the_approved_pin_leaves_hermes(box, which):
    box['release'] = (release(OLD['hermes'], OLD['agent_recipe']) if which == 'previous'
                      else release(MIXABLE['hermes'], LOCK['agent_recipe']))
    assert cli.release_updates(box['c'], box['rt'], {}) == ['files']
    assert installed(box) == OLD['agent_recipe']['commit']


def test_explicit_opt_in_still_works(box, monkeypatch):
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
    st = {}
    monkeypatch.setattr(feature_switches, '_pages', lambda *a, **k: (_ for _ in ()).throw(AssertionError('switch read')))
    monkeypatch.setattr(quick_update, 'release_doc', lambda v, base=None, **k: (release(), b'') if v else None)
    st['home'] = home
    return st


SERVICE = {'impact': 'service', 'interrupts': 'service', 'parts': ['wizard-ux'], 'reload': True}


def test_update_that_moves_hermes_waits_like_a_hermes_update(status_box):
    out = hermes_promotion.widen(status_box['home'], dict(SERVICE), '9.9.9', None)
    assert out['interrupts'] == 'hermes' and out['impact'] == 'hermes' and 'hermes-agent' in out['parts']


def test_wait_rules_unchanged_when_hermes_current_or_not_promoted(status_box, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(hermes_lock, 'load', lambda path=None: hermes_lock.validate(frozen()))
        assert hermes_promotion.widen(status_box['home'], dict(SERVICE), '9.9.9', None) == SERVICE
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
    monkeypatch.setattr(feature_switches, '_channel', lambda home: 'stable')
    updates.status(status_box['home'])
    monkeypatch.setattr(hermes_lock, 'load', lambda path=None: hermes_lock.validate(frozen()))
    updates.status(status_box['home'])
    assert seen == ['hermes', 'service']


# --- the installer itself waits for agent work (first hop from an App Manager without widen(), Codex P1) ---------

REPLY = {'kind': 'agent', 'name': 'A sub-agent', 'source': 'state.db', 'stops_at': 'hermes'}
UNREADABLE = {'kind': 'unknown', 'name': "Couldn't read Hermes state.db", 'source': 'x', 'stops_at': 'hermes'}
THIS_UPDATE = {'kind': 'task', 'name': 'WizardOS update', 'source': 'installer', 'stops_at': 'service'}


class Clock:
    def __init__(self):
        self.t, self.naps = 0.0, []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.naps.append(s)
        self.t += s


def test_installer_waits_for_agent_work_before_moving_hermes(box, monkeypatch):
    seen = iter([[REPLY], [REPLY], []])
    monkeypatch.setattr(work, 'inventory', lambda home=None, now=None, max_age=10: next(seen, []))
    clock = Clock()
    real = hermes_promotion.wait_for_work
    monkeypatch.setattr(hermes_promotion, 'wait_for_work',
                        lambda c, pid, **k: real(c, pid, sleep=clock.sleep, clock=clock))
    assert cli.release_updates(box['c'], box['rt'], {}) == ['hermes-agent', 'files']
    assert clock.naps == [hermes_promotion.WORK_NAP_S] * 2
    assert installed(box) == LOCK['agent_recipe']['commit']


def test_work_wait_is_bounded_and_ignores_unreadable_sources(monkeypatch):
    monkeypatch.delenv('WIZARD_HERMES_PROMOTION', raising=False)
    c = SimpleNamespace(home=None)
    pid = LOCK['promotion']['id']
    clock = Clock()
    monkeypatch.setattr(work, 'inventory', lambda home=None, now=None, max_age=10: [REPLY])
    assert hermes_promotion.wait_for_work(c, pid, budget=60, nap=20, sleep=clock.sleep, clock=clock) == [REPLY]
    assert clock.t == 60                                     # goes ahead after the budget
    clock = Clock()
    monkeypatch.setattr(work, 'inventory', lambda home=None, now=None, max_age=10: [UNREADABLE, THIS_UPDATE])
    assert hermes_promotion.wait_for_work(c, pid, sleep=clock.sleep, clock=clock) == [] and clock.naps == []
    monkeypatch.setattr(work, 'inventory', lambda home=None, now=None, max_age=10: [REPLY])
    monkeypatch.setenv('WIZARD_HERMES_PROMOTION', pid)      # the operator's explicit opt-in: unchanged, no wait
    assert hermes_promotion.wait_for_work(c, pid, sleep=clock.sleep, clock=clock) == [] and clock.naps == []
    assert hermes_promotion.wait_for_work(c, None, sleep=clock.sleep, clock=clock) == []
