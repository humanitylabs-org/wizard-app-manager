"""WAM#1470: an App Index that unlists an app only because GitHub rate-limited (or failed) its re-check still installs
the release it last listed, so a fresh Wizard is not left without Tinfoil. Real check failures still refuse."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from wam import index

SHA = "142ce1731b46a9886346e9b15755187a72492878"


def record(failures, listed=False, commit: str | None = SHA):
    """What the live index (before wizard-app-index#35) answers for an app its re-check unlisted."""
    rec = {"repo": "humanitylabs-org/wizard-tinfoil", "publisher": "humanitylabs-org", "id": "wizard-tinfoil",
           "listed": listed, "last_check": {"commit": None, "ok": False, "failures": failures}}
    if commit:
        rec["install"] = {"git": "https://github.com/humanitylabs-org/wizard-tinfoil", "commit": commit}
    return rec


@pytest.fixture
def served(monkeypatch):
    """A real HTTP index on 127.0.0.1 serving one record, so index._get runs for real."""
    monkeypatch.delenv("WAM_PUBLISHERS", raising=False)
    doc = {}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps(doc["rec"]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):  # noqa: A002 - quiet test server
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield doc, f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.mark.parametrize("fails", [["GitHub returned 429"], ["GitHub returned 503"],
                                   ["GitHub did not answer; will retry"],
                                   ["GitHub did not serve wizard.md: 429; will retry"]])
def test_github_outage_keeps_last_listed_release(served, fails, capsys):
    doc, url = served
    doc["rec"] = record(fails)
    rec = index.resolve(url, "humanitylabs-org/wizard-tinfoil")
    assert rec["install"]["commit"] == SHA and rec["id"] == "wizard-tinfoil"
    assert "using its last listed release" in capsys.readouterr().err


@pytest.mark.parametrize("fails", [["wizard.md: missing"], ["GitHub returned 429", "compose: host network"],
                                   ["repo not found or not public"], ["renamed to someone/else"], []])
def test_real_failures_still_refuse(served, fails):
    doc, url = served
    doc["rec"] = record(fails)
    with pytest.raises(index.IndexError_, match="not listed in the index"):
        index.resolve(url, "humanitylabs-org/wizard-tinfoil")


def test_outage_without_a_listed_release_refuses(served):
    doc, url = served
    doc["rec"] = record(["GitHub returned 429"], commit=None)   # never listed: nothing to fall back to
    with pytest.raises(index.IndexError_, match="GitHub returned 429"):
        index.resolve(url, "humanitylabs-org/wizard-tinfoil")


def test_install_prepares_last_listed_release_as_standard_pin(served, monkeypatch):
    """The App Manager's index store sees listed apps only, so wam prepares the commit itself with a Standard pin
    (`.wizard-selection`, freed by app_updates.unpin_standard once it runs) instead of asking for a GitHub login."""
    from types import SimpleNamespace

    from wam import cli, private, release_pins, test_catalog
    doc, url = served
    doc["rec"] = record(["GitHub returned 429"])
    monkeypatch.setattr(release_pins, "resolve", lambda ref: None)
    monkeypatch.setattr(test_catalog, "resolve", lambda ref: None)
    seen = {}

    def prepare(root, store, repo, tok=None, **kw):
        seen.update(repo=repo, **kw)
        return {"id": "wizard-tinfoil", "repo": repo, "install": {"commit": kw["source_pin"]["commit"]}}

    monkeypatch.setattr(private, "prepare", prepare)
    c = SimpleNamespace(index=url, runtipi_root="/nowhere", private_apps={}, home=None)
    rec = cli.resolve_any(c, "humanitylabs-org/wizard-tinfoil")
    assert rec["install"]["commit"] == SHA
    assert seen == {"repo": "humanitylabs-org/wizard-tinfoil", "source": "standard",
                    "source_pin": {"id": "wizard-tinfoil", "repo": "humanitylabs-org/wizard-tinfoil", "commit": SHA}}
