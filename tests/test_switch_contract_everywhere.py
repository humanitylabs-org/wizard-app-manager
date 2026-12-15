"""Every Wizard app ships the Try it switch contract (wizard.app-switches/1, wizard-os docs/APP_SWITCHES.md).

`wam new` starts apps with it; `wam check` warns when a repo's wizard.md lacks it; `wam check --installed` and
`wam doctor` warn about installed apps that serve no switch endpoint.
"""
import importlib.util
import json
import shutil
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from wam import app_switches, builder

REPO = Path(builder.REPO)


def _load(template, tmp_path, monkeypatch):
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.setenv('WIZARD_SWITCHES_DIR', str(tmp_path))
    spec = importlib.util.spec_from_file_location(f'tpl_{template.replace("-", "_")}', REPO / 'templates' / template / 'app/server.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _call(port, path, method='GET', headers=None, body=None):
    req = urllib.request.Request(f'http://127.0.0.1:{port}{path}', method=method, data=body, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b'{}')


OWNER = {'Host': 'box.tail0.ts.net', 'X-Wizard-Switch': '1', 'Tailscale-User-Login': 'owner@example.com',
         'Origin': 'https://box.tail0.ts.net'}


def test_templates_declare_and_serve_the_contract(tmp_path, monkeypatch):
    for template in ('hello-wizard', 'list'):
        text = (REPO / 'templates' / template / 'wizard.md').read_text()
        assert 'contract: wizard.app-switches/1' in text and 'path: /api/switches' in text
        mod = _load(template, tmp_path / template, monkeypatch)
        srv = ThreadingHTTPServer(('127.0.0.1', 0), mod.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        try:
            assert _call(port, '/api/switches', headers=OWNER) == (200, {'contract': 'wizard.app-switches/1', 'switches': []})
            # owner only: no Serve login, a box-local host, a bearer, a foreign origin
            assert _call(port, '/api/switches', headers={k: v for k, v in OWNER.items() if k != 'Tailscale-User-Login'})[0] == 403
            assert _call(port, '/api/switches', headers={**OWNER, 'Host': f'127.0.0.1:{port}'})[0] == 403
            assert _call(port, '/api/switches', headers={**OWNER, 'Authorization': 'Bearer x'})[0] == 403
            post = {**OWNER, 'Content-Type': 'application/json'}
            assert _call(port, '/api/switches', 'POST', {**post, 'Origin': 'https://evil.example'}, b'{"id":"a","on":true}')[0] == 403
            assert _call(port, '/api/switches', 'POST', post, b'{"id":1}')[0] == 400
            assert _call(port, '/api/switches', 'POST', post, b'{"id":"a","on":true}')[0] == 404
            mod.SWITCHES.append({'id': 'a', 'name': 'A', 'description': '', 'default': False, 'reason': 'experimental', 'issues': []})
            code, doc = _call(port, '/api/switches', 'POST', post, b'{"id":"a","on":true}')
            assert code == 200 and doc['switches'][0]['on'] is True and mod.switch_on('a')
        finally:
            srv.shutdown()


def test_an_app_with_an_owner_proof_key_needs_the_signed_proof(tmp_path, monkeypatch):
    # wizard-os#133 (11/12 Nov checks): Host, Origin, Tailscale-User-Login and X-Wizard-Switch are client-set, so any
    # process on the box could flip a switch with them. An app that has the platform owner-proof key accepts only the
    # App Manager's signed proof (spec/OWNER_PROOF.md), which also works on its loopback port.
    from wam import owner_proof
    key = bytes(range(32))
    for template in ('hello-wizard', 'list'):
        kf = tmp_path / f'{template}.key'
        kf.write_bytes(key)
        monkeypatch.setenv('WIZARD_OWNER_PROOF_KEY_FILE', str(kf))
        monkeypatch.setenv('WIZARD_OWNER_PROOF_APP', template)
        mod = _load(template, tmp_path / template, monkeypatch)
        mod.SWITCHES.append({'id': 'a', 'name': 'A', 'description': '', 'default': False, 'reason': 'experimental', 'issues': []})
        srv = ThreadingHTTPServer(('127.0.0.1', 0), mod.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        body = b'{"id":"a","on":true}'
        post = {'X-Wizard-Switch': '1', 'Content-Type': 'application/json'}

        def signed(method, k=key, app=template, path='/api/switches', **extra):
            return {'X-Wizard-Switch': '1', owner_proof.HEADER: owner_proof.sign(k, app, method, path, **extra)}
        try:
            # the forged owner headers that the keyless check accepts are refused here
            assert _call(port, '/api/switches', headers=OWNER)[0] == 403
            assert _call(port, '/api/switches', 'POST', {**OWNER, 'Content-Type': 'application/json'}, body)[0] == 403
            # the App Manager's signed call to the loopback port works
            assert _call(port, '/api/switches', headers=signed('GET'))[0] == 200
            code, doc = _call(port, '/api/switches', 'POST', {**post, **signed('POST')}, body)
            assert code == 200 and doc['switches'][0]['on'] is True
            # wrong key, wrong app, wrong method, wrong target, stale, replayed, two proofs, a bearer: refused
            assert _call(port, '/api/switches', headers=signed('GET', k=b'x' * 32))[0] == 403
            assert _call(port, '/api/switches', headers=signed('GET', app='other'))[0] == 403
            assert _call(port, '/api/switches', 'POST', {**post, **signed('GET')}, body)[0] == 403
            assert _call(port, '/api/switches', headers=signed('GET', path='/x/api/switches'))[0] == 403
            assert _call(port, '/api/switches', headers=signed('GET', now=__import__('time').time() - 120))[0] == 403
            once = signed('GET')
            assert _call(port, '/api/switches', headers=once)[0] == 200
            assert _call(port, '/api/switches', headers=once)[0] == 403
            assert _call(port, '/api/switches', headers={**signed('GET'), 'Authorization': 'Bearer x'})[0] == 403
            assert _call(port, '/api/switches', headers={owner_proof.HEADER: signed('GET')[owner_proof.HEADER]})[0] == 403
            # a key that is named but unreadable never falls back to the header check
            kf.unlink()
            assert _call(port, '/api/switches', headers=OWNER)[0] == 403
            assert _call(port, '/api/switches', headers=signed('GET'))[0] == 403
        finally:
            srv.shutdown()


def test_new_app_has_the_contract_and_check_warns_when_it_goes(tmp_path, monkeypatch):
    monkeypatch.setattr(builder, '_home', lambda: tmp_path)
    src = Path(builder.new_app('switch-probe', tmp_path / 'dev'))
    rule = 'switches: Try it contract declared (wizard.app-switches/1)'
    assert 'contract: wizard.app-switches/1' in (src / 'wizard.md').read_text()
    assert 'wizard_switches_install(Handler)' in (src / 'app/server.py').read_text()
    assert rule not in [r['rule'] for r in builder.check_app(src)['rules'] if not r['ok']]
    md = src / 'wizard.md'
    md.write_text(md.read_text().replace('switches:\n  contract: wizard.app-switches/1\n  path: /api/switches\n', ''))
    out = builder.check_app(src)
    assert rule in [w['rule'] for w in out['warnings']]


def test_missing_lists_installed_apps_without_a_declaration(tmp_path, monkeypatch):
    home, root = tmp_path / 'home', tmp_path / 'runtipi'
    home.mkdir()
    (home / 'app-manager.json').write_text(json.dumps({'runtipi_root': str(root)}))
    apps = [
        {'id': 'has', 'name': 'Has', 'urn': 'has:wizardapps', 'view': {'url': '/has/', 'local': 'http://127.0.0.1:9001'}},
        {'id': 'lacks', 'name': 'Lacks', 'urn': 'lacks:wizardapps', 'view': {'url': '/lacks/', 'local': 'http://127.0.0.1:9002'}},
        {'id': 'headless', 'name': 'Headless', 'urn': 'headless:wizardapps'},
    ]
    (home / 'apps.json').write_text(json.dumps({'apps': apps}))
    for a, extra in (('has', 'switches: /api/switches\n'), ('lacks', ''), ('headless', '')):
        d = root / 'apps/wizardapps' / a
        d.mkdir(parents=True)
        (d / 'wizard.md').write_text(f'---\nid: {a}\nversion: 1.0.0\n{extra}---\n')
    monkeypatch.delenv('RUNTIPI_ROOT', raising=False)
    gaps = app_switches.missing(home)
    assert [g['id'] for g in gaps] == ['lacks'] and 'switches' in gaps[0]['why']


def test_templates_refuse_a_switch_without_a_reason(tmp_path, monkeypatch):
    # DECISIONS #119: a switch exists only for a stated reason; an app made from the template fails its own tests/CI
    # when someone adds one without it.
    for template in ('hello-wizard', 'list'):
        text = (REPO / 'templates' / template / 'app/server.py').read_text()
        assert text.count('SWITCHES = []\n') == 1
        for i, (entry, ok) in enumerate((("{'id': 'x', 'name': 'X', 'reason': 'preference'}", True),
                                         ("{'id': 'x', 'name': 'X'}", False),
                                         ("{'id': 'x', 'name': 'X', 'reason': 'nice'}", False))):
            app = tmp_path / f'{template}-{i}'
            shutil.copytree(REPO / 'templates' / template, app)
            f = app / 'app/server.py'
            f.write_text(text.replace('SWITCHES = []\n', f'SWITCHES = [{entry}]\n'))
            monkeypatch.setenv('DATA_DIR', str(app / 'data'))
            spec = importlib.util.spec_from_file_location(f'tpl_reason_{template.replace("-", "_")}_{i}', f)
            mod = importlib.util.module_from_spec(spec)
            if ok:
                spec.loader.exec_module(mod)
                assert mod.switches_doc()['switches'][0]['reason'] == 'preference'
            else:
                with pytest.raises(ValueError, match=r"'x' states no reason.*DECISIONS 119"):
                    spec.loader.exec_module(mod)


def test_check_installed_warns_about_switches_without_a_reason(monkeypatch, capsys):
    rows = [{'id': 'a:old', 'kind': 'app', 'app': 'a', 'app_name': 'A', 'switch': 'old', 'reason': None},
            {'id': 'a:new', 'kind': 'app', 'app': 'a', 'app_name': 'A', 'switch': 'new', 'reason': 'experimental'}]
    monkeypatch.setattr(app_switches, 'missing', lambda home=None: [])
    monkeypatch.setattr(app_switches, 'listing', lambda home=None: (rows, []))
    assert builder.main(['check', '--installed']) == 0         # a warning, never a failure (older apps grandfathered)
    out = json.loads(capsys.readouterr().out)
    assert [w['rule'] for w in out['warnings']] == ['switches: a:old states a reason (DECISIONS #119)']
    assert out['warnings'][0]['severity'] == 'warning'
