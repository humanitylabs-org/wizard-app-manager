"""Install a Wizard app straight from a private GitHub repo, for people who can see it (the team, before it's public).

The public index only lists public repos. For a private one, `wam` does on this box what the App Manager does for an
indexed app: fetch the repo at its newest commit (with this box's GitHub login), run the same container-safety check,
and write the app into the Wizard store folder. Images are pulled on the host with the same login, so Runtipi finds
them locally. Nothing about a private app is sent to the index.

GitHub login, first found wins: $GITHUB_TOKEN, $GH_TOKEN, the selected Wizard home's github-token,
the legacy ~/.wizard-os/github-token (read-only fallback), `gh auth token`. Private images also need the
`read:packages` scope (`gh auth refresh -s read:packages`).
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

import yaml

from . import registry, wizardmd

CATEGORIES = ("agent", "interface", "app", "system")
IMAGE_VAR = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*(?::?-([^}]*))?\}")


class PrivateError(RuntimeError):
    pass


def token_file() -> Path:
    """This installation's saved login: the only token file sign-in may write or delete."""
    return registry.home() / "github-token"


def saved_token() -> tuple[str, str]:
    """(source, token), with legacy default-home READ compatibility after the selected file.

    A legacy token outside this installation is external (source `env`), like `gh`:
    it remains usable but sign-out must never delete it or its account sidecar.
    """
    selected = token_file()
    legacy = Path.home() / ".wizard-os/github-token"
    paths = [("file", selected)]
    if legacy != selected:
        paths.append(("env", legacy))
    for source, path in paths:
        try:
            saved = path.read_text().strip()
        except OSError:
            continue
        if saved:
            return source, saved
    return "", ""


def _gh_token() -> str:
    try:
        out = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=20)
        return out.stdout.strip() if out.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def logins() -> list[tuple[str, str]]:
    """Every GitHub login on this box as (where it is, token), in the order token() trusts them, each once.
    `gh auth token` is asked only when needed: by pull() when the first login can't read a private image (#1584)."""
    out: list[tuple[str, str]] = []
    for k in ("GITHUB_TOKEN", "GH_TOKEN"):
        if os.environ.get(k):
            out.append((f"${k}", os.environ[k]))
    selected = token_file()
    legacy = Path.home() / ".wizard-os/github-token"
    for path in dict.fromkeys((selected, legacy)):
        try:
            saved = path.read_text().strip()
        except OSError:
            continue
        if saved:
            out.append((str(path).replace(str(Path.home()), "~", 1), saved))
    seen: set[str] = set()
    return [(src, tok) for src, tok in out if not (tok in seen or seen.add(tok))]


def token() -> str:
    found = logins()
    return found[0][1] if found else _gh_token()


