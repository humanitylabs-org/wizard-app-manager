"""Fresh mode: connect the box's `hermes-agent` app to the Agent Service's `wizard` app gateway.

Alongside mode does this with `wizard link` against the owner's own Hermes. On a fresh box nothing did, so
the agent had no `wizard` MCP server and no pointer skills, and answered "DeFleur isn't installed" while
DeFleur was running (release 0.2.2 end-to-end test). This is the same three-part link, for the app:

  1. `mcp_servers.wizard` -> http://wizard-agent-service:8787/wizard/mcp with `Bearer ${WIZARD_MCP_TOKEN}`,
     and `WIZARD_MCP_TOKEN` in the agent's `.env`. The token is the Agent Service's own (its env or
     <WIZARD_OS_HOME>/mcp-token); the service's config is never changed.
  2. The service's pointer-skill folder mounted read-only at /opt/wizard-os/skills (additive user-config
     override), plus `skills.external_dirs += /opt/wizard-os/skills`.
  3. The `wizard-os` Hermes plugin (as `wizard link` installs it alongside), pinned to one Agent Service commit and
     installed with stock `hermes plugins install` into the agent's own data, plus `plugins.enabled += wizard-os`
     and `WIZARD_ACCOUNT_CHANGES=chatgpt` in its `.env`: the ChatGPT app adds sign-ins through that plugin's
     account broker. Claude stays off the broker: its sign-in is the Claude app's own Claude Code page, the login
     the agent's Claude subscription provider uses (and the one that sets the agent's model).
  4. A restart of the agent when the mount, plugin or config changed, then one live `initialize` from the agent's
     container to the gateway.
  5. The owner's Files folders the plugin's Importer engine reads and writes (Inbox, Downloads read-only, Imported)
     mounted at /opt/wizard-files with `WIZARD_FILES_ROOT` set there (same override, wizard-importer#12).
  6. The Files Inbox also at /media/Inbox (read-only): the path the Agent Service names for every file the owner
     sends in chat (wizard-os#1952).

Hermes' files are edited inside its own container as its own user (uid 1000), so host ownership of the app
data never matters. An existing `mcp_servers.wizard` that is not a Wizard gateway is left alone and reported.
Idempotent: a second run changes nothing.
"""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from pathlib import Path

import yaml

AGENT_APP = 'hermes-agent'
SERVICE_APP = 'wizard-agent-service'
GATEWAY_URL = 'http://wizard-agent-service:8787/wizard/mcp'
SKILLS_TARGET = '/opt/wizard-os/skills'
MCP_NAME = 'wizard'
HERMES_PY = '/opt/hermes/.venv/bin/python'
HERMES_BIN = '/opt/hermes/.venv/bin/hermes'
PLUGIN_NAME = 'wizard-os'
PLUGIN_SOURCE = 'humanitylabs-org/wizard-agent-service#hermes-plugin/wizard-os'
# One immutable commit (never a moving branch): a box gets the plugin bytes this App Manager was tested with.
PLUGIN_REF = '9233c1997e8abde380af75342a3eb3ab19437635'


def plugin_ref() -> str:
    """The plugin commit for this box: the release's own Agent Service commit (the plugin ships in that repo), so
    plugin and service always move together; PLUGIN_REF only for an unpinned/developer run."""
    path = os.environ.get('WIZARD_RELEASE_PINS')
    try:
        row = (json.loads(Path(path).read_text()).get('components') or {}).get('wizard-agent-service') or {} if path else {}
        commit = row.get('commit') if isinstance(row, dict) else None
        if row.get('repo') == PLUGIN_SOURCE.split('#', 1)[0] and isinstance(commit, str) and re.fullmatch(r'[0-9a-f]{40}', commit):
            return commit
    except (OSError, ValueError, AttributeError):
        pass
    return PLUGIN_REF
# Providers whose sign-ins the agent's account broker may add/reconnect/remove (wizard-os plugin 0.4.2+).
ACCOUNT_CHANGES = 'chatgpt'

