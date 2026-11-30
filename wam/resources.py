"""Read-only numeric host resources. Runtipi credentials never leave this process.

The exact Tailscale Serve route exposes this projection, not the manager API.
No authentication headers supplied by a browser are forwarded to Runtipi.
"""
import math
import os
import shutil
import time

FIELDS = ('cpuLoad', 'percentUsedMemory', 'percentUsed', 'memoryTotal', 'diskUsed', 'diskSize')
PATH = '/api/system/load'
DEVICES_PATH = '/api/system/devices'   # served by devices.py (wizard-app-manager#568)
PUBLISHED = (PATH, DEVICES_PATH)


def _host_disk(path):
    """Host disk in whole GiB, rounded like the App Manager does. None when it cannot be read."""
    try:
        u = shutil.disk_usage(path)
    except OSError:
        return None
    size, free = round(u.total / 1024 ** 3), round(u.free / 1024 ** 3)
    if size <= 0:
        return None
    return {'diskSize': size, 'diskUsed': size - free, 'percentUsed': round((size - free) / size * 100)}


def read(rt, disk_path=None):
    raw = rt.req('GET', '/system/load', timeout=8)
    if not isinstance(raw, dict):
        raise ValueError('invalid resource snapshot')
    out = {k: v if type(v := raw.get(k)) in (int, float) and math.isfinite(v) else None for k in FIELDS}
    # Inside its container the App Manager can see no host filesystem and reports disk as 0 GiB of 0 GiB.
    # This host process can: fill the three disk fields from the Runtipi data disk instead of showing an empty meter.
    if not out.get('diskSize') and disk_path is not None and (disk := _host_disk(disk_path)):
        out.update(disk)
    return out


# Network load (wizard-ux#2174, Settings › Network and its Home card): the bytes per second this server receives and
# sends. Read from the host's /proc/net/dev: two counter readings, the rate between them. The last reading is kept in
# this process; when it is missing or older than a minute, a second one is taken half a second later. Each packet is
# counted once: only the physical network cards (those with a /sys/class/net/<name>/device), so a bond, VLAN or bridge
# on top of them, container veths and VPN tunnels are not added again. A host whose cards show no device (some virtual
# machines and containers) falls back to every interface except loopback, container and tunnel names.
NET_DEV = '/proc/net/dev'
SYS_NET = '/sys/class/net'
NET_SKIP = ('lo', 'docker', 'veth', 'br-', 'virbr', 'cni', 'flannel', 'tailscale', 'wg', 'zt', 'tun', 'tap', 'vxlan')
_net_last = {}


def _net_bytes(path=NET_DEV, sys_net=SYS_NET):
    """(received, sent) bytes over the real interfaces since boot, or None when they cannot be read."""
    try:
        lines = open(path, encoding='ascii', errors='replace').read().splitlines()[2:]
    except OSError:
        return None
    rows = {}
    for line in lines:
        name, sep, rest = line.partition(':')
        name, fields = name.strip(), rest.split()
        if not sep or not name or len(fields) < 9:
            continue
        try:
            rows[name] = (int(fields[0]), int(fields[8]))
        except ValueError:
            continue
    cards = [n for n in rows if n != 'lo' and os.path.exists(os.path.join(sys_net, n, 'device'))]
    use = cards or [n for n in rows if not n.startswith(NET_SKIP)]
    if not use:
        return None
    return sum(rows[n][0] for n in use), sum(rows[n][1] for n in use)


def net_load(path=NET_DEV, clock=time.monotonic, nap=time.sleep, gap=0.5, sys_net=SYS_NET):
    """{'netRxBps', 'netTxBps'} (whole bytes per second), or {} when the counters cannot be read."""
    now, got = clock(), _net_bytes(path, sys_net)
    if got is None:
        return {}
    last = _net_last.get(path)
    if not last or not 0 < now - last[0] <= 60 or got[0] < last[1] or got[1] < last[2]:
        nap(gap)
        last, now, got = (now, *got), clock(), _net_bytes(path, sys_net)
        if got is None:
            return {}
    _net_last[path] = (now, *got)
    dt = now - last[0]
    if dt <= 0 or got[0] < last[1] or got[1] < last[2]:   # a counter reset (reboot, interface gone): no rate this time
        return {}
    return {'netRxBps': round((got[0] - last[1]) / dt), 'netTxBps': round((got[1] - last[2]) / dt)}


def publish(host, port, api_port, apply=True, path=PATH):
    """Publish just this GET route beside the shell. Never replace an owner's route.

    `path` is one of the exact read-only routes this host API serves for the shell: /api/system/load (here) and
    /api/system/devices (devices.py). Each is published on its own, never a prefix."""
    from . import links
    if path not in PUBLISHED:
        raise ValueError('not a published resource route')
    target = f'http://127.0.0.1:{api_port}{path}'
    out = {'path': path, 'target': target, 'state': 'ready'}
    if not apply:
        return {**out, 'dry_run': True}
    status = links.route_status(links.serve_status(), host, port, path, target)
    if status == 'conflict':
        raise ValueError('existing resource Serve route differs; left untouched')
    if status == 'missing':
        r = links._run(['tailscale', 'serve', '--bg', f'--https={port}', f'--set-path={path}', target], 60)
        if r.returncode:
            raise ValueError('resource Serve route could not be published')
    if links.route_status(links.serve_status(), host, port, path, target) != 'match':
        raise ValueError('resource Serve route readback did not match')
    return out
