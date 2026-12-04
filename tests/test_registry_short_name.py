"""apps.json carries an app's wizard.md `short_name`, the name for tight spots like the bottom bar (wizard-ux#2363)."""
import json
from pathlib import Path

import pytest

from wam import registry


def _build(tmp_path: Path, app_id: str, field: str) -> dict:
    tipi = tmp_path / 'tipi'
    app = tipi / 'apps' / 'wizardapps' / app_id
    app.mkdir(parents=True, exist_ok=True)
    (app / 'wizard.md').write_text(f'---\nid: {app_id}\nname: WizardOS Tracker\nversion: 0.1.0\ntype: view\n'
                                   f'view: {{path: /}}\n{field}---\n')
    row = {'info': {'urn': f'{app_id}:wizardapps'}, 'app': {'status': 'running', 'port': 9300}}
    return registry.build([row], 'wizardapps', '127.0.0.1', tipi)


def test_short_name_reaches_apps_json(tmp_path):
    reg = _build(tmp_path, 'wizardos-tracker', 'short_name: Tracker\n')
    registry.write(reg, tmp_path / 'home')
    entry = json.loads((tmp_path / 'home' / 'apps.json').read_text())['apps'][0]
    assert entry['short_name'] == 'Tracker'
    assert entry['name'] == 'WizardOS Tracker'
    assert registry.public_projection(reg)['apps'][0]['short_name'] == 'Tracker'


def test_spaces_collapse(tmp_path):
    assert _build(tmp_path, 'wizardos-tracker', 'short_name: "  My   Tracker "\n')['apps'][0]['short_name'] == 'My Tracker'


@pytest.mark.parametrize('field', ['', 'short_name:\n', 'short_name: ""\n', 'short_name: "   "\n',
                                   'short_name: A name far too long for any tab\n', 'short_name: [Tracker]\n',
                                   'short_name: 12\n', 'short_name: "Two\\nlines"\n'])
def test_missing_or_malformed_is_left_out_never_the_app(tmp_path, field):
    apps = _build(tmp_path, 'wizardos-tracker', field)['apps']
    assert len(apps) == 1 and apps[0]['name'] == 'WizardOS Tracker'
    assert 'short_name' not in apps[0]


def test_removing_the_declaration_removes_it_on_the_next_write(tmp_path):
    home = tmp_path / 'home'
    registry.write(_build(tmp_path, 'wizardos-tracker', 'short_name: Tracker\n'), home)
    registry.write(_build(tmp_path, 'wizardos-tracker', ''), home)
    assert 'short_name' not in json.loads((home / 'apps.json').read_text())['apps'][0]