# Runs inside the Hermes container as uid 1000. Installs (or refreshes) the plugin this link put there; a plugin it
# did not install, or one changed since, is the owner's and is left alone. Every install/refresh is journalled in the
# marker *before* Hermes runs: a failed or interrupted one is undone (its partial copy removed, the plugin it replaced
# and Hermes' install metadata put back) on failure or on the next run, never left looking like an owner's plugin.
# Prints one JSON line; `managed` says the link owns the plugin (only then is it enabled).
PLUGIN = r'''
import hashlib, json, os, shutil, subprocess, sys, tempfile
hermes, source, ref, name = sys.argv[1:5]
home = os.environ.get('HERMES_HOME') or '/opt/data'
pdir = os.path.join(home, 'plugins')
root, marker = os.path.join(pdir, name), os.path.join(pdir, '.wizard-fresh-link.json')
backup, meta = os.path.join(pdir, '.wizard-fresh-link.backup'), os.path.join(pdir, '.install-metadata.json')
meta_backup = backup + '.metadata.json'
def tree(path):
    h = hashlib.sha256()
    for d, dirs, files in os.walk(path):
        dirs[:] = sorted(x for x in dirs if x not in ('__pycache__', '.git'))
        for f in sorted(files):
            if f.endswith('.pyc'):
                continue
            p = os.path.join(d, f)
            h.update(os.path.relpath(p, path).encode() + b'\0')
            with open(p, 'rb') as fh:
                h.update(fh.read())
            h.update(b'\0')
    return h.hexdigest()
def save(doc):
    fd, tmp = tempfile.mkstemp(prefix='.wizard-fresh-link.', dir=pdir)
    with os.fdopen(fd, 'w') as f:
        json.dump(doc, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, marker)
def drop_backups():
    for old in (backup, meta_backup):
        if os.path.isdir(old):
            shutil.rmtree(old)
        elif os.path.exists(old):
            os.remove(old)
def undo(journal):
    # Replay-safe: the backups are copied back, and dropped only after the marker says the undo is done, so an
    # interruption anywhere in here is undone again (from the same backups) by the next run.
    if os.path.isdir(root):
        shutil.rmtree(root)
    if os.path.isdir(backup):
        shutil.copytree(backup, root, symlinks=True)
    if os.path.exists(meta_backup):
        shutil.copy2(meta_backup, meta)
    elif not journal.get('meta_existed') and os.path.exists(meta):
        os.remove(meta)
    if journal.get('previous'):
        save(journal['previous'])
    elif os.path.exists(marker):
        os.remove(marker)
    drop_backups()
    return journal.get('previous')
try:
    mine = json.load(open(marker))
except (OSError, ValueError):
    mine = None
if mine and mine.get('state') == 'installing':
    mine = undo(mine)   # an earlier run was interrupted mid-install
extra = []
if not os.path.isdir(root) and mine:
    state = 'owner-removed'   # the owner removed the copy the link installed: never put it back
elif not os.path.isdir(root):
    state = 'installed'
elif not mine:
    state = 'owner-managed'
elif mine.get('sha256') != tree(root):
    state = 'owner-modified'   # changed since the link installed it, whatever the pin: the owner's now
elif mine.get('ref') == ref:
    state = 'current'
else:
    state, extra = 'refreshed', ['--force']
if state in ('installed', 'refreshed'):
    os.makedirs(pdir, exist_ok=True)
    drop_backups()
    journal = {'state': 'installing', 'ref': ref, 'previous': mine if state == 'refreshed' else None,
               'meta_existed': os.path.exists(meta)}
    if journal['meta_existed']:
        shutil.copy2(meta, meta_backup)
    if state == 'refreshed':
        shutil.copytree(root, backup, symlinks=True)
    save(journal)
    try:
        p = subprocess.run([hermes, 'plugins', 'install', source, '--ref', ref, '--no-enable', '--no-deps'] + extra,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
        ok = not p.returncode and os.path.isfile(os.path.join(root, 'plugin.yaml'))
        why = (p.stderr or p.stdout)[-300:]
    except (OSError, subprocess.SubprocessError) as e:
        ok, why = False, type(e).__name__
    if not ok:
        undo(journal)
        raise SystemExit('wizard-os plugin not installed (nothing changed): ' + (why.strip() or 'no plugin.yaml'))
    save({'source': source, 'ref': ref, 'sha256': tree(root)})
    drop_backups()
print(json.dumps({'plugin': state, 'changed': state in ('installed', 'refreshed'),
                  'managed': state in ('installed', 'refreshed', 'current')}))
'''

