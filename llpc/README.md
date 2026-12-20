# llpc side of GlAIss

This directory contains the llpc scripts that run outside the web process.

- `waitroom.py` — the :8080 single inference door. It now emits optional
  fire-and-forget events to GlAIss (`GLAISS_EVENTS_URL`) for arbiter handoff,
  request admission, hysteresis hold, Comfy slot claim, and lock rejection.
- `model_control.py` — CLI using the same shared state and guards as the web
  control API.
- `current-model.sh` and `slot-watchdog.py` — existing llpc helpers retained in
  the product repo so the installed runtime has one upstream source.
- `mpu_models.py` — reads `~/llama-swap/config.yaml`, which **is** the model
  registry (a catalog edit needs no llama-swap restart);
  `python3 mpu_models.py check` is the pre-flight for unit-keepalive wiring and
  one port per engine.
- `port-guard.py` (every engine's `ExecStartPre`) refuses a start while a
  sibling engine is live or its own port is still held — waiting up to 150 s for
  a dying predecessor and naming the holder — and `unit-keepalive.sh` is every
  engine's `ExecStart`, so it ejects siblings, waits for the port, starts the
  unit and stays alive only while it is resident. `drain-gate.py` is
  `ExecStop`: a stop must not cut a live generation.
- `systemd/40-start-budget.conf` — the drop-in that gives every engine unit
  `TimeoutStartSec=3600` (plus `StartLimitBurst=8` / `StartLimitIntervalSec=600`).
  port-guard's 150 s wait has to fit inside the unit's start timeout; systemd's
  90 s default used to SIGTERM the guard mid-wait, and the failing unit then sat
  in `activating`, which blocks every other engine.

When installed by `scripts/install.sh`, the scripts are copied to
`~/llama-swap/`, while GlAIss itself is at `/opt/glaiss`. `PYTHONPATH=/opt/glaiss`
lets the installed `model_control.py` import `glaiss_app.model_state`, keeping
the web control, waitroom enforcement, and CLI on one lock format.

Event delivery is best-effort and has a one-second timeout. A GlAIss outage
cannot slow or block inference. Set
`WAITROOM_DISABLE_GLAISS_EVENTS=1` to turn it off.