def _api(path: str, tok: str) -> dict:
    req = urllib.request.Request(f"https://api.github.com{path}", headers={
        "Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json", "User-Agent": "wizard-app-manager"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise PrivateError(f"GitHub {path} -> {e.code}") from None
    except OSError as e:
        raise PrivateError(f"GitHub unreachable: {e}") from None


def head_commit(repo: str, tok: str) -> str:
    return _api(f"/repos/{repo}/commits/HEAD", tok)["sha"]


def _git_env(tok: str) -> dict:
    """Pass the login as an HTTP header through git's env config, so it never shows in the process list."""
    if not tok:
        return {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    basic = base64.b64encode(f"x-access-token:{tok}".encode()).decode()
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader", "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}"}


def fetch(repo: str, commit: str, dest: Path, tok: str) -> None:
    from . import mirrors
    ref = mirrors.source_ref(repo, commit)
    env = _git_env(tok)

    def git(*args):
        try:
            return subprocess.run(["git", "-c", "advice.detachedHead=false", *args], cwd=dest,
                                  env=env, capture_output=True, text=True, timeout=300, check=True)
        except (OSError, subprocess.SubprocessError) as e:
            raise PrivateError(f"git {args[0]} {repo} failed") from e

    def init():
        shutil.rmtree(dest, ignore_errors=True)
        dest.mkdir(parents=True, exist_ok=True)
        git("init", "-q")

    init()
    try:
        git("fetch", "-q", "--depth", "1", f"https://github.com/{repo}", commit)
    except PrivateError:
        # Start clean: never let an old FETCH_HEAD or partial origin tree win.
        init()
        bundle = dest / ".git" / "curator.bundle"
        try:
            mirrors.download_bundle(repo, commit, bundle)
            git("fetch", "-q", str(bundle), ref)
        except (OSError, ValueError) as e:
            raise PrivateError(f"curator source unavailable for {repo}@{commit}") from e
        finally:
            bundle.unlink(missing_ok=True)
    git("checkout", "-q", "FETCH_HEAD")
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=dest, env=env,
                          capture_output=True, text=True, check=True).stdout.strip()
    if head != commit:
        shutil.rmtree(dest, ignore_errors=True)
        raise PrivateError(f"{repo}: fetched {head}, expected {commit}")


def images(compose: dict) -> list[str]:
    """Image names with ${VAR:-default} resolved to the default (what Runtipi will run unless the owner overrides)."""
    out = []
    for svc in (compose.get("services") or {}).values():
        img = IMAGE_VAR.sub(lambda m: m.group(1) or "", str((svc or {}).get("image") or "")).strip()
        if img and img not in out:
            out.append(img)
    return out


def pull(image: str, tok: str) -> None:
    """Pull on the host unless the image is already here. Uses a throwaway Docker login, never saved on the box.
    #1610: the recipe then says `pull_policy: missing`, so Runtipi never pulls it again; a tag already here is
    refreshed here instead (a digest-pinned image never changes), and the copy here is kept if that fails."""
    have = subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode == 0
    if have and "@sha256:" in image:
        return
    if subprocess.run(["docker", "pull", "-q", image], capture_output=True).returncode == 0:
        return
    if not image.startswith("ghcr.io/"):
        if have:
            return
        raise PrivateError(f"could not pull {image}")
    # #1584: the first login may be an older saved one without read:packages while `gh auth refresh -s read:packages`
    # gave gh a newer one: try each login on the box before giving up, and say which were tried.
    found = logins()
    tokens = [x for x in found if x[1] == tok] or ([("the given login", tok)] if tok else [])
    tokens += [x for x in found if x[1] != tok]
    tried = []
    if (gh := _gh_token()) and gh not in {t for _, t in tokens}:
        tokens.append(("`gh auth token`", gh))
    for src, t in tokens:
        tried.append(src)
        with tempfile.TemporaryDirectory() as cfg:
            env = {**os.environ, "DOCKER_CONFIG": cfg}
            login = subprocess.run(["docker", "login", "ghcr.io", "-u", "x-access-token", "--password-stdin"],
                                   input=t, env=env, capture_output=True, text=True)
            if login.returncode == 0 and subprocess.run(["docker", "pull", "-q", image], env=env, capture_output=True,
                                                        text=True).returncode == 0:
                return
    if have:
        return
    raise PrivateError(f"could not pull {image}: no GitHub login on this box can read it (tried: "
                       f"{', '.join(tried) or 'none'}). Run `gh auth refresh -s read:packages` (or set GITHUB_TOKEN "
                       f"with read:packages), or ask the owner to make the package public")


def write_sealed_bootstrap(runtipi_root, store, app_id, compose):
    """Keep a provisioned local provider off Runtipi's implicit public network."""
    import textwrap
    mains = [(name, svc) for name, svc in compose.get('services', {}).items()
             if (svc.get('x-runtipi') or {}).get('is_main')]
    if len(mains) != 1:
        raise PrivateError('private provider requires exactly one main service')
    name, svc = mains[0]
    nets = svc.get('networks') or []
    if (not isinstance(nets, (list, dict)) or not nets or
            any(not (compose.get('networks', {}).get(n) or {}).get('internal') for n in nets)):
        raise PrivateError('private provider bootstrap networks must all be internal')
    override = runtipi_root / 'user-config' / store / app_id / 'docker-compose.yml'
    header = '# WAM private-provider internal bootstrap\n'
    if override.exists() and not override.read_text().startswith(header):
        raise PrivateError('private provider bootstrap conflicts with existing user Compose override')
    override.parent.mkdir(parents=True, exist_ok=True)
    body = yaml.safe_dump({name: {'networks': list(nets)}}, sort_keys=False)
    body = body.replace('networks:', 'networks: !override', 1)
    override.write_text(header + 'services:\n' + textwrap.indent(body, '  '))


def _check_link(src: Path, app_id: str) -> dict:
    """Apply the shipped wizard.md rules to unlisted code, before any preparation."""
    checks = wizardmd.check(src)
    if not wizardmd.passed(checks):
        raise PrivateError('link wizard.md check failed: ' + '; '.join(wizardmd.failures(checks)))
    manifest = wizardmd.front_matter((src / 'wizard.md').read_text())
    if manifest.get('id') != app_id:
        raise PrivateError('link app identity mismatch')
    return manifest


def resolve_link(repo: str, commit: str, app_id: str) -> dict:
    """Resolve only a GitHub identity + immutable SHA; no browser-provided metadata."""
    if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*', repo)
            or not re.fullmatch(r'[0-9a-f]{40}', commit)
            or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}', app_id)):
        raise PrivateError('invalid link selection')
    with tempfile.TemporaryDirectory() as tmpdir:
        src = Path(tmpdir) / 'src'
        fetch(repo, commit, src, token())
        manifest = _check_link(src, app_id)
    return {'id': app_id, 'repo': repo, 'commit': commit,
            'uses': manifest.get('uses') or [], 'source': 'link'}