# Runs inside the Hermes container as uid 1000. Token on stdin (first line); prints one JSON line.
EDIT = r'''
import io, json, os, sys, tempfile, urllib.request
try:
    import yaml
    def load(raw):
        return yaml.safe_load(raw)
    def dump(doc):
        return yaml.safe_dump(doc, sort_keys=False)
except ModuleNotFoundError:
    # #971: Hermes v0.23+ engines ship ruamel.yaml only. Its round-trip mode also keeps the owner's comments and order.
    from ruamel.yaml import YAML
    rt = YAML()
    def load(raw):
        return rt.load(raw) if raw.strip() else None
    def dump(doc):
        out = io.StringIO()
        rt.dump(doc, out)
        return out.getvalue()
token = sys.stdin.readline().strip()
url, name, skills = sys.argv[1], sys.argv[2], sys.argv[3]
home = os.environ.get('HERMES_HOME') or '/opt/data'
cfgp, envp = os.path.join(home, 'config.yaml'), os.path.join(home, '.env')
def atomic(path, text, mode):
    fd, tmp = tempfile.mkstemp(prefix='.' + os.path.basename(path), dir=home)
    with os.fdopen(fd, 'w') as f:
        f.write(text)
    os.chmod(tmp, os.stat(path).st_mode & 0o777 if os.path.exists(path) else mode)
    os.replace(tmp, path)
out = {'config_changed': False, 'env_changed': False}
raw = open(cfgp).read() if os.path.exists(cfgp) else ''
cfg = load(raw) or {}
if not isinstance(cfg, dict):
    raise SystemExit('config.yaml is not a mapping; left alone')
servers = cfg.get('mcp_servers') or {}
if not isinstance(servers, dict):
    raise SystemExit('mcp_servers is not a mapping; left alone')
have = servers.get(name)
if have is not None and not (isinstance(have, dict) and '/wizard/mcp' in str(have.get('url', ''))):
    raise SystemExit("an MCP server called '%s' that is not WizardOS exists; left it alone" % name)
# Lazy discovery (WAM#591, from #437/#439): Hermes registers the app tools from its schema cache at chat
# start. Keep the owner's own options, including their own `lazy` value. The gateway's tools/list carries
# ttlMs/cacheScope since wizard-agent-service#439, so a cached list expires.
want = dict(have or {})
hdrs = want.get('headers') if isinstance(want.get('headers'), dict) else {}
want.update(url=url, headers={**hdrs, 'Authorization': 'Bearer ${WIZARD_MCP_TOKEN}'})
want.setdefault('lazy', True)
if have != want:
    servers[name] = want
    cfg['mcp_servers'] = servers
    out['config_changed'] = True
sk = cfg.get('skills') or {}
if not isinstance(sk, dict) or not isinstance(sk.get('external_dirs', []) or [], list):
    raise SystemExit('skills.external_dirs is not a list; left alone')
dirs = list(sk.get('external_dirs') or [])
if skills not in dirs:
    sk['external_dirs'] = dirs + [skills]
    cfg['skills'] = sk
    out['config_changed'] = True
# The wizard-os plugin, once installed in the agent's own plugins folder: enabled unless the owner disabled it.
plugin = os.environ.get('WIZARD_LINK_PLUGIN', '')
has_plugin = bool(plugin) and os.path.isfile(os.path.join(home, 'plugins', plugin, 'plugin.yaml'))
if has_plugin:
    pl = cfg.get('plugins') or {}
    if not isinstance(pl, dict) or not isinstance(pl.get('enabled') or [], list) or not isinstance(pl.get('disabled') or [], list):
        raise SystemExit('plugins is not a mapping of lists; left alone')
    enabled = list(pl.get('enabled') or [])
    if plugin not in enabled and plugin not in (pl.get('disabled') or []):
        pl['enabled'] = enabled + [plugin]
        cfg['plugins'] = pl
        out['config_changed'] = True
if out['config_changed']:
    atomic(cfgp, dump(cfg), 0o600)
lines = open(envp).read().splitlines() if os.path.exists(envp) else []
keys = [l.split('=', 1)[0].strip() for l in lines]
want = list(lines)
cur = [l for l in lines if l.split('=', 1)[0].strip() == 'WIZARD_MCP_TOKEN']
if cur != ['WIZARD_MCP_TOKEN=' + token]:
    want = [l for l in want if l.split('=', 1)[0].strip() != 'WIZARD_MCP_TOKEN'] + ['WIZARD_MCP_TOKEN=' + token]
# The plugin's account broker, for the providers the link names. An owner's own value (even 0) is kept.
changes = os.environ.get('WIZARD_LINK_ACCOUNT_CHANGES', '')
if has_plugin and changes and 'WIZARD_ACCOUNT_CHANGES' not in keys:
    want.append('WIZARD_ACCOUNT_CHANGES=' + changes)
if want != lines:
    atomic(envp, '\n'.join(want) + '\n', 0o600)
    out['env_changed'] = True
if len(sys.argv) > 4 and sys.argv[4] == 'probe':
    body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
        'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 'wam-agent-link', 'version': '1'}}}).encode()
    req = urllib.request.Request(url, data=body, method='POST', headers={
        'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json',
        'Accept': 'application/json, text/event-stream'})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            out['gateway_status'] = r.status
    except Exception as e:
        out['gateway_status'] = getattr(e, 'code', None) or type(e).__name__
out['skills_visible'] = sorted(n for n in (os.listdir(skills) if os.path.isdir(skills) else []) if n.startswith('wizard-job-'))
print(json.dumps(out))
'''


