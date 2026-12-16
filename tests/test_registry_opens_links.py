"""apps.json carries an app's wizard.md `opens_links`, the other sites' links it opens itself (wizard-ux#3037)."""
import json
from pathlib import Path

import pytest

from wam import registry


def _build(tmp_path: Path, field: str) -> dict:
    tipi = tmp_path / 'tipi'
    app = tipi / 'apps' / 'wizardapps' / 'wizard-social'
    app.mkdir(parents=True, exist_ok=True)
    (app / 'wizard.md').write_text('---\nid: wizard-social\nname: Wizard Social\nversion: 0.1.0\ntype: view\n'
                                   f'view: {{path: /}}\n{field}---\n')
    row = {'info': {'urn': 'wizard-social:wizardapps'}, 'app': {'status': 'running', 'port': 9197}}
    return registry.build([row], 'wizardapps', '127.0.0.1', tipi)


X = ('opens_links:\n  - match: "https://x.com/*/status/*"\n    open: "/?post={url}"\n'
     '  - match: "https://twitter.com/*/status/*"\n    open: "/?post={url}"\n')


def test_declaration_reaches_apps_json(tmp_path):
    reg = _build(tmp_path, X)
    registry.write(reg, tmp_path / 'home')
    entry = json.loads((tmp_path / 'home' / 'apps.json').read_text())['apps'][0]
    want = [{'match': 'https://x.com/*/status/*', 'open': '/?post={url}'},
            {'match': 'https://twitter.com/*/status/*', 'open': '/?post={url}'}]
    assert entry['opens_links'] == want
    assert registry.public_projection(reg)['apps'][0]['opens_links'] == want


def test_malformed_entries_are_dropped_and_the_rest_kept(tmp_path):
    field = ('opens_links:\n'
             '  - match: "https://*.x.com/*/status/*"\n    open: "/?post={url}"\n'   # * in the host
             '  - match: "ftp://x.com/*"\n    open: "/"\n'                          # not http(s)
             '  - match: "https://x.com/*/status/*"\n    open: "//evil.example/"\n'  # another site
             '  - match: "https://x.com/*/status/*"\n    open: "/../other/"\n'       # leaves the app
             '  - match: "https://x.com/*/status/*"\n    open: "https://evil.example/"\n'
             '  - match: "https://x.com/*/status/*"\n'                                 # no open
             '  - "https://x.com/"\n'
             '  - match: "https://x.com/*/status/*"\n    open: "/?post={url}"\n')
    assert _build(tmp_path, field)['apps'][0]['opens_links'] == [{'match': 'https://x.com/*/status/*', 'open': '/?post={url}'}]


@pytest.mark.parametrize('field', ['', 'opens_links:\n', 'opens_links: []\n', 'opens_links: yes\n',
                                   'opens_links: {match: "https://x.com/*", open: "/"}\n'])
def test_missing_or_malformed_is_left_out_never_the_app(tmp_path, field):
    apps = _build(tmp_path, field)['apps']
    assert len(apps) == 1 and apps[0]['name'] == 'Wizard Social'
    assert 'opens_links' not in apps[0]


def test_at_most_sixteen(tmp_path):
    field = 'opens_links:\n' + ''.join(f'  - match: "https://x.com/{i}/*"\n    open: "/"\n' for i in range(20))
    assert len(_build(tmp_path, field)['apps'][0]['opens_links']) == 16
