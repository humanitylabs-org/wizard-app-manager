"""`wam backup undo` run again after one that ended as `undo-failed` (#1858).

That undo did all its steps and then found differences; the apps were started again and the Wizard was used. So the next
one looks only at what was reported, and at apps whose step did not finish: everything else was found right, and what
changed there since is the owner's own use. The report is the pair digest-before.json / digest-after.json.
"""
from __future__ import annotations

PARTS = ("app-data", "user-config", "apps")       # the Runtipi folders of one app
Details = dict[str, dict[str, dict]]              # digest tree -> relative path -> fingerprint (box.tree_digest)


def changed(before: Details, after: Details) -> set[tuple[str, str]]:
    """(tree, path) of every entry that is not the same in both."""
    return {(tree, path) for tree in set(before) | set(after)
            for path in set(before.get(tree, {})) | set(after.get(tree, {}))
            if before.get(tree, {}).get(path) != after.get(tree, {}).get(path)}


def app_of(tree: str, path: str) -> str | None:
    """The Runtipi app (`<id>:<store>`) an entry belongs to."""
    parts = path.split("/")
    return f"{parts[1]}:{parts[0]}" if tree.startswith("runtipi/") and len(parts) > 1 else None


class Scope:
    """What a comparison looks at: single entries, and whole apps without the parts undo never replaces in them."""

    def __init__(self, entries: set[tuple[str, str]], apps: dict[str, list[str]] | None = None) -> None:
        """`apps`: urn -> paths inside its app-data folder that stay on the box (the agents' homes)."""
        self.entries = set(entries)
        self.kept = {f"{store}/{app_id}": keep for urn, keep in (apps or {}).items()
                     for app_id, store in [urn.split(":")]}
        self.parents = {(tree, path[:i]) for tree, path in self.entries for i, c in enumerate(path) if c == "/"}

    def in_app(self, tree: str, path: str) -> bool:
        if tree not in {f"runtipi/{p}" for p in PARTS}:
            return False
        parts = path.split("/")
        app, rel = "/".join(parts[:2]), "/".join(parts[2:])
        return app in self.kept and not (tree == "runtipi/app-data" and any(
            rel == k or rel.startswith(k + "/") for k in self.kept[app]))

    def has(self, tree: str, path: str) -> bool:
        return (tree, path) in self.entries or self.in_app(tree, path)

    def skips(self, tree: str, path: str, is_dir: bool) -> bool:
        """For box_digest: nothing at or below this path is looked at."""
        if self.has(tree, path) or is_dir and (tree, path) in self.parents:
            return False
        return not (is_dir and tree.startswith("runtipi/") and any(a.startswith(path + "/") for a in self.kept))

    def onto(self, before: Details, now: Details) -> Details:
        """`before` with what this scope covers as it is now: a difference can only be inside the scope."""
        return {tree: {**{p: v for p, v in before.get(tree, {}).items() if not self.has(tree, p)},
                       **{p: v for p, v in now.get(tree, {}).items() if self.has(tree, p)}}
                for tree in set(before) | set(now)}


def unfinished_from_notes(steps: list[dict], notes: list[str]) -> None:
    """Mark the finished steps of a journal written before steps carried `undone`: all but the ones a note names."""
    failed = {n.split(": ", 1)[0] for n in notes
              if ": missing from Runtipi; skipped" not in n and ": start failed: " not in n}
    for s in steps:
        if s.get("urn") not in failed:
            s["undone"] = True