def _docker():
    """`docker`, or `sudo -n docker` on a fresh box before group membership is active (as doctor does)."""
    try:
        subprocess.run(['docker', 'ps', '-q'], capture_output=True, text=True, timeout=15, check=True)
        return ['docker']
    except (OSError, subprocess.CalledProcessError):
        return ['sudo', '-n', 'docker']


def _container(docker, service):
    """(id, compose service name) of the one running container whose compose service is `service`
    (Runtipi may suffix it, e.g. hermes-agent-engine). The compose service name is its network alias."""
    p = subprocess.run(docker + ['ps', '--format', '{{.ID}} {{.Label "com.docker.compose.service"}}'],
                       capture_output=True, text=True, timeout=15, check=True)
    rows = [l.split(None, 1) for l in p.stdout.splitlines() if len(l.split(None, 1)) == 2]
    hits = [r for r in rows if r[1] == service] or [r for r in rows if r[1].startswith(service + '-')]
    if len(hits) != 1:
        raise ValueError(f'expected one running {service}; found {len(hits)}')
    return hits[0][0], hits[0][1]


def skills_mount(c, store='wizardapps'):
    return {'type': 'bind', 'source': str(Path(c.runtipi_root) / 'app-data' / store / SERVICE_APP / 'data/wizard-os/skills'),
            'target': SKILLS_TARGET, 'read_only': True}


def _has_skills(docker, svc):
    """Whether the Agent Service wrote its skills folder, asked in its own container `svc`."""
    return subprocess.run(docker + ['exec', svc, 'sh', '-c', 'test -d "${WIZARD_OS_HOME:-/state/wizard-os}/skills"'],
                          capture_output=True, timeout=30).returncode == 0


