"""Network load on /api/system/load (wizard-ux#2174: Settings › Network and its Home card)."""
import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

from wam import cli, resources

HEAD = "Inter-|   Receive                                                |  Transmit\n face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed\n"


def dev(path, rows):
    path.write_text(HEAD + "".join(f"{n:>6}: {rx} 10 0 0 0 0 0 0 {tx} 10 0 0 0 0 0 0\n" for n, rx, tx in rows))


class Clock:
    def __init__(self, t=100.0):
        self.t = t

    def __call__(self):
        return self.t


def test_rate_over_the_real_interfaces_only(tmp_path):
    """A host whose sysfs shows no network card: every interface but loopback, containers and tunnels."""
    f, clock = tmp_path / "dev", Clock()
    resources._net_last.clear()
    dev(f, [("lo", 10**9, 10**9), ("eth0", 1000, 500), ("docker0", 7, 7), ("veth12ab", 9, 9), ("tailscale0", 5, 5), ("wlan0", 0, 0)])
    naps = []

    def nap(s):   # the first reading takes a second one half a second later
        naps.append(s)
        clock.t += 0.5
        dev(f, [("lo", 2 * 10**9, 2 * 10**9), ("eth0", 1000 + 50_000, 500 + 5_000), ("docker0", 10**8, 10**8), ("wlan0", 1_000, 0)])

    got = resources.net_load(str(f), clock, nap, sys_net=str(tmp_path / "no-sysfs"))
    assert naps == [0.5]
    assert got == {"netRxBps": 102_000, "netTxBps": 10_000}, "eth0 + wlan0 only: loopback, Docker, veths, Tailscale left out"
    # The next poll (15 s later) uses the kept reading: no nap.
    clock.t += 15
    dev(f, [("eth0", 1000 + 50_000 + 150_000, 500 + 5_000 + 30_000), ("wlan0", 1_000, 0)])
    got = resources.net_load(str(f), clock, lambda s: naps.append(s), sys_net=str(tmp_path / "no-sysfs"))
    assert naps == [0.5]
    assert got == {"netRxBps": 10_000, "netTxBps": 2_000}


def test_a_bond_vlan_or_bridge_over_the_cards_is_not_counted_twice(tmp_path):
    f, sysfs, clock = tmp_path / "dev", tmp_path / "sys", Clock()
    resources._net_last.clear()
    for card in ("eth0", "eth1", "wlan0"):
        (sysfs / card / "device").mkdir(parents=True)
    for virtual in ("bond0", "eth0.10", "br0", "lo"):
        (sysfs / virtual).mkdir(parents=True)
    rows = lambda k: [("eth0", 1000 * k, 100 * k), ("eth1", 3000 * k, 300 * k), ("bond0", 4000 * k, 400 * k), ("eth0.10", 900 * k, 90 * k),
                      ("br0", 4000 * k, 400 * k), ("wlan0", 0, 0), ("lo", 10**6 * k, 10**6 * k)]
    dev(f, rows(1))
    def nap(s):
        clock.t += 1
        dev(f, rows(2))
    assert resources.net_load(str(f), clock, nap, sys_net=str(sysfs)) == {"netRxBps": 4000, "netTxBps": 400}, "eth0 + eth1 only, once"


def test_a_counter_reset_or_unreadable_file_gives_no_numbers(tmp_path):
    f, clock = tmp_path / "dev", Clock()
    resources._net_last.clear()
    dev(f, [("eth0", 10_000, 10_000)])
    resources._net_last[str(f)] = (clock.t - 10, 50_000, 50_000)   # bigger than now: the box rebooted
    def nap(s):
        clock.t += 0.5
        dev(f, [("eth0", 10_500, 10_100)])
    none = str(tmp_path / "no-sysfs")
    assert resources.net_load(str(f), clock, nap, sys_net=none) == {"netRxBps": 1_000, "netTxBps": 200}, "starts over from a fresh pair"
    assert resources.net_load(str(tmp_path / "missing"), clock, nap, sys_net=none) == {}
    dev(f, [("lo", 1, 1)])
    resources._net_last.clear()
    assert resources.net_load(str(f), clock, nap, sys_net=none) == {}, "no real interface: nothing"


def test_the_route_carries_the_network_load_and_still_answers_without_it(monkeypatch):
    def req(*args, **kwargs):
        return {k: i + 1 for i, k in enumerate(resources.FIELDS)}
    class Handler(cli.Handler):
        cfg = SimpleNamespace(runtipi=lambda: SimpleNamespace(req=req))
        token = "synthetic-api-token"
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:" + str(server.server_port)
    try:
        monkeypatch.setattr(resources, "net_load", lambda: {"netRxBps": 2048, "netTxBps": 512})
        with urllib.request.urlopen(base + resources.PATH) as r:
            assert json.load(r) == {**{k: i + 1 for i, k in enumerate(resources.FIELDS)}, "netRxBps": 2048, "netTxBps": 512}
        def broken():
            raise OSError("no proc")
        monkeypatch.setattr(resources, "net_load", broken)
        with urllib.request.urlopen(base + resources.PATH) as r:
            assert json.load(r) == {k: i + 1 for i, k in enumerate(resources.FIELDS)}
    finally:
        server.shutdown()
