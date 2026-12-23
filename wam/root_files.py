"""Root file operations without sudo, for an apps account that owns Docker but has no sudo (four-user boxes).

`run(['cat'|'install'|'mv', ...])` runs that one coreutils command as root in a throwaway container (no network,
read-only image), with only the folders of the paths it names bind-mounted at their real host paths. Docker group
membership already is root-equivalent; this adds no power, it only removes the need for a sudoers rule.
Used where wam used to fall back to `sudo -n` for files another uid owns (builder_bundle: the agent's config.yaml).
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

ALLOWED = {"cat", "install", "mv"}
ENGINE_SERVICE = "hermes-agent-engine"


def _image(docker: list[str]) -> str:
    """An image with coreutils: the running Hermes engine's (it ships cat/install/mv), else the WAM_ROOT_FILES_IMAGE."""
    img = os.environ.get("WAM_ROOT_FILES_IMAGE", "")
    if img:
        return img
    p = subprocess.run(docker + ["ps", "--filter", f"label=com.docker.compose.service={ENGINE_SERVICE}",
                                 "--format", "{{.Image}}"], capture_output=True, text=True, timeout=15)
    img = (p.stdout or "").strip().splitlines()[0] if (p.stdout or "").strip() else ""
    if not img:
        raise OSError("no running Hermes engine to borrow an image from (set WAM_ROOT_FILES_IMAGE)")
    return img


def run(args: list[str], **kw) -> subprocess.CompletedProcess:
    if not args or args[0] not in ALLOWED:
        raise OSError(f"root_files: {args[:1]} is not an allowed command")
    docker = ["docker"]
    real, mounts = [args[0]], set()
    for a in args[1:]:
        if a.startswith("/"):
            r = Path(a).parent.resolve() / Path(a).name
            mounts.add(str(r.parent))
            real.append(str(r))
        else:
            real.append(a)
    cmd = docker + ["run", "--rm", "-i", "--network", "none", "--read-only", "--log-driver", "none", "-u", "0:0",
                    "--entrypoint", real[0]]
    for m in sorted(mounts):
        cmd += ["-v", f"{m}:{m}"]
    cmd += [_image(docker), *real[1:]]
    kw.setdefault("capture_output", True)
    kw.setdefault("timeout", 60)
    kw.setdefault("check", True)
    return subprocess.run(cmd, **kw)