def add_skills_mount(c, store='wizardapps', has_skills=None):
    """Additive user-config override on the agent's engine service. True when it changed. `has_skills()` answers for
    a skills folder this account may not see: with rootless Docker it is the service's user's (#2058)."""
    from .builder_bundle import _atomic
    from .network import dump_yaml, load_yaml
    override = Path(c.runtipi_root) / 'user-config' / store / AGENT_APP / 'docker-compose.yml'
    # `wam network` writes `networks: !override` into this file: read and write it with the tag-preserving helpers
    # (safe_load can't construct the tag, and a fresh install's agent never got the `wizard` gateway).
    doc = (load_yaml(override.read_text()) or {}) if override.exists() else {}
    service = doc.setdefault('services', {}).setdefault(AGENT_APP + '-engine', {})
    vols = service.setdefault('volumes', [])
    mount = skills_mount(c, store)
    for v in vols:
        target = v.get('target') if isinstance(v, dict) else (str(v).split(':')[1] if ':' in str(v) else '')
        if target == SKILLS_TARGET and v != mount:
            raise ValueError(f'{SKILLS_TARGET} mount collision in {override}; preserving override')
    if mount in vols:
        return False
    try:
        there = stat.S_ISDIR(os.stat(mount['source']).st_mode)
    except FileNotFoundError:
        there = False
    except PermissionError:
        if has_skills is None:
            raise
        there = has_skills()
    if not there:
        raise ValueError(f"{mount['source']} is missing: start the Agent Service once so it writes its skills")
    vols.append(mount)
    _atomic(override, dump_yaml(doc))
    return True


# The owner's Files folders the wizard-os plugin's Importer engine (bring_data.py) uses, mounted into the agent's
# engine under FILES_TARGET with WIZARD_FILES_ROOT pointing there (wizard-importer#12). Without them the plugin's
# Files root defaulted to ~/runtipi/media inside the agent's own home (/opt/data): every upload and export counted as
# "this Wizard's own agent" and imported History stayed in the agent's home instead of Files › Imported.
# Only these three: the import needs nothing else from Files.
FILES_TARGET = '/opt/wizard-files'
FILES_FOLDERS = (('Inbox', False), ('Downloads', True), ('Imported', False))   # (folder, read_only)
FILES_ENV = 'WIZARD_FILES_ROOT'


def files_mounts(c):
    """The bind mounts for this box's Files folders (host paths under ${ROOT_FOLDER_HOST}/media)."""
    from .alongside import host_media_root
    media = host_media_root(c.runtipi_root)
    return [{'type': 'bind', 'source': str(media / name), 'target': f'{FILES_TARGET}/{name}', 'read_only': ro}
            for name, ro in FILES_FOLDERS]


def _vol_target(v):
    if isinstance(v, dict):
        return v.get('target') or ''
    parts = str(v).split(':')
    return parts[1] if len(parts) > 1 else ''


def _untag(x):
    from .network import _Tagged
    return x.value if isinstance(x, _Tagged) else x


def _env_get(env, key):
    if isinstance(env, dict):
        return env.get(key)
    for row in env or []:
        k, _, val = str(row).partition('=')
        if k == key:
            return val
    return None


def add_files_mount(c, store='wizardapps'):
    """Mount the owner's Files folders into the agent's engine and set WIZARD_FILES_ROOT (additive user-config
    override, next to the skills mount). True when the override changed. A box without a Files folder is left alone
    (False). An owner's own WIZARD_FILES_ROOT or another mount at these paths is never replaced (ValueError)."""
    from .builder_bundle import _atomic
    from .network import dump_yaml, load_yaml
    mounts = files_mounts(c)
    media = Path(mounts[0]['source']).parent
    if not media.is_dir():
        return False
    override = Path(c.runtipi_root) / 'user-config' / store / AGENT_APP / 'docker-compose.yml'
    doc = (load_yaml(override.read_text()) or {}) if override.exists() else {}
    service = doc.setdefault('services', {}).setdefault(AGENT_APP + '-engine', {})
    # `volumes: !override` / `environment: !override` load as network._Tagged: edit the value inside the tag
    vols = _untag(service.setdefault('volumes', []))
    env = _untag(service.get('environment'))
    if not isinstance(vols, list) or not isinstance(env, (dict, list, type(None))):
        raise ValueError(f'unexpected volumes/environment shape in {override}; preserving override')
    have = _env_get(env, FILES_ENV)
    if have not in (None, FILES_TARGET):
        raise ValueError(f'{FILES_ENV} is already set to {have} in {override}; preserving override')
    for v in vols:
        target = _vol_target(v)
        if (target == FILES_TARGET or target.startswith(FILES_TARGET + '/')) and v not in mounts:
            raise ValueError(f'{target} mount collision in {override}; preserving override')
    missing = [m for m in mounts if m not in vols]
    if not missing and have == FILES_TARGET:
        return False
    # A missing source folder would be made by Docker as root, and the agent (uid 1000) could not write it.
    for m in mounts:
        try:
            Path(m['source']).mkdir(exist_ok=True)
        except OSError as e:
            raise ValueError(f"can't create {m['source']} ({e.strerror or e})") from None
    vols.extend(missing)
    if have is None:
        if isinstance(env, list):
            env.append(f'{FILES_ENV}={FILES_TARGET}')
        elif isinstance(env, dict):
            env[FILES_ENV] = FILES_TARGET
        else:
            service['environment'] = {FILES_ENV: FILES_TARGET}
    _atomic(override, dump_yaml(doc))
    return True


