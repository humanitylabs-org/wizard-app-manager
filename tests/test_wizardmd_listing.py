"""wizard.md `listing` (same rules as wizard-os tools/check_wizard_md.py rule 8f, wizard-os#1928)."""
import json
import sys

import pytest
from wam import wizardmd

PNG = b'\x89PNG\r\n\x1a\n' + b'\0' * 20
SHOTS = [{'file': 'a.png', 'caption': 'One'}, {'file': 'b.png', 'caption': 'Two'}]
FACTS = [{'q': 'Where it is kept', 'a': 'On your Wizard.'}, {'q': 'What your agent can see', 'a': 'Nothing.'}]
GOOD = {'listing': 1, 'headline': 'What it does.', 'about': ['One paragraph.'], 'screenshots': SHOTS, 'facts': FACTS}


def _failed(tmp_path, doc, picture=PNG, manifest='listing: listing/listing.json\n'):
    folder = tmp_path / 'listing'
    folder.mkdir(exist_ok=True)
    (folder / 'a.png').write_bytes(picture)
    (folder / 'b.png').write_bytes(PNG)
    if doc is not None:
        (folder / 'listing.json').write_text(doc if isinstance(doc, str) else json.dumps(doc))
    (tmp_path / 'wizard.md').write_text('---\nwizard: 0.2\nid: listing-test\ntype: view\n' + manifest + '---\n')
    return [n for n, ok, _ in wizardmd.check(tmp_path) if n.startswith('listing') and not ok]


def test_valid_listing_passes(tmp_path):
    assert _failed(tmp_path, GOOD) == []
    assert _failed(tmp_path, {**GOOD, 'connect': [{'name': 'Mail', 'how': 'Sign in'}]}) == []
    assert _failed(tmp_path, GOOD, manifest='listing: listing/listing.json\npersonal_data: reads your email\n') == []


@pytest.mark.parametrize('doc, picture, rule', [
    (None, PNG, 'listing file exists'),
    ('{"listing": 1,', PNG, 'listing parses as a JSON object'),
    ({**GOOD, 'listing': 2}, PNG, 'listing version is 1'),
    ({**GOOD, 'headline': 'h' * 81}, PNG, 'listing headline is one line of 1-80 chars'),
    ({**GOOD, 'about': []}, PNG, 'listing about is 1-3 paragraphs of 1-400 chars'),
    ({**GOOD, 'screenshots': SHOTS[:1]}, PNG, 'listing has 2-6 screenshots'),
    ({**GOOD, 'screenshots': [SHOTS[0], {'file': 'b.png'}]}, PNG, 'listing screenshot captions are one line of 1-80 chars'),
    ({**GOOD, 'screenshots': [SHOTS[0], {'file': '../b.png', 'caption': 'x'}]}, PNG,
     'listing screenshots exist next to the listing file'),
    (GOOD, b'renamed text', 'listing screenshots are PNG, JPEG or WebP'),
    (GOOD, PNG.ljust(500_000, b'\0'), 'listing screenshots are at most 400 KB'),
    ({**GOOD, 'connect': []}, PNG, 'listing connect is 1-16 items with name (1-40 chars) and how (1-80)'),
    ({**GOOD, 'facts': FACTS * 4}, PNG, 'listing has 2-6 facts with q (1-60 chars) and a (1-320)'),
])
def test_each_broken_case_fails_its_own_rule(tmp_path, doc, picture, rule):
    assert _failed(tmp_path, doc, picture) == [rule]


def test_no_listing_adds_no_rule_and_prints_a_note(tmp_path, monkeypatch, capsys):
    assert _failed(tmp_path, GOOD, manifest='') == []
    monkeypatch.setattr(sys, 'argv', ['wizardmd', str(tmp_path)])
    wizardmd.main()
    assert 'NOTE  no listing: the Store page shows only the summary' in capsys.readouterr().out
