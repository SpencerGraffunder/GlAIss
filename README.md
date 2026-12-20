# GlAIss

GlAIss is the llpc inference operations console: a read-only window onto the
running stack plus manual model control. **It is not in the request path.** The
repo contains exactly one proxy — the llpc waitroom door (`llpc/waitroom.py`,
`:8080`) — and every client talks to that door directly.

The original GlAIss transparent proxy that used to sit in front of the door was
removed on 2026-11-21 (Spec's call): two proxies in one repo meant two routing
brains, two sets of token stats, and a console whose traffic panels were empty
because real clients never went through it. `test_single_proxy.py` keeps it gone.

The web UI has **no login, MFA, or authorization layer by design**. It is an
admin-only operations surface and is expected to be reachable only through the
trusted VPN network (in practice: Cloudflare Access on
`glaiss.nuclearquads.com`).

## What it shows

- llpc waitroom state: loaded model, what is generating right now, one queue box
  per in-flight request (each with a prompt-size stat: the engine's measured
  total + to-process numbers while it runs, or a ~chars/4 estimate while
  it waits), ordered waiting models, swap hysteresis, Comfy claim, intent, manual
  lock, manual-control suppression, and which models are switched off for
  on-demand loading. Door internals (quantum timer, handoffs) stay in `/state`
  for the API but are off the page.
- **Live stats per request CARD** (2026-11-25; Spec coined "cards" for the queue
  tiles): the engine's own `live.running`/`live.queued` split the running cards.
  Cards in a serving slot wear the accent border; the one the engine's live
  block tracks reads `processing prompt · x%` ticking during prefill
  (`live.prompt_read / live.prompt_total`), then `generating · x tokens` while
  it streams (`live.generated`). **Both numbers tick at 10 Hz** (2026-11-26):
  the engine samples its live block only ~every 2 s, so the page anchors every
  snapshot (`anchorLive`) and extrapolates between anchors — reading rate is an
  EMA of measured `prompt_read` deltas, generating adopts the engine's `tok_s`
  the moment it appears (`live_tok_s` passes through collectors/monitor). A
  100 ms ticker patches the live card's status span. Honesty rails:
  extrapolation freezes 2.5 s after the last anchor (a dead console stops
  counting, it doesn't lie), prefill % caps at 99 until the engine itself
  flips state, tokens never extrapolate past `max_tokens`, and a re-render of
  an identical snapshot keeps the old anchor (no backwards snap). Known engine
  limit: Strata reports `prompt_read` only at 12800-token read-blocks, so the
  first ~5 s of a cold prefill honestly says `processing prompt` without a
  percent. Everything else reads `queued` with a
  dimmed-green outline and counts its wait (door queue + engine queue). With
  `serving: 1` exactly ONE card lights up; if the engine is set to 2-parallel,
  two do — the console follows the engine, it does not guess. A card's bottom
  carries exactly TWO values (Spec 2026-12-01): one time — `running x` only
  while the engine works on it (its past door wait is not shown), `waiting x`
  (door queue + engine queue combined) while it waits for a slot — and one
  prompt length. No request numbers, no ids on the cards. The words "in
  flight" are banned from the page by contract test.
- **Top bar tiles are honest** (2026-11-25): `generating` counts requests in an
  ENGINE serving slot and `waiting` counts door-held plus admitted-but-queued-
  at-engine — five door-admitted requests with serving=1 read 1/4, never 5/0
  (the old `queue length` tile summed everything and read as a duplicate of
  `waiting`; it and the per-poll `door: queue_admit …` event line are gone —
  the Logs tab owns door events). RAM and VRAM show used/total fractions
  (`116/123 GB`, `37/40 GB`).
- **Prompt-size stats are attributed, not echoed** (fixed 2026-11-25; format
  Spec 2026-12-01): the live card reads `length x/y` — `x` is the engine's
  `prompt_read` (tokens this turn must recompute; grows as the engine reads,
  the rest is already in its cache), `y` is `prompt_total` (the full prompt
  length). That measured pair belongs to the ONE request its live block
  tracks and renders on that card only; every other card shows its own door
  estimate (`length ~N`, ~chars/4). Before this every running card read the
  same engine fields, so all cards showed one number and moved together —
  which looked like a per-request stat but was not.
- **The layout never moves the layout** (Spec 2026-12-01): tiles, the offline
  pill (its slot is reserved), queue cards, tab counts and the Models table's
  State/speed/window columns all have FIXED sizes — a value change repaints
  inside its box (ellipsis guards overflow), and the queue strip is the same
  height with cards or without them.
- **Last observed load time (Spec 2026-12-02).** Every model row shows
  `last load 4m12s` left of its Load button: the monitor observes each model
  unit go `activating → active` and persists the duration in
  `~/.llama-swap/model-load-times.json`, so the number survives console
  restarts. A unit the console has only ever seen resident (or never seen
  load) honestly shows a dash until it watches the next load.
- **On-demand model switch (the Models tab checkbox).** Off means the door will
  not load that model by itself: a request naming it parks in the queue until
  you switch it back on or load it by hand, while requests behind it for an
  enabled model are admitted ahead of it. A model already generating finishes
  its stream; nothing is unloaded and no unit is touched. CLI equivalent:
  `model-control.py on-demand "<model>" --off`.
- **DeepSeek V4.1 Flash concurrency:** like every other model (Spec
  2026-12-04: "the engine should be the one that's limiting and managing the
  queue"). The door admits all same-model waiters together; the engine's own
  serving slots decide who computes. The old one-in-flight cap and the
  reasoning-effort rewrite (`guard_ds_effort`) were both removed — request
  bodies pass through the door verbatim for every model.
- Token speed measured **by the engine** (`GET /metrics` on the loaded model's
  port). The console cannot measure traffic it does not carry, so there is no
  proxy-side estimate any more. Four engine schemas exist and all are parsed:
  Strata reports per-request `decode_tok_s` plus `prompt_read`/`prompt_ms`;
  the DS4 engine (DeepSeek V4.1) reports `prompt_total` + `reused` and a null
  `hit_rate`, so prefill is `(prompt_total - reused) / prompt_ms` and KV reuse is
  `reused / prompt_total`; GLM (glm-fast) names the same truth `active` +
  `prompt_tokens`/`prompt_reused` and only a windowed `prefill_tok_s_mean`.
  Mainline llama.cpp (`llama-q4`) has **no JSON /metrics** (Prometheus text,
  and the unit deliberately omits `--metrics`), so its always-on `GET /slots`
  is normalized instead: `n_prompt_tokens_processed`/`n_prompt_tokens` while
  reading, `n_decoded` plus poll-delta rates while generating — same card
  info, every model (Spec 2026-12-01). The parser also synthesizes
  strata-schema `totals` from the observed deltas (finalized tasks + in-flight
  partials capped at the task total), so mainline engines fold into the same
  all-time avg dec/pp sums as everything else (Spec 2026-12-04). NInfer (the
  Qwen 4 engine) serves Prometheus TEXT mixing `ninfer:` and `llamacpp:`
  families; `parse_ninfer_metrics` maps `tokens_predicted_total` /
  `tokens_predicted_seconds_total` and `prompt_tokens_total` / `prompt_seconds_total`
  onto the same fold — each mapping verified against the engine's own rate
  gauges to the decimal — with the reused-token share restored from
  `ninfer:reused_prompt_tokens_total` so `prompt_read` stays the recomputed
  count. The card's per-request fields ride along: `/slots` names the in-flight
  prompt's TOTAL while busy (probe-verified == `usage.prompt_tokens`), and the
  parser tracks the request boundary so `prefill · X%` and `generating · N
  tokens` show for NInfer like every other engine (Spec 2026-12-16). A live `tok_s` from the engine's `live` block wins over
  the last finished request's average while it is generating. The Metrics chart
  plots decode and prefill on the same canvas: decode axis and label on the left,
  prefill axis and label on the right, each with its own scale.
- **All-time average speed per model (2026-11-25).** Every poll folds the loaded
  engine's lifetime counters (`totals`: requests, prompt_tokens, reused,
  output_tokens, prompt_ms, decode_ms) into persisted per-model sums in
  `~/.llama-swap/model-token-stats.json` (v2) — only the DELTA since the last
  poll is added, and a new engine run (its `since` stamp changes) contributes
  its whole lifetime the first time the console sees it. The Models tab shows
  `avg dec · avg pp` for **every model, loaded or not**, so a parked DeepSeek
  keeps showing its numbers once it has been measured at least once (a model
  the console never watched load shows a dash until its first load). The
  per-model `reset` button (POST `/api/control/reset_stats`) forgets a model's
  sums. The old top-bar prefill/decode tiles were removed with this change —
  live rates read from the cards, the Models tab, or the Metrics chart.
- Per-service rows matching the standard llpc journal command:

  `journalctl -u strata31 -u llama-qwen -u comfy-ui -u llama-swap -u whisper-server -u whisper-shim -u model-waitroom -u xolotl-dsv41.service -u llama-server`

  (Only the AI services. `switcheroo-control`, the NVIDIA PRIME switch proxy,
  was dropped on 2026-11-21 — it is not a model service and never logged
  anything worth watching.)

- Service CPU, RSS, VRAM, PID, state, restart count, recent log count, last log,
  and a live journal console for the same units.
- CPU package power, total GPU power, combined system power, RAM, VRAM, CPU and
  GPU utilization, decode t/s, and prefill t/s history.
- **Wall power = the smart plug, measured (2026-12-20).** The Mac Pro sits on a
  Zigbee smart plug in Home Assistant named "Mac Pro"; its `sensor.mac_pro_power`
  (W) is the ONLY wall source the console shows — the 2026-11-25 sensor-based
  estimate (internal × 1.10 + 125 W) and its constants are deleted, and no
  in-box reading is added, compensated, or mixed in (Spec's standing rule).
  `collectors.ha_plug()` fetches it (plus the cumulative energy counter, see
  the cost tracker below) with a Bearer token from `GLAISS_HA_TOKEN_FILE`
  (default `~/.hermes/secrets/hass_token`, mode 0600 — the console unit runs
  as the same user, so the secret is never copied). The top-bar tile (`wall`)
  and the Metrics power chart plot `system.wall_w`; a reading older than 120 s
  or a Home Assistant outage shows blank with the reason in the tooltip —
  never a guess. In-box sensor sums stay in history as internals only.
- **Electricity cost per million tokens (2026-12-20).** Each model row shows
  `$/M tok` beside the speed values, billing `in` (fresh prompt tokens),
  `cch` (cache-loaded prompt tokens) and `out` (generated tokens) separately,
  like a real AI API. The energy source is the plug's OWN cumulative counter
  (`sensor.mac_pro_summation_delivered`, kWh — `total_increasing`, reports in
  ~5–10 Wh steps about once a minute): the console differences it every poll
  and folds the Wh into the loaded model only while its engine worked — or
  within a 90 s report-lag grace right after work, so a burst's late-arriving
  step lands on the model that caused it. Deep idle contributes nothing, and
  no idle baseline is subtracted, so rates are honest upper bounds including
  the box's overhead while serving. Energy divides between prompt and decode
  by the engine's measured phase times (observed windows only, never the
  whole-run `cum`), and inside the prompt window the fresh-vs-cached time
  split is a least-squares solve of `Δprompt_ms ≈ a·fresh + b·cached` over
  every observed window (mixed windows are unavoidable; this is the unbiased
  split). `$/M = J/token × 10⁶ / 3.6×10⁶ × price`; price defaults to
  `0.13` $/kWh (Spec's rate) via `GLAISS_PRICE_KWH`. Raw sums persist in
  `model-token-stats.json` under each model's `cost` key.
- **Per-GPU cards** from the engine's `hardware.gpus` block (utilization, memory,
  temperature, power) with `nvidia-smi` as fallback when an engine reports no
  hardware block; PCIe rx/tx are aggregate totals from the engine.
- **Comfy workload** from `GET /system_stats` and `GET /queue` on `:8188`, read
  only while Comfy owns the slot — running/pending counts, prompt id, device VRAM
  and free RAM; otherwise the panel says `comfy not loaded`.
- **STT activity** from the `whisper-server`/`whisper-shim` service rows (state,
  CPU, RSS, VRAM) because Whisper exposes no request/throughput endpoint.
- **Door traffic counters** (admissions, handoffs, cancellations, timeouts,
  median queue wait, per-model use) fed by the door's event POST; the console
  never sees client traffic itself.
- Registry-backed model catalog and manual model controls.

## Architecture

```text
clients ──────────────────────────────> llpc waitroom :8080 -> llama-swap :8090 -> engine
                                              │  (the only proxy in the repo)
                                              │ events (/internal/waitroom/events)
llpc state files, systemd, nvidia-smi, RAPL, Comfy `/system_stats` + `/queue`,
engine `/metrics`
                                              │
                        GlAIss console :8899 (observe + manual control only)
```

The console answers `/`, `/ws`, `/api/*` and `/internal/waitroom/events`, and
**404s everything else** — there is no catch-all, no provider host/port, and no
route that accepts inference traffic. `WAITROOM_URL` defaults to
`http://127.0.0.1:8080`; llama-swap at `LLAMA_SWAP_URL` is used read-only for
running state and for the manual unload call.

```text
glaiss.py                      runtime entrypoint
glaiss_app/console.py          static page, websocket fan-out (no forwarding)
glaiss_app/monitor.py          monitor/control router and model-control jobs
glaiss_app/collectors.py       waitroom, systemd, GPU, RAPL, RAM, engine-metrics collectors
glaiss_app/journal.py          journalctl follow ring
glaiss_app/model_state.py      shared manual-lock/manual-control file format
glaiss_app/static/index.html   operations console
llpc/waitroom.py               THE PROXY: llpc source of truth, with GlAIss event feed
llpc/model_control.py          CLI with the same lock/inflight guards
systemd/                       canonical unit files
scripts/install.sh             local deployment helper
```

## Manual model controls

Dashboard actions and CLI equivalents:

```bash
llpc/model_control.py list
llpc/model_control.py load 'DeepSeek V4.1 Flash'
llpc/model_control.py load --lock 'Qwen 3.8 Flash Next Q4'
llpc/model_control.py lock 'Qwen 3.8 Flash Next Q4'
llpc/model_control.py unload 'Qwen 3.8 27B Q8'
llpc/model_control.py unlock
llpc/model_control.py resume-auto
```

UI note (2026-11-22): the console no longer exposes AUTO / Resume auto / NO LOCK /
Unlock or Load + lock. Model availability is controlled by the per-model On demand
checkbox; the CLI lock/unlock/resume-auto routes remain for scripted or manual use.

Safety behavior:

- Text loads use `swap-to.sh`; direct unit start/stop is not used.
- A manual lock rejects requests and control actions for other models with
  HTTP 409 / `model_locked`.
- Unload refuses while waitroom reports a request in flight unless
  `force`/`--force` is explicitly used.
- Unload refuses to break a manual lock unless `break_lock`/`--break-lock` is
  explicitly used.
- Load/unload/lock are single-flight jobs. The UI disables controls while a job
  is queued or running and refreshes state after completion.
- The server only performs model transitions the CLI was always allowed to
  perform. First boot of a disabled engine is still a human decision.

## Deployment

From this repository:

```bash
./scripts/install.sh all
```

Use `scripts/install.sh web` for only GlAIss. Use `--no-restart` to stage
without touching the active waitroom. The installer syncs to `/opt/glaiss`,
creates `/var/lib/glaiss`, installs its virtualenv, installs the canonical units,
and restarts only `glaiss.service` and/or `model-waitroom.service`. It never
starts or stops model engines.

Development run:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
GLAISS_STATE_DIR=.venv/glaiss-state .venv/bin/python glaiss.py
```

Open **https://glaiss.nuclearquads.com/** — the canonical entry point. It is
served from llpc `:8899` through the UnCube `uncube` cloudflared tunnel
(ingress rule `glaiss.nuclearquads.com → http://192.168.4.164:8899`) and sits
behind the account's catch-all Cloudflare Access app (Google login): the UI
itself has no auth by design, and Zero Trust is the only gate. Direct LAN/Tailscale
access to `http://<llpc-address>:8899/` still works for local debugging.

## Environment

| Variable | Default | Meaning |
|---|---|---|
| `GLAISS_STATE_DIR` | repo directory | writable config directory |
| `GLAISS_LISTEN_PORT` | config/8899 | listen port override |
| `GLAISS_ENGINE_METRICS_TIMEOUT` | `4` | seconds for the engine `/metrics` fetch (token speed) |
| `WAITROOM_URL` | `http://127.0.0.1:8080` | monitor source (the door; not a forwarding target) |
| `LLAMA_SWAP_URL` | `http://127.0.0.1:8090` | running state and unload API |
| `MPU_MODELS_PY` | `~/llama-swap/mpu_models.py` | model registry |
| `GLAISS_MONITOR_POLL_S` | `2` | collector interval |
| `GLAISS_PRICE_KWH` | `0.13` | electricity price for the $/M-token cost tracker |
| `GLAISS_HA_URL` | `http://192.168.4.201:8123` | Home Assistant base URL (smart-plug power/energy) |
| `GLAISS_HA_TOKEN_FILE` | `~/.hermes/secrets/hass_token` | file holding the HA long-lived token (0600) |
| `GLAISS_HA_PLUG_POWER` | `sensor.mac_pro_power` | HA entity for instantaneous wall watts |
| `GLAISS_HA_PLUG_ENERGY` | `sensor.mac_pro_summation_delivered` | HA entity for the plug's cumulative kWh |
| `GLAISS_DISABLE_MONITOR_TASKS` | off | disable background collectors for tests |

## API

The console's entire HTTP surface — anything else is a 404:

- `GET /` — console page
- `GET /favicon.ico` — browser tab icon (generated liquid-glass bubble, TRANSPARENT outside the glass — RGBA multi-size .ico, 512px master as favicon.png)
- `GET /apple-touch-icon.png` — iPhone Home Screen shortcut icon (the same bubble composited over the page background, since iOS paints transparency black; linked via `rel=apple-touch-icon` in the head)
- `GET /ws` — websocket: `monitor`, `control_job`, `waitroom_event` pushes
- `GET /api/health`
- `GET /api/state` — the whole snapshot (model, models, system, services, engine, control, config, comfy, stt, door_traffic)
- `GET /api/history?seconds=900`
- `GET /api/logs?limit=300&unit=strata31&level=error`
- `POST /internal/waitroom/events` (waitroom fire-and-forget feed)
- `POST /api/control/load`
- `POST /api/control/unload`
- `POST /api/control/lock`
- `POST /api/control/unlock`
- `POST /api/control/resume_auto`
- `POST /api/control/on_demand` — `{"model": "...", "enabled": true|false}`;
  parks a model out of the on-demand path (no unit is loaded, unloaded or locked)
- `POST /api/control/schedule` — `{"model": "...", "start": "20:00", "end": "06:00"}`;
  sets a model's daily enabled window (overnight windows allowed, local time).
  Outside the window the model behaves like an off-demand model: a request
  naming it parks in the door queue and runs on its own when the window opens.
  `{"model": "..."}` with no start/end clears the window
- `POST /api/control/reset_stats` — `{"model": "..."}`; forgets that model's
  persisted all-time average speeds (the Models-tab `reset` button).

`/api/state` is the single read endpoint the page uses; the old slice aliases
(`/api/model`, `/api/services`, `/api/system`, `/api/control/jobs`) and the
`/ws/logs` socket were removed on 2026-11-21 as dead — every one of them was a
subset of `/api/state`, and nothing called them. If you ever need inference
traffic, that is the door's job on `:8080`.

Requests that carry an `Origin` header (fetches from the Hermes plugin's
sandboxed frame — an opaque `null` origin — or from the plugin's own health
call) get the request Origin **echoed** in `Access-Control-Allow-Origin` plus
`Access-Control-Allow-Credentials: true`; plain navigations and curl see no
CORS headers at all. Echo, not wildcard: the page's fetches use
`credentials:"include"` so the Cloudflare Access cookie rides them (the
sandboxed frame's document is opaque-origin, so its API calls are
cross-origin requests that carry no cookies otherwise — cookie-less, Access
answers the XHR with a 302 to its login page and every tile goes blank), and
credentialed CORS forbids `*`. POSTs also stay on the SIMPLE `text/plain`
media type (2026-12-17): a JSON media type triggers a preflight, preflight
OPTIONS never carries cookies by spec, and Access bounces the preflight — the
buttons die inside the frame but work in a browser tab. `test_console_cors.py`
and `test_post_avoids_the_cors_preflight` pin it.

## Tests

```bash
.venv/bin/python -m pytest -q
```

Tests cover the single-proxy rule and the exact HTTP surface
(`test_single_proxy.py`), the console page's DOM/JS contract including "the page
calls no route that doesn't exist" (`test_ui_contract.py`), the ban on
unreferenced top-level names (`test_no_dead_code.py`), engine token-speed
parsing (`test_engine_metrics.py`), per-GPU card/nvidia-smi fallback, Comfy queue
parsing and door-traffic aggregation (`test_glaiss_stats.py`), monitor routes and
waitroom event fan-out, hysteresis/lock state, manual-control guards, the removed
UI controls and the dual-axis token chart. The waitroom's own 121-check suite
runs standalone: `python3 llpc/test_waitroom.py`.
No test starts, loads, or stops a production model.

## Playtest (the agent plays the page before shipping it)

```bash
timeout 240 ~/.venvs/camoufox/bin/python scripts/playtest.py   # llpc, against :8899
```

`scripts/playtest.py` drives the DEPLOYED console in a headless browser after
every change — the loop DSH Game Studio (github.com/ZSeven-W/dsh-game-studio,
r/LocalLLaMA Nov 2026, ~900 stars) proves out for games, ported here:
"the agent says it's done" must be checked against "the page actually works."
It runs the real 2 s polls, opens every tab, requires all four charts to hold
real painted pixels, and compares DOM anchors before/after values change (the
layout may never move itself). It feeds synthetic traffic through the page's
own render path (a page-world script tag writes `documentElement.dataset` —
camoufox isolates `page.evaluate`, so that bridge is the page's `__autoplay`
hook) and checks the queue-card contract: fixed 360×70 cards, exactly two
bottom values, measured numbers only on the live card, estimates elsewhere.
Finally it loads the phone viewport (page must not scroll; controls must not
clip). Screenshots + JSON report land in `/tmp/glaiss-playtest-<ts>/`; exit 0
means every phase passed. Run it after `install.sh web`: green pytest is not
green playtest.

## Hermes plugin (console inside Hermes desktop/webapp)

```bash
scripts/install-hermes-plugin.sh     # no sudo; symlinks the plugin into ~/.hermes
```

`hermes_plugin/plugin.js` is a Hermes **desktop plugin** (disk door, plain ESM,
no build): a sidebar/rail icon and ⌘K command open the `/glaiss` page inside
Hermes, which embeds the live console in a `SandboxedFrame`. The interface is
the same page the browser gets — zero drift with the console, and console
updates need no plugin update. The plugin ships with this repo; the install
script symlinks the FOLDER at `~/.hermes/desktop-plugins/glaiss` (the Webapp's
plugin door follows a linked folder like Electron does, but refuses a
`plugin.js` that is itself a final symlink). Where watch events arrive, the
app hot-reloads on every repo save; fallback: ⌘K → "Reload desktop plugins";
enable check: Settings → Plugins.

What the plugin adds around the frame: a health dot (polls `/api/health` every
10 s), a per-install base-URL setting (default `https://glaiss.nuclearquads.com`
— the frame and health fetches run in the CLIENT, and the tunnel hostname is
the one address every device can reach; the URL editor also suggests
`http://192.168.4.164:8899` for LAN devices and `http://127.0.0.1:8899` for an
app running on mpu), a frame reload, and "open in browser". Everything inside
the frame is the normal console.

Tunnel + Access mechanics (2026-12-16, verified against the live zone): the
Access login page sends `X-Frame-Options: DENY`, so an INTERACTIVE Google
login cannot happen inside the frame — log in once per device via the "open
in browser" button, then reload the frame. After that the request never
leaves glaiss.nuclearquads.com and the console renders. `CF_Authority` is
`Secure; SameSite=Lax`, which is sent from `hermes.nuclearquads.com` (the
tunnel serves the webapp at `http://192.168.4.164:9119` — same site), so
tunnel-in-frame works; from an IP top-level (`192.168.4.164:9119`) the iframe
is cross-site, the cookie is withheld, and the frame bounces to the login
page forever — set the LAN URL on those devices instead.

Two console-side requirements make the embed work, both in this repo:

- **CORS + credentialed fetches** — a sandboxed frame fetches with an opaque
  origin, so its own API calls are cross-origin to itself AND would carry no
  cookies; behind the tunnel that means Access redirects every XHR to its
  login page (blank console, "console unreachable — door status unknown").
  The page fetches with `credentials:"include"` and the server echoes the
  Origin; see the CORS note in §API.
- **No native dialogs** — `alert`/`confirm`/`prompt` are suppressed silently in
  a sandboxed iframe (reset, the window editor and the force-retry died without
  a word). The page uses its own `#dialog` overlay behind
  `dlgAlert`/`dlgConfirm`/`dlgPrompt` instead — `test_ui_contract.py` bans the
  native spellings, and the playtest drives the overlay through its real
  buttons.

Known embed caveats: the frame's opaque origin also disables `localStorage`
(the page never used it) and the clipboard, so the proxy chip's click-to-copy
works in a browser but not inside Hermes — the header shows the address
anyway. An HTTPS Hermes webapp never frames plain HTTP (mixed content), so
over the tunnel both sides are HTTPS; plain-HTTP LAN devices can use either
the LAN URL (fast) or the tunnel (needs the Access flow above).