# The Agent Service keeps chat attachments in Files under Inbox/<date>/<name> and tells the agent their path as
# <WIZARD_MEDIA_AGENT_ROOT>/Inbox/..., /media in its recipe (wizard-os#1952).
CHAT_FILES_TARGET = '/media/Inbox'


def add_chat_files_mount(c, store='wizardapps'):
    """Mount the Files Inbox read-only where chat messages say an attached file is (additive user-config override).
    True when the override changed. A box without a Files folder, or an owner's own mount of /media or /media/Inbox,
    is left alone (False)."""
    from .builder_bundle import _atomic
    from .network import dump_yaml, load_yaml
    mount = {**files_mounts(c)[0], 'target': CHAT_FILES_TARGET, 'read_only': True}
    if not Path(mount['source']).parent.is_dir():
        return False
    override = Path(c.runtipi_root) / 'user-config' / store / AGENT_APP / 'docker-compose.yml'
    doc = (load_yaml(override.read_text()) or {}) if override.exists() else {}
    service = doc.setdefault('services', {}).setdefault(AGENT_APP + '-engine', {})
    vols = _untag(service.setdefault('volumes', []))
    if not isinstance(vols, list):
        raise ValueError(f'unexpected volumes shape in {override}; preserving override')
    if any(_vol_target(v).rstrip('/') in ('/media', CHAT_FILES_TARGET) for v in vols):
        return False
    try:   # Docker would make a missing source as root, and the Agent Service could not save into it
        Path(mount['source']).mkdir(exist_ok=True)
    except OSError as e:
        raise ValueError(f"can't create {mount['source']} ({e.strerror or e})") from None
    vols.append(mount)
    _atomic(override, dump_yaml(doc))
    return True


def ensure_plugin(docker, engine):
    """Install the pinned wizard-os plugin into the agent's data (stock `hermes plugins install`, as uid 1000).
    Returns {plugin: installed|refreshed|current|owner-managed|owner-modified, changed}. Raises ValueError."""
    q = subprocess.run(docker + ['exec', '-u', '1000:1000', engine, HERMES_PY, '-c', PLUGIN,
                                 HERMES_BIN, PLUGIN_SOURCE, plugin_ref(), PLUGIN_NAME],
                       capture_output=True, text=True, timeout=330)
    if q.returncode:
        raise ValueError((q.stderr or q.stdout).strip()[-300:] or 'wizard-os plugin not installed')
    return json.loads(q.stdout.strip().splitlines()[-1])


