"""#1584: a private image pull tried only the first GitHub login. An older saved ~/.wizard-os/github-token without
read:packages won over the `gh auth token` that `gh auth refresh -s read:packages` had just fixed, and the error
then told the owner to run that same `gh auth refresh`."""
import os
import subprocess

import pytest

from wam import private, registry

IMAGE = "ghcr.io/humanitylabs-org/wizard-thai:sha-1"
OLD, GOOD = "ghp_old_without_packages", "gho_new_with_read_packages"


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A fake docker: the image is not here, an anonymous pull fails, only GOOD's ghcr login can pull it.
    `gh auth token` answers GOOD; the legacy ~/.wizard-os/github-token holds OLD."""
    home = tmp_path / "home"
    (home / ".wizard-os").mkdir(parents=True)
    (home / ".wizard-os/github-token").write_text(OLD + "\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(registry, "home", lambda: tmp_path / "wizard-home")
    for k in ("GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    seen = {"logins": [], "gh": GOOD}

    def run(args, input=None, env=None, **k):
        if args[:3] == ["gh", "auth", "token"]:
            return subprocess.CompletedProcess(args, 0 if seen["gh"] else 1, seen["gh"] + "\n", "")
        if args[:2] == ["docker", "login"]:
            seen["logins"].append(input)
            (open(os.path.join(env["DOCKER_CONFIG"], "who"), "w")).write(input)
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[:2] == ["docker", "pull"]:
            who = os.path.join((env or {}).get("DOCKER_CONFIG", "/nonexistent"), "who")
            ok = os.path.exists(who) and open(who).read() == GOOD
            return subprocess.CompletedProcess(args, 0 if ok else 1, "", "denied")
        return subprocess.CompletedProcess(args, 1, "", "")   # docker image inspect: not here
    monkeypatch.setattr(private.subprocess, "run", run)
    return seen


def test_saved_login_without_packages_falls_back_to_gh(box):
    assert private.token() == OLD   # the read order for repos is unchanged
    private.pull(IMAGE, private.token())
    assert box["logins"] == [OLD, GOOD]


def test_error_names_every_login_it_tried_and_never_a_token(box, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_env")
    box["gh"] = "gho_other"
    with pytest.raises(private.PrivateError) as e:
        private.pull(IMAGE, private.token())
    msg = str(e.value)
    assert box["logins"] == ["ghp_env", OLD, "gho_other"]
    assert "tried: $GITHUB_TOKEN, ~/.wizard-os/github-token, `gh auth token`" in msg
    assert not any(t in msg for t in ("ghp_env", OLD, "gho_other"))


def test_same_token_is_tried_once(box):
    box["gh"] = OLD
    with pytest.raises(private.PrivateError, match=r"tried: ~/.wizard-os/github-token\)"):
        private.pull(IMAGE, OLD)
    assert box["logins"] == [OLD]
