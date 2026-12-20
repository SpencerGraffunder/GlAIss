#!/usr/bin/env python3
"""llpc drain-gate — an ExecStop gate that never lets systemd kill an engine
while it is actively generating.

Attached via drop-in on every text engine (strata31, llama-q4, xolotl-dsv41, maya-glm53):
    [Service]
    ExecStop=/usr/bin/python3 /home/graffunder/llama-swap/drain-gate.py <unit>
    TimeoutStopSec=900
The gate resolves the engine's port from the model registry (mpu_models.py ->
llama-swap/config.yaml), so no port is hardcoded here and a new engine gets the
same treatment with no edit. Every stop path funnels through
`systemctl stop <unit>` (manual, README recipe, unit-keepalive.sh's eject,
llama-swap's cmdStop), so this one hook is the whole policy.

Policy (mirrors Spec's rule: "never kick out an active generation unless it's
completely frozen and not outputting and not at a stage where we don't expect
output for a long time"):
  * engine reports no live work for IDLE_CONFIRM_S  -> stop (normal case)
  * engine WEDGED: claims processing but its token/phase counters show zero
    movement for NO_PROGRESS_S                      -> stop (the frozen case)
  * engine WORKING (live slots, counters moving)     -> wait up to DRAIN_MAX_S,
    then give up and allow the kill with a LOUD journal line. This is a real
    generation, not a stall: on 2026-11-16 a 24k-token prompt at ~42 tok/s
    prefill legitimately held the stop for 20 min, and the right fix was the
    queue giving the displaced caller a clear answer, not killing the stream.
  * engine unreachable / metrics dead                -> stop immediately.
  * force flag file present                          -> stop immediately (consumed).

Emergency hatch that bypasses this gate entirely (documented in README):
    sudo systemctl kill -s SIGKILL <unit>
or  touch ~/.llama-swap/drain-force-<unit>  before the stop.

Tuning env (drop-in Environment= on the unit): GUARD_DRAIN_MAX_S (1200),
GUARD_NO_PROGRESS_S (180), GUARD_IDLE_CONFIRM_S (15).
"""
import json
import os
import sys
import time
import urllib.request

FORCE_DIR = os.path.expanduser("~/.llama-swap")
DRAIN_MAX_S = int(os.environ.get("GUARD_DRAIN_MAX_S", "1200"))
NO_PROGRESS_S = int(os.environ.get("GUARD_NO_PROGRESS_S", "180"))
IDLE_CONFIRM_S = int(os.environ.get("GUARD_IDLE_CONFIRM_S", "15"))
POLL_S = 5
PROBE_TIMEOUT_S = 3

unit = (sys.argv[1] if len(sys.argv) > 1 else "text").replace(".service", "")

# Port from the registry (falls back to an explicit argv port, then 8085).
PORT = None
if len(sys.argv) > 2 and sys.argv[2].isdigit():
    PORT = int(sys.argv[2])
else:
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import mpu_models
        PORT = mpu_models.load().port(unit)
    except Exception as e:
        print(f"DRAIN-GATE {unit}: registry lookup failed ({e}); "
              f"assuming :8085", file=sys.stderr, flush=True)
PORT = PORT or 8085