def link(c, store='wizardapps', restart=True):
    """Connect the hermes-agent app to the gateway. Returns a receipt without secrets."""
    from . import alongside
    if alongside.load(c.home):
        raise ValueError('alongside mode: the owner\'s Hermes is connected with `wizard link`')
    docker = _docker()
    svc, alias = _container(docker, SERVICE_APP)
    url = GATEWAY_URL.replace('wizard-agent-service', alias, 1)
    p = subprocess.run(docker + ['exec', svc, 'sh', '-c',
                                 'if [ -n "$WIZARD_MCP_TOKEN" ]; then printf %s "$WIZARD_MCP_TOKEN"; '
                                 'else cat "${WIZARD_OS_HOME:-/state/wizard-os}/mcp-token"; fi'],
                       capture_output=True, text=True, timeout=30)
    token = p.stdout.strip()
    if p.returncode or not token:
        raise ValueError('the Agent Service has no gateway token yet (start it once, then retry)')
    try:   # the Importer's Files folders (wizard-importer#12); the gateway link never waits on them
        files_changed, files_error = add_files_mount(c, store), None
    except Exception as e:  # noqa: BLE001 - an odd override is reported, never stops the gateway link
        files_changed, files_error = False, str(e)[:200]
    try:   # files sent in chat (wizard-os#1952), apart from the Importer's folders: one can be refused, not both
        chat_files_changed = add_chat_files_mount(c, store)
    except Exception as e:  # noqa: BLE001 - as above
        chat_files_changed, files_error = False, files_error or str(e)[:200]
    mount_changed = add_skills_mount(c, store, lambda: _has_skills(docker, svc)) or files_changed or chat_files_changed
    try:   # the ChatGPT app's sign-ins; the gateway link above never waits on it
        plugin = ensure_plugin(docker, _container(docker, AGENT_APP + '-engine')[0])
    except (ValueError, OSError, subprocess.SubprocessError) as e:
        plugin = {'plugin': 'error', 'error': str(e)[:200], 'changed': False, 'managed': False}

    def edit(probe):
        eng = _container(docker, AGENT_APP + '-engine')[0]
        # Only a plugin this link installed is enabled: an owner's own copy stays as he left it (opt-in).
        env = ['-e', 'WIZARD_LINK_PLUGIN=' + PLUGIN_NAME, '-e', 'WIZARD_LINK_ACCOUNT_CHANGES=' + ACCOUNT_CHANGES] \
            if plugin.get('managed') else []
        q = subprocess.run(docker + ['exec', '-i', '-u', '1000:1000', *env, eng, HERMES_PY, '-c', EDIT,
                                     url, MCP_NAME, SKILLS_TARGET] + (['probe'] if probe else []),
                           input=token + '\n', capture_output=True, text=True, timeout=90)
        if q.returncode:
            raise ValueError('agent config not linked: ' + (q.stderr or q.stdout)[-300:])
        return json.loads(q.stdout.strip().splitlines()[-1])

    first = edit(probe=False)
    changed = mount_changed or plugin['changed'] or first['config_changed'] or first['env_changed']
    restarted = False
    if changed and restart:
        rt = c.runtipi()
        urn = f'{AGENT_APP}:{store}'
        rt.req('POST', f'/app-lifecycle/{urn}/stop', {}, timeout=300)
        rt.wait_status(urn, {'stopped'}, timeout=600)
        rt.req('POST', f'/app-lifecycle/{urn}/start', {}, timeout=300)
        rt.wait_status(urn, {'running'}, timeout=900)
        restarted = True
    check = edit(probe=True)
    return {'gateway': url, 'skills_dir': SKILLS_TARGET, 'mount_changed': mount_changed, 'files_changed': files_changed,
            'chat_files_changed': chat_files_changed,
            **({'files_error': files_error} if files_error else {}), 'plugin': plugin['plugin'],
            **({'plugin_error': plugin['error']} if plugin.get('error') else {}),
            'config_changed': first['config_changed'], 'env_changed': first['env_changed'],
            'restart_required': changed and not restarted, 'restarted': restarted,
            'gateway_status': check.get('gateway_status'), 'skills_visible': check.get('skills_visible'),
            'linked': check.get('gateway_status') == 200 and not check['config_changed'] and not check['env_changed']}


def main(argv=None):
    import argparse
    import sys
    ap = argparse.ArgumentParser(prog='wam agent-link', description=(__doc__ or '').split('\n\n')[0])
    ap.add_argument('--no-restart', action='store_true', help='leave the agent running; report restart_required')
    a = ap.parse_args(argv)
    from .cli import Config
    try:
        out = link(Config(), restart=not a.no_restart)
    except (OSError, ValueError, subprocess.SubprocessError, yaml.YAMLError) as e:
        print(f'agent-link: {e}', file=sys.stderr)
        return 1
    print(json.dumps(out, indent=2))
    return 0 if out['linked'] or out['restart_required'] else 1