def prepare(runtipi_root: Path, store: str, repo: str, tok: str | None = None, *, release: dict | None = None,
            expected_id: str | None = None, source_pin: dict | None = None, source: str | None = None,
            stock: bool = False) -> dict:
    """Fetch `repo` (owner/name) at its newest commit into the Wizard store folder and pull its images.
    Returns an index-like record: {id, repo, uses, private: True, install: {commit}}. `stock`: see write_recipe."""
    source = source or os.environ.get('WAM_INSTALL_SOURCE') or ('standard' if source_pin else 'owner-private')
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}', source):
        raise PrivateError('invalid install source')
    if source == 'link' and not source_pin:
        raise PrivateError('link requires an immutable source pin')
    tok = tok or token()
    if not tok and not source_pin:
        raise PrivateError(f"{repo} isn't in the public index and this box has no GitHub login. Run `gh auth login` "
                           f"with an account that can see it, or set GITHUB_TOKEN")
    if release and (release.get('repo') != repo or not re.fullmatch(r'[0-9a-f]{40}', release.get('commit', ''))):
        raise PrivateError('invalid private source pin')
    if source_pin and (source_pin.get('repo') != repo or
                       not re.fullmatch(r'[0-9a-f]{40}', source_pin.get('commit', ''))):
        raise PrivateError('invalid release source pin')
    if release:
        from .test_catalog import check_architecture
        check_architecture(release)
    commit = source_pin['commit'] if source_pin else release['commit'] if release else head_commit(repo, tok)
    with tempfile.TemporaryDirectory() as tmpdir:
        src = Path(tmpdir) / "src"
        fetch(repo, commit, src, tok)
        if source == 'link':
            assert source_pin is not None
            _check_link(src, source_pin['id'])
        wtext = (src / "wizard.md").read_text() if (src / "wizard.md").is_file() else ""
        if not wtext:
            raise PrivateError(f"{repo}: no wizard.md")
        d = wizardmd.front_matter(wtext)
        app_id = str(d.get("id") or "")
        if expected_id is not None and app_id != expected_id:
            raise PrivateError(f"alias {expected_id!r} does not match manifest id {app_id!r}; nothing installed")
        if release and app_id != release['id']:
            raise PrivateError('pinned app identity mismatch')
        if source_pin and app_id != source_pin['id']:
            raise PrivateError('release app identity mismatch')
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}", app_id):
            raise PrivateError(f"{repo}: bad id {app_id!r}")
        rt = d.get("runtime") or {}
        cfg_p, comp_p = src / str(rt.get("config", "")), src / str(rt.get("compose", ""))
        if not cfg_p.resolve().is_relative_to(src.resolve()) or not comp_p.resolve().is_relative_to(src.resolve()):
            raise PrivateError('runtime files must stay inside fetched source')
        if not cfg_p.is_file() or not comp_p.is_file():
            raise PrivateError(f"{repo}: wizard.md runtime.config/compose missing")
        ctext = comp_p.read_text()
        risks = wizardmd.compose_risks(ctext)
        if risks:
            raise PrivateError(f"{repo} asks for host-level access: {'; '.join(risks)}")
        compose = yaml.safe_load(ctext) or {}
        if source_pin and source_pin.get('image'):
            mains = [svc for svc in compose.get('services', {}).values()
                     if (svc.get('x-runtipi') or {}).get('is_main')]
            if len(mains) != 1:
                raise PrivateError('release image requires exactly one main Compose service')
            mains[0]['image'] = source_pin['image']
            mains[0]['pull_policy'] = 'if_not_present'
        if release:
            from .test_catalog import preload
            loaded = preload(release, tok)
            if loaded:
                matched = 0
                for svc in compose.get('services', {}).values():
                    resolved = IMAGE_VAR.sub(lambda m: m.group(1) or '', str(svc.get('image', '')))
                    if resolved.split('@')[0] == loaded['image'].split('@')[0]:
                        svc['image'] = loaded['image_id']
                        svc['pull_policy'] = 'never'
                        matched += 1
                if not matched:
                    raise PrivateError('catalog image does not match pinned Compose')
        from .mirrors import resolve_images
        resolve_images(compose)
        # Packaging (source | build | image): copy the pinned code where the containers mount or build it.
        from . import packaging
        try:
            target = packaging.source_dir(packaging.app_data_root(runtipi_root), store, app_id, commit)
            # Compose builds inside Runtipi at /app-data; source copies and APP_SOURCE_DIR stay host-side.
            # Derive this view from the logical identity, never from names in the host's ancestor path.
            build_root = (str(packaging.source_dir(Path('/app-data'), store, app_id, commit))
                          if rt.get('package') == 'build' else None)
            packaging.prepare_package(rt.get("package"), compose, src, target, app_id, commit,
                                      build_root=build_root)
        except packaging.PackagingError as e:
            raise PrivateError(f"{repo}: {e}") from e
        # Runtipi pulls public release images through its normal install path. A fresh
        # sudo user need not have Docker socket access or a registry login on the CLI.
        # A share link may name a private repo whose images sit in private GHCR: preload those with the
        # server-side login. Best effort, so a public link on a box without Docker CLI access still installs.
        if not source_pin or (source == 'link' and tok):
            pulled: dict[str, bool] = {}
            for svc in (compose.get("services") or {}).values():
                found = images({"services": {"s": svc}}) if isinstance(svc, dict) and not svc.get("build") else []
                if not found:
                    continue
                img = found[0]
                if img not in pulled:
                    try:
                        pull(img, tok)
                        pulled[img] = True
                    except (PrivateError, OSError):
                        if not source_pin:
                            raise
                        pulled[img] = False
                # #1610: Runtipi's update runs `compose pull` with no registry login, which a private image refuses
                # even when it is already here: use the copy this box's login just pulled.
                if pulled[img]:
                    svc.setdefault("pull_policy", "missing")

        dst = runtipi_root / "repos" / store / "apps" / app_id
        old_tipi = 0
        if (dst / "config.json").is_file():
            try:
                old_tipi = int(json.loads((dst / "config.json").read_text()).get("tipi_version") or 0)
            except (ValueError, json.JSONDecodeError):
                old_tipi = 0
        have = (dst / ".wizard-commit").read_text().strip() if (dst / ".wizard-commit").is_file() else ""
        rec = {"id": app_id, "repo": repo, "uses": d.get("uses") or [], "private": True, "install": {"commit": commit}}
        if have == commit and not release and not source_pin and 'chats' not in (d.get('provides') or []):
            return rec

        write_recipe(runtipi_root, store, src, d, wtext, cfg_p, compose, commit,
                     source_url=f"https://github.com/{repo}",
                     source_doc={"repo": repo, "git": f"https://github.com/{repo}", "private": True, "source": source},
                     selection={"repo": repo, "commit": commit} if (release or source_pin) else None,
                     stock=stock)
    return rec


