"""Builder and CI share one canonical style scanner, not two policies."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from wam import builder


def test_generated_app_is_strict_and_template_is_clean(tmp_path):
    app = builder.new_app('strict-style-fixture', tmp_path)
    assert builder.style_rows(app) == []
    css = app / 'web/styles.css'
    css.write_text(css.read_text() + '\n.bad { color: #fff; font-size: 12px; font-family: Arial; }\n')
    rows = builder.style_rows(app)
    assert any(r['severity'] == 'error' and '3 findings' in r['detail'] for r in rows)
    assert not builder.check_app(app)['ok']


def test_legacy_import_warns_but_new_changed_lines_fail(tmp_path):
    app = tmp_path / 'legacy'; app.mkdir()
    css = app / 'app.css'; css.write_text('a{color:#fff}\nb{color:var(--wz-text)}\n')
    assert builder.style_rows(app)[0]['severity'] == 'warning'
    def git(*args): subprocess.run(['git','-C',str(app),*args],check=True,capture_output=True)
    git('init'); git('config','user.name','Test'); git('config','user.email','fixture@example.invalid')
    git('add','.'); git('commit','-m','Baseline')
    css.write_text('a{color:#fff}\nb{font-size:12px}\n')
    rows = builder.style_rows(app)
    assert {r['severity'] for r in rows} == {'warning','error'}


def test_generated_kit_drift_is_an_error(tmp_path):
    app = builder.new_app('drift-style-fixture', tmp_path)
    css = app / 'web/wizard-ui.css'; css.write_text(css.read_text()+'\n/* independent edit */\n')
    rows = builder.style_rows(app)
    assert any(r['severity']=='error' and 'kit-drift' in r['detail'] for r in rows)


def test_installed_checker_ships_its_policy():
    root = Path(__file__).resolve().parents[1]
    assert '"style-policy.json"' in (root / 'pyproject.toml').read_text()
    assert json.loads((root / 'wam/style-policy.json').read_text())['assets']


def _git(root, *args):
    subprocess.run(['git', '-C', str(root), '-c', 'user.name=Test', '-c', 'user.email=fixture@example.invalid', *args],
                   check=True, capture_output=True)


def _published_clone(tmp_path, branch='main'):
    """A clone in the agent's dev folder of a template-made app that shipped with old literal colours and an old kit."""
    app_id = 'shipped-style-fixture'
    origin = builder.new_app(app_id, tmp_path / 'origin')
    for name, extra in (('styles.css', '\n.old { color: #123456; }\n'), ('wizard-ui.css', '\n/* older kit */\n')):
        path = origin / 'web' / name
        path.write_text(path.read_text() + extra)
    _git(origin, 'init', '-b', branch)
    _git(origin, 'add', '-A')
    _git(origin, 'commit', '-m', 'Shipped')
    dev = tmp_path / 'os' / 'dev'
    dev.mkdir(parents=True)
    _git(dev, 'clone', str(origin), app_id)
    return origin, dev / app_id


def _errors(app):
    return [r['detail'] for r in builder.style_rows(app) if r['severity'] == 'error']


@pytest.mark.parametrize('branch', ['main', 'first-release'])
def test_build_link_accepts_an_unchanged_clone_of_a_shipped_app_and_refuses_new_breaks(tmp_path, branch):
    _, app = _published_clone(tmp_path, branch)
    assert builder.build_link(app, tmp_path / 'os', env={})['state'] == 'link'
    css = app / 'web/styles.css'
    css.write_text(css.read_text() + '.new { color: #abcdef; }\n')
    with pytest.raises(ValueError, match='1 findings: web/styles.css:[0-9]+ literal-colour'):
        builder.build_link(app, tmp_path / 'os', env={})
    _git(app, 'commit', '-am', 'A local commit is still not published')
    assert len(_errors(app)) == 1


def test_lines_changed_upstream_after_the_clone_are_not_the_agents(tmp_path):
    origin, app = _published_clone(tmp_path)
    css = origin / 'web/styles.css'
    css.write_text(css.read_text().replace('#123456', 'var(--ink)'))
    _git(origin, 'commit', '-am', 'Upstream cleans up')
    _git(app, 'fetch', 'origin')
    assert _errors(app) == []


def test_new_app_inside_another_repository_stays_strict(tmp_path):
    _, outer = _published_clone(tmp_path)
    app = builder.new_app('nested-style-fixture', outer)
    shutil.rmtree(app / '.git')
    css = app / 'web/styles.css'
    css.write_text(css.read_text() + '\n.bad { color: #fff; }\n')
    _git(outer, 'add', '-A')
    _git(outer, 'commit', '-m', 'Outer repository tracks the draft')
    _git(outer, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
    assert len(_errors(app)) == 1


def test_unpublished_app_stays_strict_after_a_local_commit(tmp_path):
    app = builder.new_app('unpublished-style-fixture', tmp_path)
    css = app / 'web/styles.css'
    css.write_text(css.read_text() + '\n.bad { color: #fff; }\n')
    _git(app, 'init')
    _git(app, 'add', '-A')
    _git(app, 'commit', '-m', 'Draft')
    assert len(_errors(app)) == 1
