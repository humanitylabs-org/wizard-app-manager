"""wizard-os#1418: a WizardOS update relinks the host Hermes, and the relink refreshes the wizard-os plugin with a copy of
the old one kept aside. An update stopped half-way (reboot, killed update) left that copy behind, and from then on
every `wizard link` refused ("Unfinished plugin refresh ... recover before retrying"), so no update could finish.
The relink now finishes such a refresh itself when the bytes show what happened, and still stops on anything else."""
import shutil
from pathlib import Path

import pytest

from test_link_restart_on_change import cli, homes, linked, ns, relink  # noqa: F401 - pytest fixtures


def plugin_ref(w, hh):
    return (hh / 'plugins' / w.PLUGIN_NAME / 'plugin.yaml').read_text().split('ref: ')[1].strip()


def leftover(w, hh):
    rec = w.link_record()
    return Path(rec['backup']) / 'plugin-before-refresh'


def test_a_copy_cut_short_is_dropped_and_the_update_goes_through(relink):
    w, _, hh, _ = relink
    backup = leftover(w, hh)
    backup.mkdir(parents=True)                       # stopped while copying: an incomplete copy, plugin untouched
    (backup / 'plugin.yaml').write_text('name: wizard-os\n')
    out = w.cmd_link(ns(hh, ref='bbbb'))
    assert out['ok'] and plugin_ref(w, hh) == 'bbbb'
    assert not backup.exists()
    assert w.link_record()['plugin_ref'] == 'bbbb'


def test_an_install_cut_short_is_put_back_then_refreshed(relink):
    w, _, hh, _ = relink
    plugin = hh / 'plugins' / w.PLUGIN_NAME
    backup = leftover(w, hh)
    backup.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(plugin, backup)
    (plugin / 'plugin.yaml').write_text('name: wizard-os\nref: half-writ')   # stopped inside `hermes plugins install`
    (plugin / 'new.py').write_text('x = 1\n')
    out = w.cmd_link(ns(hh, ref='bbbb'))
    assert out['ok'] and plugin_ref(w, hh) == 'bbbb'
    assert not (plugin / 'new.py').exists() and not backup.exists()
    assert w.link_record()['plugin_sha256'] == w.plugin_fingerprint(hh)


def test_a_copy_that_is_not_ours_is_kept_aside_and_the_update_goes_through(relink):
    # wizard-os#1477: a leftover copy that matches nothing used to stop every later update; both it and the changed
    # plugin are now kept aside whole and the release plugin goes in.
    w, _, hh, _ = relink
    plugin = hh / 'plugins' / w.PLUGIN_NAME
    backup = leftover(w, hh)
    backup.mkdir(parents=True)
    (backup / 'plugin.yaml').write_text('name: wizard-os\nref: someone-elses\n')
    (plugin / 'plugin.yaml').write_text('name: wizard-os\nref: owner-edit\n')
    out = w.cmd_link(ns(hh, ref='bbbb'))
    assert out['ok'] and plugin_ref(w, hh) == 'bbbb' and not backup.exists()
    kept = sorted(Path(k) for k in out['plugin_kept'])
    assert [Path(k).name.split('Z-', 1)[1] for k in out['plugin_kept']] == ['unfinished-refresh-copy', 'changed']
    texts = {(k / 'plugin.yaml').read_text() for k in kept}
    assert texts == {'name: wizard-os\nref: someone-elses\n', 'name: wizard-os\nref: owner-edit\n'}


def test_an_old_link_that_cannot_be_attested_is_kept_aside_and_refreshed(relink):
    # wizard-os#1477: an early link has no fingerprint; when its plugin can't be matched to its recorded upstream
    # commit (here: no install metadata at all) the update used to stop for good.
    w, _, hh, _ = relink
    rec = w.link_record()
    rec.pop('plugin_sha256')
    w.save_record(rec)
    out = w.cmd_link(ns(hh, ref='bbbb'))
    assert out['ok'] and plugin_ref(w, hh) == 'bbbb'
    assert (Path(out['plugin_kept'][0]) / 'plugin.yaml').read_text() == 'name: wizard-os\nref: aaaa\n'
    assert w.link_record()['plugin_sha256'] == w.plugin_fingerprint(hh)


def test_a_finished_refresh_records_the_new_plugin_before_dropping_its_copy(relink, monkeypatch):
    # A stop between the two steps then leaves a copy next to a plugin the record already names: dropped next time.
    w, _, hh, _ = relink
    seen = []
    real = shutil.rmtree

    def rmtree(path, *a, **k):
        if str(path).endswith('plugin-before-refresh'):
            seen.append(w.link_record()['plugin_ref'])
        return real(path, *a, **k)
    monkeypatch.setattr(shutil, 'rmtree', rmtree)
    w.cmd_link(ns(hh, ref='bbbb'))
    assert seen == ['bbbb']


def test_an_unattested_old_link_with_a_leftover_copy_is_kept_aside_not_a_crash(relink):
    # Review of wizard-os#1477: an old link with no fingerprint and a leftover copy must not crash on the missing key.
    w, _, hh, _ = relink
    rec = w.link_record()
    rec.pop('plugin_sha256')
    w.save_record(rec)
    backup = leftover(w, hh)
    backup.mkdir(parents=True)
    (backup / 'plugin.yaml').write_text('name: wizard-os\nref: half\n')
    out = w.cmd_link(ns(hh, ref='bbbb'))
    assert out['ok'] and plugin_ref(w, hh) == 'bbbb' and not backup.exists()
    assert len(out['plugin_kept']) == 2
    assert len(w.link_record()['plugin_kept']) == 2