def unit_cfg_path():
    """The unit's own cfg json. Resolve via the MAIN PID's cmdline (/proc —
    the run-scripts `exec` the server so the flag lands on the main process;
    systemctl cat cannot see flags that live INSIDE a run script).
    (2026-12-05: the old hardcoded path had gone stale when cfgs moved into
    terminal/ — the gate lost the API key, /slots and /metrics answered 401,
    read_state said "engine unreachable", and every stop killed live
    generations undrained: "DRAIN-GATE strata31: no engine on :8085" while a
    real generation was mid-stream. Never hardcode a cfg path again.)"""
    import re
    import subprocess
    try:
        pid = subprocess.run(["systemctl", "show", unit + ".service",
                              "-p", "ExecMainPID", "--value"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        if pid and pid != "0":
            cmdline = open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\0", b" ").decode(errors="replace")
            m = re.search(r"--config\s+(\S+)", cmdline)
            if m and os.path.exists(m.group(1)):
                return m.group(1)
    except Exception:
        pass
    return None

_key_cache = None


def api_key():
    global _key_cache
    if _key_cache is None:
        _key_cache = ""
        p = unit_cfg_path()
        try:
            cfg = json.load(open(p)) if p else {}
            keys = cfg.get("api_key") or []
            if isinstance(keys, str):
                keys = [keys]
            _key_cache = keys[0] if keys else ""
        except Exception:
            pass
    return _key_cache


def get(path):
    """GET the engine, trying authenticated then anonymous (strata serves
    /slots unauthenticated; its /metrics needs the unit's own key)."""
    for hdrs in ({"Authorization": f"Bearer {api_key()}"}, {}):
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", headers=hdrs)
            raw = urllib.request.urlopen(req, timeout=PROBE_TIMEOUT_S).read()
            return json.loads(raw)
        except Exception:
            continue
    return None


def read_state():
    """(busy, progress_token, detail). progress_token changes whenever the
    engine shows measurable movement; None-token means 'engine not reporting'."""
    slots = get("/slots")
    live = get("/metrics")          # strata-only; None on llama.cpp
    live_busy = live_prog = False
    live_detail = ""
    if isinstance(live, dict):
        lv = live.get("live") or {}
        st = (lv.get("state") or "").lower()
        live_busy = st in ("processing", "generating", "decoding", "prefill", "busy") \
            or (live.get("queued") or 0) > 0
        live_prog = (lv.get("generated"), lv.get("prompt_read"), lv.get("phase"))
        live_detail = f"state={st or '?'} tok_s={lv.get('tok_s')} q={live.get('queued')}"
    slots_busy = slots_prog = False
    n_proc = 0
    if isinstance(slots, list) and slots:
        prog = []
        for s in slots:
            if s.get("is_processing"):
                n_proc += 1
            prog.append((s.get("id"), s.get("is_processing"), s.get("eval_count"),
                         s.get("n_prompt_tokens_processed") or s.get("n_prompt_tokens")))
        slots_busy = n_proc > 0
        slots_prog = tuple(prog)
    if isinstance(slots, list) and slots or isinstance(live, dict):
        busy = slots_busy or live_busy
        # llama.cpp: is_processing is the only signal (no counters guaranteed)
        # -> treat it AS progress so long silent prefills are never called frozen.
        token = [slots_prog, live_prog, bool(slots_busy)]
        return busy, json.dumps(token), n_proc, live_detail
    return None, None, 0, "engine unreachable"


def parked_clients():
    """:8080 connections the waitroom is holding (both queues drained)."""
    try:
        import subprocess
        out = subprocess.run(["ss", "-H", "-tn", "state", "established",
                              "sport = :8080"], capture_output=True, text=True,
                             timeout=5).stdout
        n = 0
        for line in out.splitlines():
            p = line.split()
            if len(p) >= 5 and int(p[2]) + int(p[3]) == 0:
                n += 1
        return n
    except Exception:
        return 0


def log(msg):
    print(f"DRAIN-GATE {unit}: {msg}", flush=True)


def shutting_down():
    """Is this stop part of the machine's own reboot/poweroff?  A drained generation must
    never hold up shutdown: the engine's CUDA context is what the NVIDIA driver tears down,
    and holding it keeps `uvm_va_space_destroy [nvidia_uvm]` waiting on hardware a flaky PSU
    may already have dropped, which is the reboot that looks hung at the console.  Read the
    scheduled-shutdown stamp first (cheap), PID1's state second; a timed-out systemctl here
    means the shutdown path (D-Bus is already gone), not a stall, so treat it as shutdown."""
    if os.path.exists("/run/systemd/shutdown/scheduled"):
        return True
    try:
        out = subprocess.run(["systemctl", "is-system-running"], capture_output=True,
                             text=True, timeout=5).stdout.strip().lower()
    except Exception:
        return True
    return out in ("offline", "stopping", "maintenance")


if shutting_down():
    log("shutdown in progress - allowing stop immediately")
    sys.exit(0)

flag = os.path.join(FORCE_DIR, f"drain-force-{unit}")
if os.path.exists(flag):
    try:
        os.remove(flag)
    except Exception:
        pass
    log("force flag present — allowing stop immediately")
    sys.exit(0)

t0 = time.time()
idle_since = None          # when continuous no-live-work began
prog_token = None
prog_stall = None          # when the token last changed (None = unknown)
verdict_logged = False

while True:
    busy, token, n_proc, detail = read_state()
    elapsed = time.time() - t0
    if busy is None:                       # engine already dark
        log(f"no engine on :{PORT} — nothing to drain ({elapsed:.0f}s)")
        break
    if not busy:
        if idle_since is None:
            idle_since = time.time()
        prog_stall = None
        if time.time() - idle_since >= IDLE_CONFIRM_S:
            log(f"engine idle {detail} — stop allowed after {elapsed:.0f}s "
                f"(parked clients on :8080: {parked_clients()})")
            break
    else:
        idle_since = None
        if token != prog_token:
            prog_token = token
            prog_stall = time.time()
        stalled = (time.time() - prog_stall) if prog_stall else 0
        if not verdict_logged:
            verdict_logged = True
            log(f"LIVE GENERATION in flight ({n_proc} slot(s) busy; {detail}) — "
                f"blocking stop; undo: touch {flag} || "
                f"systemctl kill -s SIGKILL {unit}")
        if prog_stall and stalled >= NO_PROGRESS_S:
            log(f"WEDGED: claims processing but ZERO counter movement for "
                f"{stalled:.0f}s ({detail}) — treating as frozen, stop allowed "
                f"after {elapsed:.0f}s")
            break
        if elapsed >= DRAIN_MAX_S:
            log(f"GIVE UP after {DRAIN_MAX_S}s still generating ({detail}) — "
                f"allowing kill so the system can converge; the caller's swap "
                f"has been blocked this long")
            break
    time.sleep(POLL_S)