def write_recipe(runtipi_root: Path, store: str, src: Path, d: dict, wtext: str, cfg_p: Path, compose: dict,
                 commit: str, *, source_url: str, source_doc: dict, selection: dict | None,
                 stock: bool = False) -> None:
    """Write the checked app `src` (manifest `d`, text `wtext`) into the Wizard store folder
    `repos/<store>/apps/<id>`: config, compose, description, wizard.md, skill, logo, `.wizard-commit`,
    `.wizard-source` = `source_doc` and, when given, the `.wizard-selection` pin. Shared by prepare (a GitHub fetch)
    and agent_builds (a snapshot of what the owner's agent built on this box). `stock`: in the shape stock Runtipi runs
    (stock_recipe; the App Manager finishes a recipe itself)."""
    from . import stock_private, stock_runtipi
    app_id = str(d["id"])
    stock = stock and not stock_private.on_docker_volumes(runtipi_root, stock_runtipi._home(None), app_id)
    dst = runtipi_root / "repos" / store / "apps" / app_id
    old_tipi = 0
    if (dst / "config.json").is_file():
        try:
            old_tipi = int(json.loads((dst / "config.json").read_text()).get("tipi_version") or 0)
        except (ValueError, json.JSONDecodeError):
            old_tipi = 0
    have = (dst / ".wizard-commit").read_text().strip() if (dst / ".wizard-commit").is_file() else ""
    cfg = json.loads(cfg_p.read_text())
    cfg["id"] = app_id
    # Runtipi requires source even when a valid private manifest omitted it.
    # Bind it to the fetched repository, never to a catalog/browser URL.
    cfg["source"] = source_url
    cat = d.get("category")
    cfg["categories"] = [cat if cat in CATEGORIES else ("agent" if d.get("type") == "agent" else "app")]
    # A new commit is an update; the same commit prepared again (a release-pinned default re-resolved after its
    # install, a second bootstrap) is not, or a fresh box shows "Version 4 · latest 5 · Update ready" at once.
    cfg["tipi_version"] = max(int(cfg.get("tipi_version") or 1), old_tipi + 1 if have and have != commit else old_tipi)
    cfg["short_desc"] = cfg.get("short_desc") or str(d.get("summary") or "")
    for svc in (compose.get("services") or {}).values():   # box-only by default, like the App Manager does
        xr = (svc or {}).get("x-runtipi") or {}
        if xr.get("is_main") and xr.get("internal_port") and not svc.get("ports"):
            svc["ports"] = [f"127.0.0.1:${{APP_PORT}}:{xr['internal_port']}"]

    if stock:
        from . import packaging, stock_recipe
        compose = stock_recipe.compose(compose, runtipi_root, packaging.source_dir(
            packaging.app_data_root(runtipi_root), store, app_id, commit))
        cfg = stock_recipe.config(cfg, d)
    # Runtipi otherwise adds its public shared network to every is_main service.
    # Preserve the declared internal bootstrap through a final Compose override.
    if (d.get('private_inference') or {}).get('provisioning_service'):
        write_sealed_bootstrap(runtipi_root, store, app_id, compose)


    from . import recipe_dir
    tmp = recipe_dir.staging(dst)
    (tmp / "metadata").mkdir(parents=True)
    (tmp / "config.json").write_text(json.dumps(cfg, indent=2) + "\n")
    (tmp / "docker-compose.yml").write_text(yaml.safe_dump(compose, sort_keys=False))
    body = wizardmd.body(wtext)
    (tmp / "metadata" / "description.md").write_text(("" if body.startswith("# ") else f"# {d.get('name') or app_id}\n\n") + body + "\n")
    (tmp / "wizard.md").write_text(wtext)
    from . import chats_views
    chats_views.prepare(src, tmp, d, commit)
    if isinstance(d.get("skill"), str) and (src / d["skill"]).is_file():
        shutil.copy2(src / d["skill"], tmp / "SKILL.md")
    for cand in (cfg_p.parent / "metadata" / "logo.jpg", src / str(d.get("icon") or "-"), cfg_p.parent / "logo.jpg"):
        if cand.is_file():
            shutil.copy2(cand, tmp / "metadata" / "logo.jpg")
            break
    if (cfg_p.parent / "data").is_dir():
        shutil.copytree(cfg_p.parent / "data", tmp / "data")
    (tmp / ".wizard-commit").write_text(commit + "\n")
    (tmp / ".wizard-source").write_text(json.dumps(source_doc) + "\n")
    if selection:
        (tmp / ".wizard-selection").write_text(json.dumps(selection) + "\n")
    # Never rmtree-then-rename: Runtipi (root) rewrites this folder, so rmtree can silently leave files.
    recipe_dir.replace(tmp, dst)
