import fcntl
import functools
import hashlib
import io
import os
import json
import random
import struct
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from wam import apk_sig, cli, phone_sync as ps


# ---- Real v2/v3-signed APKs for the tests, built in pure Python with throwaway keys (no key is committed). ----

def _prime(rng, bits):
    while True:
        n = rng.getrandbits(bits) | (1 << (bits - 1)) | (1 << (bits - 2)) | 1
        if all(n % p for p in (3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37)) and all(
                _mr(n, rng.randrange(2, n - 2)) for _ in range(24)):
            return n


def _mr(n, a):
    d, r = n - 1, 0
    while d % 2 == 0:
        d, r = d // 2, r + 1
    x = pow(a, d, n)
    if x in (1, n - 1):
        return True
    for _ in range(r - 1):
        x = pow(x, 2, n)
        if x == n - 1:
            return True
    return False


def _tlv(tag, value):
    n = len(value)
    head = bytes([n]) if n < 0x80 else bytes([0x80 | ((n.bit_length() + 7) // 8)]) + n.to_bytes((n.bit_length() + 7) // 8, 'big')
    return bytes([tag]) + head + value


def _int(v):
    b = v.to_bytes(v.bit_length() // 8 + 1, 'big')
    return _tlv(0x02, b)


@functools.lru_cache(maxsize=None)
def _key(seed):
    """(n, e, d, certificate DER) for a deterministic throwaway 2048-bit RSA key."""
    rng, e = random.Random(seed), 65537
    while True:
        p, q = _prime(rng, 1024), _prime(rng, 1024)
        phi = (p - 1) * (q - 1)
        if p != q and phi % e:
            break
    n, d = p * q, pow(e, -1, phi)
    rsa_alg = _tlv(0x30, _tlv(0x06, apk_sig.RSA_OID) + b'\x05\x00')
    spki = _tlv(0x30, rsa_alg + _tlv(0x03, b'\x00' + _tlv(0x30, _int(n) + _int(e))))
    name = _tlv(0x30, _tlv(0x31, _tlv(0x30, _tlv(0x06, bytes.fromhex('550403')) + _tlv(0x0c, seed.encode()))))
    validity = _tlv(0x30, _tlv(0x17, b'260101000000Z') + _tlv(0x17, b'510101000000Z'))
    sig_alg = _tlv(0x30, _tlv(0x06, bytes.fromhex('2a864886f70d01010b')) + b'\x05\x00')
    tbs = _tlv(0x30, _tlv(0xa0, _int(2)) + _int(1) + sig_alg + name + validity + name + spki)
    return n, e, d, _tlv(0x30, tbs + sig_alg + _tlv(0x03, b'\x00' + b'\x01' * 256)), spki


def _sign(key, message):
    n, _e, d = key[:3]
    k = (n.bit_length() + 7) // 8
    digest = apk_sig.DIGEST_INFO[0x0103] + hashlib.sha256(message).digest()
    em = b'\x00\x01' + b'\xff' * (k - len(digest) - 3) + b'\x00' + digest
    return pow(int.from_bytes(em, 'big'), d, n).to_bytes(k, 'big')


def _lp(b):
    return struct.pack('<I', len(b)) + b


def build_apk(seed='wizardos-test', *, cert_seed=None, schemes=('v2', 'v3'), payload=b'classes.dex bytes', outer_sdk=None):
    """A small APK signed with key `seed`; cert_seed puts another key's certificate in the signed data."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        z.writestr('AndroidManifest.xml', b'manifest')
        z.writestr('classes.dex', payload)
    raw = buf.getvalue()
    eocd = raw.rfind(b'PK\x05\x06')
    cd_off = struct.unpack_from('<I', raw, eocd + 16)[0]
    entries, cd, end = raw[:cd_off], raw[cd_off:eocd], raw[eocd:]
    chunks = [hashlib.sha256(b'\xa5' + struct.pack('<I', len(x)) + x).digest() for x in (entries, cd, end) if x]
    content = hashlib.sha256(b'\x5a' + struct.pack('<I', len(chunks)) + b''.join(chunks)).digest()
    key, cert = _key(seed), _key(cert_seed or seed)[3]
    pairs = b''
    for scheme in schemes:
        pid = {'v2': 0x7109871a, 'v3': 0xf05368c0}[scheme]
        sdk = struct.pack('<II', 24, 0x7fffffff) if scheme == 'v3' else b''
        signed = _lp(_lp(struct.pack('<I', 0x0103) + _lp(content))) + _lp(_lp(cert)) + sdk + _lp(b'')
        signer = _lp(signed) + ((outer_sdk if outer_sdk is not None else sdk) if scheme == 'v3' else b'') + _lp(_lp(struct.pack('<I', 0x0103) + _lp(_sign(key, signed)))) + _lp(_key(cert_seed or seed)[4])
        value = _lp(_lp(signer))
        pairs += struct.pack('<QI', len(value) + 4, pid) + value
    size = len(pairs) + 8 + 16
    block = struct.pack('<Q', size) + pairs + struct.pack('<Q', size) + apk_sig.MAGIC
    end = end[:16] + struct.pack('<I', cd_off + len(block)) + end[20:]
    return entries + block + cd + end


def _signed_digest(seed='wizardos-test'):
    return hashlib.sha256(_key(seed)[3]).hexdigest()


@pytest.fixture
def mirror(tmp_path, monkeypatch):
    home, root = tmp_path / 'home', tmp_path / 'runtipi'
    home.mkdir()
    (home / 'release.json').write_text(json.dumps({'status': 'pinned', 'release': '0.3.40'}))
    # For everyone unless a test picks For testers: the default (latest, wizard-os#1672) would read GitHub's list.
    (home / 'updates.json').write_text(json.dumps({'channel': 'stable'}))
    # The fixture APK is really signed by a throwaway "WizardOS" key; SIGNER pins that key's certificate.
    monkeypatch.setattr(ps, 'SIGNER', _signed_digest())
    state = {'apk': build_apk(), 'hits': [], 'status': 200, 'redirect': False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            state['hits'].append(self.path)
            if self.path == '/latest.json':
                body = json.dumps(state['pointer']).encode()
                self.send_response(state['status'])
            elif self.path == '/release.json':
                body = json.dumps(state.get('release')).encode()
                self.send_response(200 if state.get('release') else 404)
            elif self.path in ('/releases', '/tester.json') and state.get(self.path[1:]) is not None:
                body = json.dumps(state[self.path[1:]]).encode()
                self.send_response(200)
            elif self.path == '/tester.apk':
                body = state['tester_apk']
                self.send_response(200)
            elif self.path in ('/good.json', '/good.apk') and 'good.apk' in state:
                body = json.dumps(state['good.json']).encode() if self.path.endswith('json') else state['good.apk']
                self.send_response(200)
            elif self.path == '/redirect.apk':
                self.send_response(302); self.send_header('Location', '/phone.apk'); self.end_headers(); return
            else:
                body = state['apk']
                self.send_response(200)
            self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    origin = f'http://127.0.0.1:{server.server_port}'
    state['pointer'] = {'app': 'ai.wizards.os', 'versionCode': 78, 'versionName': '0.10.14',
                        'sha256': hashlib.sha256(state['apk']).hexdigest(), 'bytes': len(state['apk']),
                        'signer': ps.SIGNER, 'asset_url': origin + '/phone.apk', 'notes': 'Fixture release',
                        'min_box_snapshot': '0.3.40', 'source_commit': 'a' * 40}
    state.update(home=home, root=root, feed=root / 'app-data/wizard-os/phone', url=origin + '/latest.json')
    state['run'] = lambda: ps.sync(home, root, pointer_url=state['url'], fixture=True)
    yield SimpleNamespace(**state, state=state)
    server.shutdown(); server.server_close(); thread.join()


def test_mirror_idempotent_and_relative_feed(mirror):
    m = mirror
    assert m.run() == 'updated:versionCode=78'
    feed = json.loads((m.feed / 'latest.json').read_text())
    assert feed == {k: m.pointer[k] for k in ('app', 'versionCode', 'versionName', 'bytes', 'sha256', 'signer', 'notes')} | {
        'version': '0.10.14', 'url': 'wizard-os-0.10.14.apk'}
    apk = m.feed / feed['url']
    assert apk.read_bytes() == m.apk
    assert apk.stat().st_mode & 0o777 == 0o644
    assert m.feed.stat().st_mode & 0o777 == 0o755
    assert m.run() == 'unchanged'
    assert m.state['hits'].count('/phone.apk') == 1


def test_tampered_sha_rejected(mirror):
    mirror.pointer['sha256'] = '0' * 64
    assert mirror.run() == 'skipped:unavailable_or_invalid'
    assert not (mirror.feed / 'latest.json').exists()
    assert list(mirror.feed.glob('*.apk')) == []
    assert list(mirror.feed.glob('.phone-*')) == []


def test_pointer_404_noop(mirror):
    mirror.state['status'] = 404
    assert mirror.run() == 'skipped:pointer_404'
    assert not mirror.feed.exists()


@pytest.mark.parametrize('installed', ['0.3.39', '0.3.40-rc.1', None])
def test_min_snapshot_gate(mirror, installed):
    (mirror.home / 'release.json').write_text(json.dumps({'status': 'pinned', 'release': installed}))
    assert mirror.run() == 'skipped:min_box_snapshot'
    assert not mirror.feed.exists()
    assert mirror.state['hits'] == ['/latest.json']


def test_never_downgrades(mirror):
    assert mirror.run() == 'updated:versionCode=78'
    before = (mirror.feed / 'latest.json').read_bytes()
    mirror.pointer['versionCode'] = 77
    assert mirror.run() == 'skipped:no_downgrade'
    assert (mirror.feed / 'latest.json').read_bytes() == before
    assert mirror.state['hits'].count('/phone.apk') == 1


def test_invalid_new_release_preserves_old(mirror):
    assert mirror.run() == 'updated:versionCode=78'
    before = (mirror.feed / 'latest.json').read_bytes()
    mirror.pointer.update(versionCode=79, versionName='0.10.15', sha256='0' * 64)
    assert mirror.run() == 'skipped:unavailable_or_invalid'
    assert (mirror.feed / 'latest.json').read_bytes() == before
    assert list(p.name for p in mirror.feed.glob('*.apk')) == ['wizard-os-0.10.14.apk']


def test_upgrade_cleans_only_superseded_apks(mirror):
    assert mirror.run() == 'updated:versionCode=78'
    (mirror.feed / 'keep.txt').write_text('owner file')
    mirror.pointer.update(versionCode=79, versionName='0.10.15')
    assert mirror.run() == 'updated:versionCode=79'
    assert list(p.name for p in mirror.feed.glob('*.apk')) == ['wizard-os-0.10.15.apk']
    assert (mirror.feed / 'keep.txt').exists()


def test_corrupt_local_apk_repaired(mirror):
    assert mirror.run() == 'updated:versionCode=78'
    (mirror.feed / 'wizard-os-0.10.14.apk').write_bytes(b'corrupt')
    assert mirror.run() == 'updated:versionCode=78'
    assert (mirror.feed / 'wizard-os-0.10.14.apk').read_bytes() == mirror.apk


def test_immutable_apk_collision_rejected(mirror):
    assert mirror.run() == 'updated:versionCode=78'
    mirror.pointer.update(versionCode=79, sha256='0' * 64)
    assert mirror.run() == 'skipped:unavailable_or_invalid'
    assert (mirror.feed / 'wizard-os-0.10.14.apk').read_bytes() == mirror.apk


def test_github_style_redirect_followed(mirror):
    mirror.pointer['asset_url'] = mirror.url.replace('/latest.json', '/redirect.apk')
    assert mirror.run() == 'updated:versionCode=78'
    assert '/redirect.apk' in mirror.state['hits'] and '/phone.apk' in mirror.state['hits']


@pytest.mark.parametrize('key,value', [('app', 'other.app'), ('versionCode', True), ('versionCode', -1),
                                      ('bytes', ps.MAX_APK + 1), ('sha256', 'bad'), ('signer', '0' * 64),
                                      ('source_commit', 'bad'), ('versionName', '../bad'),
                                      ('min_box_snapshot', 'bad'), ('notes', []),
                                      ('asset_url', 'https://evil.test/app.apk')])
def test_pointer_field_validation(mirror, key, value):
    mirror.pointer[key] = value
    assert mirror.run() == 'skipped:unavailable_or_invalid'
    assert not mirror.feed.exists()


def test_small_pointer_cap(mirror, monkeypatch):
    monkeypatch.setattr(ps, 'MAX_POINTER', 16)
    assert mirror.run() == 'skipped:unavailable_or_invalid'
    assert not mirror.feed.exists()


def test_actual_size_mismatch(mirror):
    mirror.pointer['bytes'] += 1
    assert mirror.run() == 'skipped:unavailable_or_invalid'
    assert not (mirror.feed / 'latest.json').exists()
    assert list(mirror.feed.glob('*.apk')) == []


def test_offline_is_successful_noop(mirror):
    assert ps.sync(mirror.home, mirror.root, pointer_url='http://127.0.0.1:1/latest.json', fixture=True) == 'skipped:unavailable_or_invalid'


def test_timer_always_enabled_even_check_mode(mirror, tmp_path):
    (mirror.home / 'maintain.json').write_text('{"mode":"check"}')
    (mirror.home / 'updates.json').write_text('{"mode":"ask"}')
    calls = []
    def runner(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0)
    units = tmp_path / 'units'
    assert ps.ensure_timer(mirror.home, mirror.root, unit_dir=units, runner=runner) == 'timer:wizard-phone-sync.timer'
    timer = (units / 'wizard-phone-sync.timer').read_text()
    service = (units / 'wizard-phone-sync.service').read_text()
    assert 'OnCalendar=hourly' in timer and 'Persistent=true' in timer
    assert ' phone-sync\n' in service and 'maintain' not in service and '--apply' not in service
    assert f'RUNTIPI_ROOT={mirror.root}' in service and f'WIZARD_OS_HOME={mirror.home}' in service
    assert calls == [['systemctl', '--user', 'daemon-reload'], ['systemctl', '--user', 'enable', '--now', 'wizard-phone-sync.timer']]
    assert json.loads((mirror.home / 'updates.json').read_text()) == {'mode': 'ask'}


def test_cli_one_line_exit_zero_on_noop(mirror, monkeypatch, capsys):
    monkeypatch.setattr(cli, 'Config', lambda: SimpleNamespace(home=mirror.home, runtipi_root=mirror.root))
    monkeypatch.setattr(ps, 'run', lambda *a: 'skipped:pointer_404')
    assert cli.main(['phone-sync']) == 0
    assert capsys.readouterr().out == 'phone-sync skipped:pointer_404\n'


def test_install_wires_timer_independently():
    text = (Path(__file__).parents[1] / 'install.sh').read_text()
    assert 'RUNTIPI_ROOT="$RUNTIPI_ROOT" "$HOME/.local/bin/wam" phone-sync --ensure-timer' in text


def test_publication_orders_apk_before_feed(mirror, monkeypatch):
    original = ps._atomic_json
    def publish(path, value):
        assert (path.parent / value['url']).read_bytes() == mirror.apk
        assert not path.exists()
        return original(path, value)
    monkeypatch.setattr(ps, '_atomic_json', publish)
    assert mirror.run() == 'updated:versionCode=78'


def test_overlapping_runs_skip(mirror):
    mirror.feed.mkdir(parents=True)
    with (mirror.feed / '.sync.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert mirror.run() == 'skipped:busy'
    assert mirror.state['hits'] == ['/latest.json']


def test_restrictive_umask_still_publishes_readable_files(mirror):
    mask = os.umask(0o077)
    try:
        assert mirror.run() == 'updated:versionCode=78'
    finally:
        os.umask(mask)
    assert mirror.feed.parent.stat().st_mode & 0o777 == 0o755
    assert mirror.feed.stat().st_mode & 0o777 == 0o755
    for name in ['latest.json', 'wizard-os-0.10.14.apk']:
        assert (mirror.feed / name).stat().st_mode & 0o777 == 0o644


def test_production_asset_contract(mirror):
    pointer = dict(mirror.pointer, asset_url='https://github.com/humanitylabs-org/wizard-ux/releases/download/android-v0.10.14/wizard-os-0.10.14.apk')
    assert ps.validate(pointer) == pointer
    with pytest.raises(ValueError):
        ps.validate(mirror.pointer)


def test_default_pointer_is_public_mirror_beside_box_snapshots():
    # wizard-os is private: a pointer there 404s on every box (regression, 31 Oct 2026).
    from wam import updates
    assert ps.POINTER == updates.RELEASE_BASE + '/phone/latest.json'


def test_published_mirror_pointer_validates():
    import json
    pointer = json.loads((Path(__file__).resolve().parents[1] / 'releases/phone/latest.json').read_text())
    assert ps.validate(pointer)['app'] == 'ai.wizards.os'


# wizard-ux#1399: CI publishes android-v<version> on wizard-ux but cannot edit the mirror pointer, so boxes also
# read the newest release's phone.json and mirror whichever valid release is newest.
def _release(m, code, name, **extra):
    m.state['release'] = dict(m.pointer, versionCode=code, versionName=name, **extra)
    return lambda: ps.sync(m.home, m.root, pointer_url=m.url, release_url=m.url.replace('/latest.json', '/release.json'), fixture=True)


def test_newer_ci_release_is_mirrored_over_stale_pointer(mirror):
    run = _release(mirror, 98, '0.10.34')
    assert run() == 'updated:versionCode=98'
    feed = json.loads((mirror.feed / 'latest.json').read_text())
    assert (feed['versionCode'], feed['url']) == (98, 'wizard-os-0.10.34.apk')
    assert run() == 'unchanged'


def test_older_release_never_beats_pointer(mirror):
    run = _release(mirror, 70, '0.10.6')
    assert run() == 'updated:versionCode=78'


def test_missing_release_falls_back_to_pointer(mirror):
    run = _release(mirror, 115, '0.10.51')
    mirror.state['release'] = None
    assert run() == 'updated:versionCode=78'


def test_release_used_when_pointer_missing(mirror):
    run = _release(mirror, 115, '0.10.51')
    mirror.state['status'] = 404
    assert run() == 'updated:versionCode=115'


def test_invalid_release_is_ignored(mirror):
    run = _release(mirror, 115, '0.10.51', signer='0' * 64)
    assert run() == 'updated:versionCode=78'


def test_release_needing_newer_box_falls_back_to_pointer(mirror):
    run = _release(mirror, 115, '0.10.51', min_box_snapshot='9.0.0')
    assert run() == 'updated:versionCode=78'


def test_default_sync_reads_pointer_and_newest_release(mirror, monkeypatch):
    seen = []
    def fake(opener, url, fixture):
        seen.append(url)
        raise ValueError('offline')
    monkeypatch.setattr(ps, '_pointer', fake)
    (mirror.home / 'updates.json').write_text(json.dumps({'channel': 'stable'}))   # For everyone: no tester list
    assert ps.sync(mirror.home, mirror.root) == 'skipped:unavailable_or_invalid'
    assert seen == [ps.POINTER, ps.RELEASE_POINTER]
    assert ps.RELEASE_POINTER == 'https://github.com/humanitylabs-org/wizard-ux/releases/latest/download/phone.json'


def test_ci_release_phone_json_validates():
    # The phone.json the wizard-ux Phone release workflow published for android-v0.10.51.
    released = {'app': 'ai.wizards.os', 'versionCode': 115, 'versionName': '0.10.51',
                'sha256': '8f67e8b81a96766a74e1317bca4d372ee0ef64d58021c2a88e83af4f1ad85266', 'bytes': 29219224,
                'signer': ps.SIGNER,
                'asset_url': 'https://github.com/humanitylabs-org/wizard-ux/releases/download/android-v0.10.51/wizard-os-0.10.51.apk',
                'notes': 'Shared WizardOS phone release 0.10.51, built and signed from main; no owner address is built in.',
                'min_box_snapshot': '0.3.40', 'source_commit': 'e9d143a4a34a389adbaf841b037302948572501f'}
    assert ps.validate(released) == released


def test_newest_release_with_bad_apk_falls_back_to_pointer(mirror):
    # Codex P2 on WAM#779: metadata of the newest source validates but its APK bytes do not.
    run = _release(mirror, 90, '0.10.26', sha256='1' * 64)
    assert run() == 'updated:versionCode=78'
    assert [p.name for p in mirror.feed.glob('*.apk')] == ['wizard-os-0.10.14.apk']
    assert list(mirror.feed.glob('.phone-*')) == []


# ---- wizard-app-manager#789: the APK's real signer decides, and a CI release can't run far ahead of review. ----

def _feed(m):
    return json.loads((m.feed / 'latest.json').read_text()) if (m.feed / 'latest.json').exists() else None


def _serve(m, apk):
    m.state['apk'] = apk
    m.pointer.update(sha256=hashlib.sha256(apk).hexdigest(), bytes=len(apk))


def test_real_signed_fixture_verifies(tmp_path):
    path = tmp_path / 'a.apk'
    path.write_bytes(build_apk())
    assert apk_sig.verify(path, _signed_digest()) == ['v2', 'v3']
    assert apk_sig.signer_digests(path) == [('v2', _signed_digest()), ('v3', _signed_digest())]


def test_v2_only_apk_is_accepted(mirror):
    _serve(mirror, build_apk(schemes=('v2',)))
    assert mirror.run() == 'updated:versionCode=78'


@pytest.mark.parametrize('apk', [
    pytest.param(lambda: build_apk('attacker'), id='other-key'),
    pytest.param(lambda: build_apk('attacker', cert_seed='wizardos-test'), id='copied-cert-forged-signature'),
    pytest.param(lambda: build_apk(schemes=()), id='no-v2-v3-signature'),
    pytest.param(lambda: build_apk().replace(b'classes.dex bytes', b'classes.dex evil!'), id='edited-after-signing'),
    pytest.param(lambda: build_apk(outer_sdk=struct.pack('<II', 9, 0x7fffffff)), id='v3-unsigned-sdk-range-changed'),
])
def test_apk_signed_by_another_key_is_refused(mirror, apk):
    # Correct sha256, size and the pinned `signer` field: only the APK's own signing block tells them apart.
    _serve(mirror, apk())
    assert mirror.pointer['signer'] == ps.SIGNER
    assert mirror.run() == 'skipped:unavailable_or_invalid'
    assert _feed(mirror) is None
    assert list(mirror.feed.glob('*.apk')) == [] and list(mirror.feed.glob('.phone-*')) == []


def test_foreign_ci_release_falls_back_to_reviewed_pointer(mirror):
    assert mirror.run() == 'updated:versionCode=78'
    good = mirror.state['apk']
    run = _release(mirror, 79, '0.10.15')
    forged = build_apk('attacker')
    mirror.state['apk'] = forged  # the fixture serves it for every APK URL
    mirror.state['release'].update(sha256=hashlib.sha256(forged).hexdigest(), bytes=len(forged))
    assert run() == 'unchanged'
    assert _feed(mirror)['versionCode'] == 78
    assert [p.name for p in mirror.feed.glob('*.apk')] == ['wizard-os-0.10.14.apk']
    assert (mirror.feed / 'wizard-os-0.10.14.apk').read_bytes() == good


def test_mirrored_apk_with_a_foreign_signer_is_not_left_unchanged(mirror, monkeypatch):
    assert mirror.run() == 'updated:versionCode=78'
    monkeypatch.setattr(ps, 'SIGNER', _signed_digest('someone-else'))
    assert mirror.run() == 'skipped:unavailable_or_invalid'


def test_forged_versioncode_ci_release_is_ignored(mirror):
    # A "latest" wizard-ux release more than MAX_CI_LEAD above the reviewed pointer never reaches the feed ...
    run = _release(mirror, 78 + ps.MAX_CI_LEAD + 1, '0.10.99')
    assert run() == 'updated:versionCode=78'
    assert run() == 'unchanged'
    # ... so a later real release still gets through (no skipped:no_downgrade freeze).
    mirror.state['release'].update(versionCode=79, versionName='0.10.15')
    assert run() == 'updated:versionCode=79'


def test_stale_pointer_does_not_freeze_phones_past_the_cap(mirror):
    # Nov 2026: the reviewed pointer sat at 0.10.51 while CI shipped on; every box stopped at pointer + MAX_CI_LEAD.
    # A box that already serves a real signed release counts the cap from it, one cap-length at a time.
    run = _release(mirror, 78 + ps.MAX_CI_LEAD, '0.10.34')
    assert run() == f'updated:versionCode={78 + ps.MAX_CI_LEAD}'
    mirror.state['release'].update(versionCode=78 + ps.MAX_CI_LEAD + 5, versionName='0.10.39')
    assert run() == f'updated:versionCode={78 + ps.MAX_CI_LEAD + 5}'
    # Still never more than one cap-length past what the box really serves.
    mirror.state['release'].update(versionCode=78 + 3 * ps.MAX_CI_LEAD, versionName='0.10.99')
    assert run() == 'skipped:no_downgrade'
    assert _feed(mirror)['versionCode'] == 78 + ps.MAX_CI_LEAD + 5


def test_a_mirror_with_bad_bytes_never_lifts_the_cap(mirror):
    run = _release(mirror, 78 + ps.MAX_CI_LEAD, '0.10.34')
    assert run() == f'updated:versionCode={78 + ps.MAX_CI_LEAD}'
    (mirror.feed / 'wizard-os-0.10.34.apk').write_bytes(b'tampered')
    assert ps._trusted_mirror(mirror.feed) == 0


def test_ci_release_at_the_cap_is_mirrored(mirror):
    run = _release(mirror, 78 + ps.MAX_CI_LEAD, '0.10.34')
    assert run() == f'updated:versionCode={78 + ps.MAX_CI_LEAD}'


def test_feed_frozen_by_a_forged_counter_recovers(mirror):
    # A box that mirrored a huge versionCode before #789: the reviewed pointer lifts it back down.
    mirror.feed.mkdir(parents=True)
    (mirror.feed / 'latest.json').write_text(json.dumps({'versionCode': 2147483000, 'url': 'wizard-os-9.9.9.apk', 'sha256': '0' * 64}))
    (mirror.feed / 'wizard-os-9.9.9.apk').write_bytes(b'forged')
    assert mirror.run() == 'updated:versionCode=78'
    assert [p.name for p in mirror.feed.glob('*.apk')] == ['wizard-os-0.10.14.apk']


def test_pointer_offline_caps_ci_release_against_mirrored_feed(mirror):
    assert mirror.run() == 'updated:versionCode=78'
    mirror.state['status'] = 404
    run = _release(mirror, 78 + ps.MAX_CI_LEAD + 1, '0.10.99')
    assert run() == 'skipped:ci_release_too_far_ahead'
    assert _feed(mirror)['versionCode'] == 78
    mirror.state['release'].update(versionCode=80, versionName='0.10.16')
    assert run() == 'updated:versionCode=80'


# ---- wizard-ux#1768: the private owner feed moves with the mirror, and a stuck feed tells the owner ----

H = 3600


def _enabled_timer(units):
    """What `systemctl --user enable` leaves: the unit file plus its timers.target.wants link."""
    (units / 'timers.target.wants').mkdir(parents=True, exist_ok=True)
    (units / f'{ps.UNIT}.timer').write_text('x')
    link = units / 'timers.target.wants' / f'{ps.UNIT}.timer'
    if not link.is_symlink():
        link.symlink_to(units / f'{ps.UNIT}.timer')


@pytest.fixture
def owner(mirror, tmp_path, monkeypatch):
    """A box like James's: /reports/wizard-os/ is served from a Hermes home's private owner feed, which already
    serves the shared signed build at versionCode 122 (0.10.58)."""
    monkeypatch.setenv('HERMES_HOME', str(tmp_path / 'hermes'))
    monkeypatch.setattr(Path, 'home', lambda: tmp_path / 'nobody')
    units = tmp_path / 'nobody/.config/systemd/user'    # the hourly timer is installed (WAM#1242 tests take it away)
    _enabled_timer(units)
    d = tmp_path / 'hermes' / ps.OWNER_FEED
    d.mkdir(parents=True)
    (d / 'wizard-os-0.10.58.apk').write_bytes(b'old owner bytes')
    (d / 'latest.json').write_text(json.dumps({'app': 'ai.wizards.os', 'version': '0.10.58', 'versionName': '0.10.58',
                                               'versionCode': 122, 'url': 'wizard-os-0.10.58.apk'}))
    told = []
    mirror.state.update(owner=d, told=told)

    def go(now, release=None):
        kw = {'pointer_url': mirror.url, 'fixture': True}
        if release:
            kw['release_url'] = mirror.url.replace('/latest.json', '/release.json')
        return ps.run(mirror.home, mirror.root, now=now, notify=lambda t, m: told.append((t, m)) or True, **kw)
    mirror.state['go'] = go
    return SimpleNamespace(**mirror.state, state=mirror.state)


def _at(m, code, name):
    m.pointer.update(versionCode=code, versionName=name)


def test_owner_feed_is_found_only_when_it_serves_a_feed(owner, tmp_path, monkeypatch):
    assert ps.owner_feed_dirs(owner.home) == [owner.owner]
    (owner.owner / 'latest.json').unlink()
    assert ps.owner_feed_dirs(owner.home) == []


def test_new_release_reaches_the_owner_feed_in_the_same_run(owner):
    _at(owner, 124, '0.10.60')
    assert owner.go(1000) == 'updated:versionCode=124 owner:updated:versionCode=124'
    feed = json.loads((owner.owner / 'latest.json').read_text())
    assert (feed['versionCode'], feed['versionName'], feed['url']) == (124, '0.10.60', 'wizard-os-0.10.60.apk')
    assert feed['sha256'] == hashlib.sha256(owner.apk).hexdigest() and feed['signer'] == ps.SIGNER
    assert (owner.owner / 'wizard-os-0.10.60.apk').read_bytes() == owner.apk
    assert json.loads((owner.owner / 'latest.json.bak-122').read_text())['versionCode'] == 122
    assert (owner.owner / 'wizard-os-0.10.58.apk').read_bytes() == b'old owner bytes'   # nothing deleted there
    assert owner.go(2000) == 'unchanged owner:unchanged'
    assert owner.told == []


def test_owner_feed_ahead_of_the_mirror_is_never_downgraded(owner):
    _at(owner, 120, '0.10.56')
    before = (owner.owner / 'latest.json').read_bytes()
    assert owner.go(1000).endswith('owner:unchanged')
    assert (owner.owner / 'latest.json').read_bytes() == before


def test_owner_feed_from_before_the_saved_address_is_left_alone_and_reported(owner):
    (owner.owner / 'latest.json').write_text(json.dumps({'app': 'ai.wizards.os', 'versionName': '0.9.38', 'versionCode': 62,
                                                         'url': 'wizard-os-0.9.38.apk'}))
    _at(owner, 124, '0.10.60')
    assert owner.go(0) == 'updated:versionCode=124 owner:skipped:pre_preference'
    assert json.loads((owner.owner / 'latest.json').read_text())['versionCode'] == 62
    assert owner.go(1 * H) == 'unchanged owner:skipped:pre_preference behind:owner'
    assert len(owner.told) == 1 and '0.9.38' in owner.told[0][1] and '0.10.60' in owner.told[0][1]


def test_a_stuck_feed_tells_the_owner_once_per_release(owner):
    _at(owner, 122, '0.10.58')
    assert owner.go(0) == 'updated:versionCode=122 owner:unchanged'
    os.chmod(owner.owner, 0o555)   # the owner feed can no longer be written (what a stuck box looks like)
    try:
        if os.access(owner.owner, os.W_OK):
            pytest.skip('running as root')
        _at(owner, 123, '0.10.59')
        assert owner.go(1 * H).endswith('owner:failed:unavailable_or_invalid')   # one release, 0 h: no alert yet
        assert owner.told == []
        assert owner.go(2 * H) == 'unchanged owner:failed:unavailable_or_invalid'
        assert owner.told == []
        assert owner.go(4 * H).endswith('behind:owner')                          # 3 h behind: tell
        assert len(owner.told) == 1
        title, msg = owner.told[0]
        assert title == 'Phone app updates are stuck' and 'WizardOS 0.10.58' in msg and '0.10.59 is out' in msg
        owner.go(5 * H)
        assert len(owner.told) == 1                                              # once per release
        _at(owner, 124, '0.10.60')
        owner.go(6 * H)
        assert len(owner.told) == 2 and '0.10.60 is out' in owner.told[1][1]
        row = ps.doctor_row(owner.home, now=6 * H)
        assert row[0] == 'Phone update feed is current' and row[1] is False and 'owner feed offers 0.10.58' in row[2]
    finally:
        os.chmod(owner.owner, 0o755)
    owner.go(7 * H)
    assert json.loads((owner.owner / 'latest.json').read_text())['versionCode'] == 124
    assert ps.doctor_row(owner.home, now=7 * H)[1] is True
    assert len(owner.told) == 2


def test_two_releases_behind_tells_after_one_hour(owner):
    _at(owner, 122, '0.10.58')
    owner.go(0)
    _at(owner, 124, '0.10.60')
    owner.pointer['sha256'] = '0' * 64          # this release can't be mirrored at all
    owner.go(1)
    assert owner.told == []
    assert owner.go(1 * H + 1).endswith('behind:mirror,owner')
    assert len(owner.told) == 2 and all('0.10.58' in m and '0.10.60 is out' in m for _, m in owner.told)
    # the note says why: the newest release's APK did not pass its checks here
    assert all('newest not mirrored: 0.10.60 (unavailable_or_invalid)' in m for _, m in owner.told)


def test_owner_feed_on_the_same_release_with_a_broken_apk_is_repaired(owner):
    _at(owner, 124, '0.10.60')
    owner.go(0)
    apk = owner.owner / 'wizard-os-0.10.60.apk'
    apk.write_bytes(b'truncated')
    assert owner.go(1).endswith('owner:repaired:versionCode=124')
    assert apk.read_bytes() == owner.apk
    assert owner.go(2).endswith('owner:unchanged')
    apk.unlink()
    assert owner.go(3).endswith('owner:repaired:versionCode=124') and apk.read_bytes() == owner.apk


def test_owners_own_build_of_the_same_release_stays(owner):
    _at(owner, 124, '0.10.60')
    (owner.owner / 'latest.json').write_text(json.dumps({'app': 'ai.wizards.os', 'versionName': '0.10.60', 'versionCode': 124,
                                                         'url': 'wizard-os-0.10.60.apk', 'sha256': 'b' * 64}))
    before = (owner.owner / 'latest.json').read_bytes()
    assert owner.go(0).endswith('owner:unchanged')
    assert (owner.owner / 'latest.json').read_bytes() == before


def test_no_release_source_for_a_day_tells_the_owner(owner):
    owner.go(0)
    owner.state['status'] = 500
    owner.go(23 * H)
    assert owner.told == []
    owner.go(25 * H)
    owner.go(26 * H)
    assert len(owner.told) == 1 and owner.told[0][0] == 'Phone app updates are not being checked'
    assert ps.doctor_row(owner.home, now=26 * H)[1] is False


def test_doctor_flags_a_mirror_that_stopped_running(owner, tmp_path):
    units = tmp_path / 'units'
    row = ps.doctor_row(owner.home, now=0, unit_dir=units)      # owner feed, no timer: it can never move
    assert row[1] is False and '--ensure-timer' in row[2]
    _enabled_timer(units)
    os.utime(units / 'wizard-phone-sync.timer', (0, 0))
    assert ps.doctor_row(owner.home, now=1 * H, unit_dir=units) is None   # just installed: first tick pending
    assert ps.doctor_row(owner.home, now=4 * H, unit_dir=units)[1] is False
    owner.go(0)
    assert ps.doctor_row(owner.home, now=1 * H)[1] is True
    row = ps.doctor_row(owner.home, now=4 * H)
    assert row[1] is False and 'wizard-phone-sync.timer' in row[2]


def test_cli_runs_the_mirror_owner_feed_and_watchdog(owner, monkeypatch, capsys):
    monkeypatch.setattr(cli, 'Config', lambda: SimpleNamespace(home=owner.home, runtipi_root=owner.root))
    calls = []
    monkeypatch.setattr(ps, 'sync', lambda home, root, **kw: calls.append(kw) or 'skipped:pointer_404')
    assert cli.main(['phone-sync']) == 0
    assert capsys.readouterr().out == 'phone-sync skipped:pointer_404 owner:skipped:no_mirror\n'
    assert 'seen' in calls[0]
    assert json.loads((owner.home / ps.STATE).read_text())['feeds']['owner']['versionCode'] == 122


def test_doctor_is_quiet_on_a_box_without_a_phone_feed(mirror, tmp_path, monkeypatch):
    monkeypatch.setattr(ps, 'owner_feed_dirs', lambda home: [])
    assert ps.doctor_row(mirror.home, now=0, unit_dir=tmp_path / 'none') is None


def test_a_feed_held_back_by_the_box_snapshot_gate_is_reported(owner):
    _at(owner, 124, '0.10.60')
    (owner.home / 'release.json').write_text(json.dumps({'status': 'pinned', 'release': '0.3.39'}))   # below the minimum
    assert owner.go(0) == 'skipped:min_box_snapshot owner:skipped:no_mirror'
    assert owner.go(1 * H).endswith('behind:mirror,owner')
    assert len(owner.told) == 2 and all('skipped:min_box_snapshot' in m for _, m in owner.told)
    assert ps.doctor_row(owner.home, now=1 * H)[1] is False


# ---- Tester builds (#799): a box on For testers also mirrors the newest android-v* prerelease ----

def _tester(m, version='0.10.15', code=79, apk=None, prerelease=True, draft=False, extra=()):
    """The fixture serves a public release (m.pointer, 0.10.14) plus a GitHub-shaped release list with one tester build."""
    origin = m.url.rsplit('/', 1)[0]
    m.state['tester_apk'] = apk if apk is not None else build_apk(payload=b'tester build ' + version.encode())
    m.state['tester.json'] = dict(m.pointer, versionCode=code, versionName=version, asset_url=origin + '/tester.apk',
                                  sha256=hashlib.sha256(m.state['tester_apk']).hexdigest(), bytes=len(m.state['tester_apk']))
    rel = lambda tag, pre, dr, link: {'tag_name': tag, 'prerelease': pre, 'draft': dr,
                                      'assets': [{'name': 'phone.json', 'browser_download_url': link}]}
    m.state['releases'] = [*extra, rel(f'android-v{version}', prerelease, draft, origin + '/tester.json'),
                           rel('android-v0.10.14', False, False, m.url)]
    return lambda **kw: ps.sync(m.home, m.root, pointer_url=m.url, fixture=True, releases_url=origin + '/releases', **kw)


def test_tester_box_mirrors_newest_prerelease(mirror):
    run, seen = _tester(mirror), {}
    assert run(tester=True, seen=seen) == 'updated:versionCode=79'
    feed = json.loads((mirror.feed / 'latest.json').read_text())
    assert (feed['versionName'], feed['url']) == ('0.10.15', 'wizard-os-0.10.15.apk')
    assert (mirror.feed / 'wizard-os-0.10.15.apk').read_bytes() == mirror.state['tester_apk']
    assert seen['tester'] == '0.10.15' and seen['newest']['versionCode'] == 79


def test_normal_box_never_reads_prereleases(mirror):
    run = _tester(mirror)
    assert run(tester=False) == 'updated:versionCode=78'
    assert json.loads((mirror.feed / 'latest.json').read_text())['versionName'] == '0.10.14'
    assert '/releases' not in mirror.state['hits'] and '/tester.json' not in mirror.state['hits']


def test_for_everyone_box_reads_no_release_list(mirror, monkeypatch):
    _tester(mirror)
    (mirror.home / 'updates.json').write_text(json.dumps({'channel': 'stable'}))   # the owner chose For everyone
    assert ps.tester_builds_on(mirror.home) is False
    monkeypatch.setattr(ps, 'POINTER', mirror.url)
    assert ps.sync(mirror.home, mirror.root, release_url=mirror.url, fixture=True,
                   releases_url=mirror.url.rsplit('/', 1)[0] + '/releases') == 'updated:versionCode=78'
    assert '/releases' not in mirror.state['hits']


def test_for_testers_box_reads_tester_builds_without_a_switch(mirror, monkeypatch):
    run = _tester(mirror)
    monkeypatch.setattr(ps, 'POINTER', mirror.url)
    (mirror.home / 'updates.json').write_text(json.dumps({'channel': 'latest'}))
    assert ps.tester_builds_on(mirror.home) is True
    seen = {}
    assert ps.sync(mirror.home, mirror.root, release_url=mirror.url, fixture=True, seen=seen,
                   releases_url=mirror.url.rsplit('/', 1)[0] + '/releases') == 'updated:versionCode=79'
    assert seen['tester'] == '0.10.15' and '/releases' in mirror.state['hits']
    (mirror.home / 'updates.json').write_text(json.dumps({'channel': 'stable'}))
    assert ps.tester_builds_on(mirror.home) is False
    (mirror.home / 'updates.json').unlink()                 # never chose: For testers (wizard-os#1672)
    assert ps.tester_builds_on(mirror.home) is True


def test_tester_build_with_foreign_signer_refused_on_both(mirror):
    run = _tester(mirror, apk=build_apk('someone-else'))
    seen = {}
    # Tester box: the prerelease's APK is really signed by another key; it is refused and the public one stays.
    assert run(tester=True, seen=seen) == 'updated:versionCode=78'
    assert json.loads((mirror.feed / 'latest.json').read_text())['versionName'] == '0.10.14'
    assert not (mirror.feed / 'wizard-os-0.10.15.apk').exists()
    assert seen['rejected'] == ['0.10.15 (unavailable_or_invalid)']
    # Normal box: never even read.
    mirror.state['hits'].clear()
    assert run(tester=False) == 'unchanged' and '/tester.apk' not in mirror.state['hits']


def test_tester_build_signer_field_must_match(mirror):
    run = _tester(mirror)
    mirror.state['tester.json']['signer'] = '0' * 64
    assert run(tester=True) == 'updated:versionCode=78'
    assert '/tester.apk' not in mirror.state['hits']


def test_tester_build_capped_like_ci_releases(mirror):
    run = _tester(mirror, code=78 + ps.MAX_CI_LEAD + 1)
    assert run(tester=True) == 'updated:versionCode=78'
    assert '/tester.apk' not in mirror.state['hits']


def test_tester_build_bytes_and_size_checked(mirror):
    run = _tester(mirror)
    mirror.state['tester.json']['sha256'] = '0' * 64
    assert run(tester=True) == 'updated:versionCode=78'
    mirror.state['tester.json'] = dict(mirror.state['tester.json'], sha256=hashlib.sha256(mirror.state['tester_apk']).hexdigest(),
                                       bytes=len(mirror.state['tester_apk']) + 1)
    assert run(tester=True) == 'unchanged'
    assert not (mirror.feed / 'wizard-os-0.10.15.apk').exists()


def test_public_release_wins_once_it_passes_the_tester_build(mirror):
    run = _tester(mirror)
    mirror.pointer.update(versionCode=80, versionName='0.10.16')
    assert run(tester=True) == 'updated:versionCode=80'
    assert json.loads((mirror.feed / 'latest.json').read_text())['versionName'] == '0.10.16'


def test_only_published_prereleases_with_matching_phone_json(mirror):
    run = _tester(mirror, draft=True)
    assert run(tester=True) == 'updated:versionCode=78'
    run = _tester(mirror, prerelease=False)          # a public release is read from releases/latest, not here
    assert run(tester=True) == 'unchanged'
    run = _tester(mirror)
    mirror.state['tester.json']['versionName'] = '0.10.17'   # phone.json naming another version than its tag
    assert run(tester=True) == 'unchanged'
    assert '/tester.apk' not in mirror.state['hits']


def test_newest_prerelease_picked_by_version(mirror):
    origin = mirror.url.rsplit('/', 1)[0]
    older = {'tag_name': 'android-v0.10.9', 'prerelease': True, 'draft': False,
             'assets': [{'name': 'phone.json', 'browser_download_url': origin + '/old.json'}]}
    run = _tester(mirror, extra=[older])
    assert ps.tester_pointer_urls(__import__('urllib.request').request.build_opener(ps._Redirect(True)),
                                  origin + '/releases', True) == [('0.10.15', origin + '/tester.json'), ('0.10.9', origin + '/old.json')]
    assert ps.tester_pointer_urls(__import__('urllib.request').request.build_opener(ps._Redirect(True)),
                                  origin + '/releases', True, limit=1) == [('0.10.15', origin + '/tester.json')]
    assert run(tester=True) == 'updated:versionCode=79'


def test_production_tester_asset_url_is_pinned(mirror):
    origin = mirror.url.rsplit('/', 1)[0]
    mirror.state['releases'] = [
        {'tag_name': 'android-v0.10.20', 'prerelease': True, 'draft': False,
         'assets': [{'name': 'phone.json', 'browser_download_url': 'https://evil.test/phone.json'}]},
        {'tag_name': 'android-v0.10.19', 'prerelease': True, 'draft': False,
         'assets': [{'name': 'phone.json', 'browser_download_url': ps.TESTER_ASSET.format(version='0.10.19')}]}]
    opener = __import__('urllib.request').request.build_opener(ps._Redirect(False))
    assert ps.tester_pointer_urls(opener, origin + '/releases', False) == [(
        '0.10.19', 'https://github.com/humanitylabs-org/wizard-ux/releases/download/android-v0.10.19/phone.json')]


def test_release_list_unreadable_keeps_public_sync(mirror):
    run = _tester(mirror)
    mirror.state['releases'] = None   # 404
    assert run(tester=True) == 'updated:versionCode=78'


def test_run_line_names_the_tester_build(mirror, monkeypatch):
    run = _tester(mirror)
    monkeypatch.setattr(ps, 'sync', lambda home, root, seen, **kw: seen.update(tester='0.10.15', read=True) or 'updated:versionCode=79')
    assert ps.run(mirror.home, mirror.root, owners=[], notify=lambda *a: True).startswith('updated:versionCode=79 tester-newest:0.10.15')


def test_bad_newest_tester_build_falls_back_to_the_one_before(mirror):
    """The newest prerelease is really signed by someone else: the previous tester build is offered, not the public one."""
    origin = mirror.url.rsplit('/', 1)[0]
    run = _tester(mirror, version='0.10.16', code=80, apk=build_apk('someone-else'))
    good = build_apk(payload=b'tester build 0.10.15')
    mirror.state['good.apk'] = good
    mirror.state['good.json'] = dict(mirror.pointer, versionCode=79, versionName='0.10.15', asset_url=origin + '/good.apk',
                                     sha256=hashlib.sha256(good).hexdigest(), bytes=len(good))
    mirror.state['releases'].insert(1, {'tag_name': 'android-v0.10.15', 'prerelease': True, 'draft': False,
                                        'assets': [{'name': 'phone.json', 'browser_download_url': origin + '/good.json'}]})
    seen = {}
    assert run(tester=True, seen=seen) == 'updated:versionCode=79'
    assert (mirror.feed / 'wizard-os-0.10.15.apk').read_bytes() == good
    assert seen['rejected'] == ['0.10.16 (unavailable_or_invalid)'] and seen['tester'] == '0.10.16'


# ---- WAM#1242: a box that follows main (no snapshot receipt) still gets phone releases ----

def _tester_on_owner(owner, version='0.10.60', code=124):
    """Pointer at 0.10.58 (122, what the owner feed serves) and a newer tester build, read like a For testers box."""
    _at(owner, 122, '0.10.58')
    run = _tester(owner, version=version, code=code)
    return lambda now: ps.run(owner.home, owner.root, now=now, notify=lambda t, m: owner.told.append((t, m)) or True,
                              pointer_url=owner.url, fixture=True, tester=ps.tester_builds_on(owner.home),
                              releases_url=owner.url.rsplit('/', 1)[0] + '/releases')


def test_box_following_main_mirrors_the_tester_build_and_promotes_the_owner_feed(owner):
    (owner.home / 'release.json').unlink()                      # follows main: no box snapshot receipt
    (owner.home / 'updates.json').write_text('{"channel": "latest"}')   # For testers
    assert ps.box_snapshot(owner.home) == ((Path(ps.__file__).parents[1] / 'releases/latest').read_text().strip(), True)
    go = _tester_on_owner(owner)
    assert go(0) == 'updated:versionCode=124 tester-newest:0.10.60 owner:updated:versionCode=124'
    feed = json.loads((owner.owner / 'latest.json').read_text())
    assert (feed['versionName'], feed['versionCode']) == ('0.10.60', 124)
    assert (owner.owner / 'wizard-os-0.10.60.apk').read_bytes() == owner.state['tester_apk']
    assert go(1 * H) == 'unchanged tester-newest:0.10.60 owner:unchanged'
    assert owner.told == []


def test_box_with_an_unpinned_receipt_follows_main_too(mirror):
    (mirror.home / 'release.json').write_text(json.dumps({'status': 'unpinned', 'reason': 'WAM_REF'}))
    assert mirror.run() == 'updated:versionCode=78'


def test_main_box_is_measured_by_the_release_its_code_carries(mirror, monkeypatch, tmp_path):
    (mirror.home / 'release.json').unlink()
    old = tmp_path / 'latest'
    old.write_text('0.3.39\n')                                  # an old checkout, below the minimum: still refused
    monkeypatch.setattr(ps, 'CODE_RELEASE', old)
    assert ps.box_snapshot(mirror.home) == ('0.3.39', True)
    assert mirror.run() == 'skipped:min_box_snapshot'
    old.write_text('0.3.40\n')
    assert mirror.run() == 'updated:versionCode=78'
    monkeypatch.setattr(ps, 'CODE_RELEASE', tmp_path / 'missing')   # can't tell: main is newer than every snapshot
    mirror.pointer.update(versionCode=79, versionName='0.10.15', min_box_snapshot='9.0.0')
    assert ps.box_snapshot(mirror.home) == (None, True)
    assert mirror.run() == 'updated:versionCode=79'


@pytest.mark.parametrize('receipt', [{'status': 'install-failed', 'release': '0.3.500'},
                                     {'status': 'mismatch', 'release': '0.3.500'}, 'not json'])
def test_a_snapshot_box_without_a_read_back_release_is_still_refused(mirror, receipt):
    (mirror.home / 'release.json').write_text(receipt if isinstance(receipt, str) else json.dumps(receipt))
    assert ps.box_snapshot(mirror.home) == (None, False)
    assert mirror.run() == 'skipped:min_box_snapshot'
    assert not mirror.feed.exists()


def test_snapshot_box_below_the_minimum_is_still_refused_with_a_tester_build(owner):
    (owner.home / 'release.json').write_text(json.dumps({'status': 'pinned', 'release': '0.3.39'}))
    (owner.home / 'updates.json').write_text('{"channel": "latest"}')
    go = _tester_on_owner(owner)
    assert go(0) == 'skipped:min_box_snapshot tester-newest:0.10.60 owner:skipped:no_mirror'
    assert json.loads((owner.owner / 'latest.json').read_text())['versionCode'] == 122


def test_snapshot_gate_three_hours_with_the_owner_feed_behind_is_a_stuck_feed(owner):
    (owner.home / 'release.json').write_text(json.dumps({'status': 'pinned', 'release': '0.3.39'}))
    _at(owner, 123, '0.10.59')                          # one release ahead of the owner feed (122)
    for hour in (0, 1, 2):                              # (the empty mirror is told sooner: 123 releases behind)
        assert 'owner' not in owner.go(hour * H).split('owner:skipped:no_mirror', 1)[1]
    assert not any('private update feed' in m for _, m in owner.told)
    assert owner.go(3 * H).endswith('behind:mirror,owner')
    mine = [m for _, m in owner.told if 'private update feed' in m]
    assert len(mine) == 1 and '0.10.58' in mine[0] and '0.10.59 is out' in mine[0] and 'skipped:min_box_snapshot' in mine[0]
    row = ps.doctor_row(owner.home, now=3 * H, unit_dir=owner.home)
    assert row[1] is False


def test_missing_timer_fails_doctor_even_after_runs(owner, tmp_path):
    units = tmp_path / 'units'
    owner.go(0)                                          # a run finished (e.g. by hand), but no timer
    row = ps.doctor_row(owner.home, now=0, unit_dir=units)
    assert row[1] is False and 'not installed' in row[2] and '--ensure-timer' in row[2]
    (units / 'wizard-phone-sync.timer').parent.mkdir()
    (units / 'wizard-phone-sync.timer').write_text('x')               # written but never enabled: still missing
    assert ps.doctor_row(owner.home, now=0, unit_dir=units)[1] is False
    _enabled_timer(units)
    assert ps.doctor_row(owner.home, now=0, unit_dir=units)[1] is True


def test_missing_timer_fails_doctor_on_a_mirror_only_box(mirror, tmp_path, monkeypatch):
    monkeypatch.setattr(ps, 'owner_feed_dirs', lambda home: [])
    units = tmp_path / 'units'
    assert ps.doctor_row(mirror.home, now=0, unit_dir=units, runtipi_root=mirror.root) is None   # no feed yet
    assert mirror.run() == 'updated:versionCode=78'
    row = ps.doctor_row(mirror.home, now=0, unit_dir=units, runtipi_root=mirror.root)
    assert row[1] is False and 'not installed' in row[2]


def test_hourly_tick_puts_a_missing_timer_back_and_tells_the_owner_once(owner, tmp_path):
    units, told, calls = tmp_path / 'units', [], []
    def runner(argv, **k):   # systemctl: `enable` makes the timers.target.wants link
        calls.append(argv)
        if 'enable' in argv:
            _enabled_timer(units)
        return SimpleNamespace(returncode=0)
    tell = lambda t, m: told.append((t, m)) or True
    out = ps.timer_tick(owner.home, owner.root, unit_dir=units, runner=runner, now=0, notify=tell)
    assert out == {'timer': 'repaired', 'told': True}
    assert (units / 'wizard-phone-sync.timer').is_file() and ['systemctl', '--user', 'enable', '--now', 'wizard-phone-sync.timer'] in calls
    assert len(told) == 1 and told[0][0] == 'Phone app updates were not being checked' and 'set up again' in told[0][1]
    assert ps.timer_tick(owner.home, owner.root, unit_dir=units, runner=runner, notify=tell) == {'timer': 'ok'}
    assert len(told) == 1 and 'told_timer' not in json.loads((owner.home / ps.STATE).read_text())


def test_hourly_tick_tells_once_when_the_timer_cannot_be_set_up(owner, tmp_path):
    units, told = tmp_path / 'units', []
    runner = lambda argv, **k: SimpleNamespace(returncode=1)
    tell = lambda t, m: told.append((t, m)) or True
    assert ps.timer_tick(owner.home, owner.root, unit_dir=units, runner=runner, notify=tell) == {'timer': 'missing', 'told': True}
    assert ps.timer_tick(owner.home, owner.root, unit_dir=units, runner=runner, notify=tell) == {'timer': 'missing'}
    assert len(told) == 1 and '--ensure-timer' in told[0][1]


def test_hourly_tick_leaves_a_box_without_a_phone_feed_alone(mirror, tmp_path, monkeypatch):
    monkeypatch.setattr(ps, 'owner_feed_dirs', lambda home: [])
    told = []
    out = ps.timer_tick(mirror.home, mirror.root, unit_dir=tmp_path / 'units', runner=None, notify=lambda *a: told.append(a))
    assert out == {'timer': 'no_feed'} and told == [] and not (tmp_path / 'units').exists()


def test_app_update_tick_runs_the_phone_timer_check(monkeypatch):
    seen = []
    monkeypatch.setattr(ps, 'timer_tick', lambda *a, **k: seen.append(1) or {'timer': 'ok'})
    from wam import app_updates, switch_feedback, human_handoff
    monkeypatch.setattr(switch_feedback, 'tick', lambda *a, **k: {})
    monkeypatch.setattr(human_handoff, 'tick', lambda *a, **k: {})
    monkeypatch.setattr(app_updates, 'apply_if_auto', lambda *a, **k: {'started': False})
    assert cli.main(['app-updates', '--apply-if-auto']) == 0
    assert seen == [1]


def test_nightly_maintenance_runs_the_phone_timer_check_in_any_mode(monkeypatch, tmp_path):
    from wam import maintain
    seen = []
    monkeypatch.setattr(ps, 'timer_tick', lambda *a, **k: seen.append(1) or {'timer': 'ok'})
    monkeypatch.setattr(maintain, 'restore_paused', lambda h: False)
    monkeypatch.setattr(maintain, '_lease', lambda h: (_ for _ in ()).throw(BlockingIOError()))
    monkeypatch.setattr(maintain, '_record', lambda h, rec: None)
    assert maintain.run(tmp_path)['state'] == 'busy'      # even when the rest of the run can't start
    assert seen == [1]
