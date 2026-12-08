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


def test_a_copy_that_is_not_ours_is_still_kept_and_the_link_stops(relink):
    w, _, hh, _ = relink
    plugin = hh / 'plugins' / w.PLUGIN_NAME
    backup = leftover(w, hh)
    backup.mkdir(parents=True)
    (backup / 'plugin.yaml').write_text('name: wizard-os\nref: someone-elses\n')
    (plugin / 'plugin.yaml').write_text('name: wizard-os\nref: owner-edit\n')
    with pytest.raises(w.Fail, match='Unfinished plugin refresh'):
        w.cmd_link(ns(hh, ref='bbbb'))
    assert (backup / 'plugin.yaml').read_text().endswith('someone-elses\n')
    assert plugin_ref(w, hh) == 'owner-edit'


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
