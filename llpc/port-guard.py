#!/usr/bin/env python3
"""llpc port-guard — the one ExecStartPre every engine unit shares.

    ExecStartPre=/usr/bin/python3 /home/graffunder/llama-swap/port-guard.py <unit>

Uniform by design: the script looks the unit up in the model registry
(~/llama-swap/mpu_models.py, which reads llama-swap's config.yaml), so each
engine's guard follows from the catalog instead of from a hand-maintained
sibling list inside its unit file. Adding a model needs no guard edit — its
unit calls this with its own name and gets the same treatment as the rest.

Checks, in order (all cheap except the two waits):
  1. The unit is a catalog model. A unit nobody can see through the registry is
     the 2026-11-16 failure mode (backstops evicting a healthy model, probes
     adopting the wrong engine) — refuse to start instead of running invisible.
  2. No OTHER catalog engine is active/activating/deactivating. RAM and the GPU
     are exclusive, so a load into a sibling is a guaranteed OOM or a wrong-
     engine adoption.
  3. The unit's guard file (guards/<unit>.json) is satisfied, when one exists:
     {"require_dir": "/mnt/.../models", "ready_file": "/home/.../all.done"}.
     Generic mechanism: a model that must not start before its files are
     verified (llama-dsv4) or before a mount is up declares it in data, not in
     a bespoke shell guard.
  4. The unit's OWN port has no listener. A predecessor's process can outlive
     its unit state; starting into a held port makes llama-server exit 1 and
     storm Restart=on-failure. Per-engine ports mean this can only ever be our
     own predecessor now.

Exit 0 = safe to start. Exit 1 = refuse, with the reason on stderr (journal).
"""
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mpu_models  # noqa: E402

PORT_WAIT_S = int(os.environ.get("GUARD_PORT_WAIT_S", "150"))
DIR_WAIT_S = int(os.environ.get("GUARD_DIR_WAIT_S", "60"))


def out(msg):
    print(f"port-guard: {msg}", file=sys.stderr, flush=True)


def unit_state(unit):
    try:
        return subprocess.run(
            ["systemctl", "show", unit, "-p", "ActiveState", "--value"],
            capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception as e:
        out(f"cannot read state of {unit}: {e}")
        return "unknown"


def port_busy(port):
    try:
        r = subprocess.run(["ss", "-ltn", f"( sport = :{int(port)} )"],
                           capture_output=True, text=True, timeout=10)
        return "LISTEN" in r.stdout
    except Exception:
        return False


def proc_age(pid):
    """How long `pid` has been running, e.g. '12s old' / '4m12s old'.

    /proc/<pid>/stat field 22 is the start time in clock ticks since boot;
    /proc/stat's btime is the boot instant. Both are cheap reads."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            fields = f.read().rsplit(")", 1)[1].split()
        start_ticks = int(fields[19])
        hz = os.sysconf("SC_CLK_TCK")
        with open("/proc/stat") as f:
            btime = next(ln for ln in f if ln.startswith("btime")).split()[1]
        secs = time.time() - (int(btime) + start_ticks / hz)
    except Exception:
        return "age unknown"
    if secs < 0:
        secs = 0
    if secs < 120:
        return f"{int(secs)}s old"
    if secs < 7200:
        return f"{int(secs // 60)}m{int(secs % 60):02d}s old"
    return f"{int(secs // 3600)}h{int(secs % 3600 // 60):02d}m old"


def port_holder(port):
    """Who holds `port`, as 'comm:pid (4m12s old)', or None when it is free.

    This is the fact the 2026-12-18 failures were missing: the guard only ever
    said 'a predecessor process', so nobody could tell whether the blocker was
    the unit's own dying engine, an orphan from an older run, or an unrelated
    listener that merely shares the port. ss -ltnp names the owner for
    processes this user can see (every engine here runs as this user)."""
    try:
        r = subprocess.run(["ss", "-ltnp", f"( sport = :{int(port)} )"],
                           capture_output=True, text=True, timeout=10)
    except Exception:
        return None
    for line in r.stdout.splitlines():
        m = re.search(r'"\s*([^"]*?)\s*",pid=(\d+)', line)
        if m:
            return f"{m.group(1)}:{m.group(2)} ({proc_age(int(m.group(2)))})"
        if "LISTEN" in line:
            return "a listener this user cannot see the owner of"
    return None


def main():
    if len(sys.argv) < 2:
        out("usage: port-guard.py <unit>")
        return 2
    unit = sys.argv[1].replace(".service", "")
    try:
        reg = mpu_models.check(mpu_models.load())
    except mpu_models.RegistryError as e:
        out(f"registry unusable, refusing to start {unit}: {e}")
        return 1
    model = reg.by_unit(unit)
    if model is None:
        out(f"{unit} is not a model in {mpu_models.CONFIG} — add it to the "
            f"catalog (models.<name> with a unit-keepalive cmd) so the "
            f"backstops, the queue and this guard can see it")
        return 1

    # 2. siblings
    busy = []
    for other in reg.siblings(unit):
        st = unit_state(other)
        if st in ("active", "activating", "deactivating", "reloading"):
            busy.append(f"{other}({st})")
    if busy:
        out(f"refusing to start {unit}: another engine holds the slot — "
            f"{', '.join(busy)}. The swap path (llama-swap / unit-keepalive) "
            f"ejects siblings first; a direct start must stop them explicitly.")
        return 1

    # 3. data-declared gates
    gate = reg.guard(unit)
    want_dir = gate.get("require_dir")
    if want_dir:
        deadline = time.time() + DIR_WAIT_S
        while time.time() < deadline and not os.path.isdir(want_dir):
            time.sleep(2)
        if not os.path.isdir(want_dir):
            out(f"refusing to start {unit}: required directory {want_dir} is "
                f"not mounted")
            return 1
    ready = gate.get("ready_file")
    if ready:
        ready = os.path.expanduser(ready)
        if not os.path.exists(ready):
            out(f"refusing to start {unit}: readiness sentinel {ready} is "
                f"missing (model files not verified yet)")
            return 1

    # 4. own port
    holder = port_holder(model.port)
    if holder:
        out(f"{unit}: port :{model.port} held by {holder} — waiting up to "
            f"{PORT_WAIT_S}s for it to exit (this unit's TimeoutStartSec must "
            f"exceed that patience, or systemd kills the wait at its start "
            f"timeout and the load can never start)")
        waited = time.time()
        deadline = time.time() + PORT_WAIT_S
        while time.time() < deadline and port_busy(model.port):
            time.sleep(1)
        if port_busy(model.port):
            out(f"refusing to start {unit}: :{model.port} still occupied after "
                f"{PORT_WAIT_S}s by {port_holder(model.port) or 'a listener'} — "
                f"the predecessor process has not exited")
            return 1
        out(f"{unit}: :{model.port} released after "
            f"{int(time.time() - waited)}s — proceeding")

    print(f"port-guard: {unit} ok (port {model.port}, siblings free, "
          f"gates {'set' if gate else 'none'})", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
