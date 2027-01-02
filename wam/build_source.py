"""What counts as an app's source, and its hash. Standard library only: it also runs in the agent's container
(agent_files.py), where the rest of wam's checks are not needed."""
from __future__ import annotations

import hashlib
from pathlib import Path

IGNORED = {'.git', '__pycache__', '.pytest_cache', '.builder.json', '.data'}
SECRET_FILES = {'.env', '.env.local', 'auth.json', 'credentials.json', 'token', 'api-token', 'mcp-token'}


def source_files(root):
    root = Path(root).resolve()
    files = []
    for p in sorted(root.rglob('*')):
        rel = p.relative_to(root)
        if any(x in IGNORED for x in rel.parts):
            continue
        if p.is_symlink():
            raise ValueError(f'Source symlink excluded: {rel}')
        if any(x in SECRET_FILES or x.endswith(('.pem', '.key')) for x in rel.parts):
            raise ValueError(f'Potential secret file excluded: {rel}')
        if p.is_file():
            if p.stat().st_size > 10 * 1024 * 1024:
                raise ValueError(f'File exceeds source bundle limit: {rel}')
            files.append(p)
    if sum(p.stat().st_size for p in files) > 25 * 1024 * 1024:
        raise ValueError('Source bundle exceeds 25 MiB.')
    return files


def source_hash(root):
    root = Path(root).resolve()
    h = hashlib.sha256()
    for p in source_files(root):
        b = p.read_bytes()
        h.update(str(p.relative_to(root)).encode() + b'\0' + len(b).to_bytes(8, 'big') + b)
    return h.hexdigest()
