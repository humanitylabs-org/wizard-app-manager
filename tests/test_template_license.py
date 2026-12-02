"""New apps are MIT (wizard-app-manager#1245; James's licensing decision of 21 Oct 2026: MIT for all code we write).

`wam new` copies templates/hello-wizard, so whatever license the template carries is the license of every new app.
This repo itself stays GPL-3.0 (a Runtipi fork); only the template, its skills and the wizard-builder skill change.
"""
import json
from pathlib import Path

import pytest

from wam import builder, wizardmd

REPO = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('kind', ['hello', 'list'])
def test_wam_new_makes_an_mit_app_that_checks_clean(tmp_path, kind):
    root = builder.new_app('chore-list', tmp_path, 'a chore list', name='Chore List', kind=kind)
    lic = (root / 'LICENSE').read_text()
    assert lic.startswith('MIT License') and 'Copyright (c) 2026 Humanity Labs' in lic
    assert 'GNU GENERAL PUBLIC LICENSE' not in lic
    assert wizardmd.front_matter((root / 'wizard.md').read_text())['license'] == 'MIT'
    assert wizardmd.front_matter((root / 'skill/SKILL.md').read_text())['license'] == 'MIT'
    assert json.loads((root / 'appearance-provenance.json').read_text())['license'] == 'MIT'
    notice = (root / 'NOTICE.md').read_text()
    assert 'MIT License' in notice and 'GPL-3.0-only' not in notice
    report = builder.check_app(root, proposal=True)
    assert report['ok'], report
    assert not any('licen' in json.dumps(w).lower() for w in report.get('warnings', []))


def test_no_template_or_builder_skill_says_gpl():
    files = [p for d in ('templates', 'system-skills/wizard-builder') for p in (REPO / d).rglob('*')
             if p.is_file() and p.suffix in {'.md', '.json', ''} and p.name != 'docker-compose.yml']
    assert files
    for p in files:
        text = p.read_text(errors='replace')
        assert 'GPL-3.0' not in text and 'GNU GENERAL PUBLIC' not in text, p
    assert wizardmd.front_matter((REPO / 'system-skills/wizard-builder/SKILL.md').read_text())['license'] == 'MIT'


def test_this_repo_stays_gpl():
    assert 'GNU GENERAL PUBLIC LICENSE' in (REPO / 'LICENSE').read_text()
