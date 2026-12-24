# GlAIss — Spec's bug & feature tracker

Standing rule (Spec, 2026-12-04): every bug/feature he hands over goes in here
FIRST, then gets implemented, then gets marked fixed. One line per item, newest
at the bottom of its section. Nothing leaves this file when fixed — status just
flips, with the commit/deploy reference.

## Open (2026-12-05 batch, Spec)

- **Top bar: proxy IP:port chip** for pointing harnesses at the door.

## Open (2026-12-08 batch, Spec)

(none open)

## Open (2026-12-09 batch, Spec)

(none open)

## Open (2026-12-18 batch, Spec)

- **Wall power = the HA smart plug, plus $/M-token cost per model** — the
  Mac Pro now runs through the Zigbee plug "Mac Pro" in Home Assistant
  (sensor.mac_pro_power W + summation_delivered kWh counter). GlAIss must
  show ONLY that reading (no estimates, no compensation, no in-box
  sensors), and each model row carries API-style cost per million tokens
  — input / cached input / output — at $0.13/kWh, energy taken from the
  plug's own kWh counter. Test on the loaded model only; do not load
  others.

## Fixed

- **iPhone Home Screen shortcut has no GlAIss icon** — Safari's Add to
  Home Screen reads only `apple-touch-icon`, and the page never declared
  one (the 512px master wasn't even served). Ship the OLD glass-bubble
  icon baked opaque over the page background as `/apple-touch-icon.png`
  + head link. Live 2026-12-18 (dbf3df5): route serves 200 image/png, head
  carries the link, playtest green. Spec must DELETE the old shortcut and
  re-add it (iOS caches the icon at add time).

- **Model slot wedged; GLM "loaded itself", unload and "load qfn" did nothing**
  (Spec 2026-12-18: "it looked like something loaded glm somehow? I didn't
  request it! ... I tried to unload that and it wouldn't unload ... then I tried
  loading qfn. A few times. In different ways. Nothing worked till I restarted
  glaiss") — root cause: `port-guard.py` waits 150 s for a dying predecessor to
  release an engine's own port, but the engine units had no `TimeoutStartSec`,
  so **systemd's 90 s default SIGTERM'd the guard mid-wait**
  (`start-pre operation timed out`). `Restart=on-failure` + `RestartSec=30`
  re-fired, the unit sat in `activating`, and port-guard refuses every other
  engine while a sibling is `activating` — so one failed engine blocked all
  loads, llama-swap reported only `upstream command exited prematurely`, and the
  model was neither loaded nor unloadable. GLM was *requested* by client traffic
  (door: `model swap requested` from two callers) and never once reached
  `active`. Amplifier: each failed swap re-armed the door's 600 s hysteresis
  hold, so retries parked. Fix: shared
  `llpc/systemd/40-start-budget.conf` drop-in on all six engine units
  (`TimeoutStartSec=3600`, `StartLimitBurst=8`/`600s`, installed + daemon-reload,
  live slot never restarted); the door now **disarms the hold when the model it
  swapped for never appears in llama-swap `/running`** (`WAITROOM_DISARM_SETTLE_S`,
  run as a background task — the request path is cancellable, which is why the
  same check hung in tests); diagnostics so a wedge names itself next time
  (port-guard logs the holder as `comm:pid (age)`, `unit-keepalive.sh` dumps the
  unit's failure result + journal tail into llama-swap's log);
  `WAITROOM_BACKEND` corrected to the resident engine `:8088` (it pointed at
  `:8085`, so the door answered `/health unavailable` and held fail-open traffic
  against a dead port while the real engine was healthy). Also brought
  `port-guard.py`, `unit-keepalive.sh`, `drain-gate.py`, `mpu_models.py` into
  `llpc/` (they were box-only drift) and installed by `install.sh waitroom`.
  Door suite 180/180 (6 new checks), pytest 117, live: door restarted,
  `/health` ok on the loaded Abliterated model, registry check
  `ok: 6 models, 5 text, ports 8085,8088,8086,8087,8089,8188`. Commit `2fe2dbc`.

## Open (2026-12-13 batch, Spec)

- **[2026-12-15 batch] Queue/load/log cleanup** — Spec's asks
  (no booting-model cards, Qwen 1-GPU resilience, Unload works + row
  flips, last-load-time definition, prefill-percent extrapolation,
  logs-tab labels, crash status + auto-reload, outgoing model says
  unloaded at handoff) now tracked as GitHub issues
  `SpencerGraffunder/GlAIss` **#2–#9**; #1 (GLM load time) folded into
  #5. The NIGHTLY GH MAINTAINER works these — the agent does not
  grab them ad hoc. Details live in the issues, not here.

## Fixed

- **Crashed engines read `crashed` and the box heals itself (issue #8)**
  (Spec, 2026-12-15; fixed 2026-12-18) — when an engine unit died on its own
  the row still read `unloaded` and nothing came back. A systemd `failed`
  unit is now a CRASH: the row wears the red `crashed` badge (vocabulary
  extended, not bypassed), and the monitor reloads the most recently loaded
  model (served model > lock > the door's last-model file). Operator intent
  wins: an explicit Unload's 24 h hold suppresses the auto-load, as does that
  model's on-demand/schedule gate; a 3-minute cooldown stops a crash loop
  from being hammered. Status: PR open (`agent/issue-8`); console restart is
  Spec's call.

- **Playtest long-name check went red on main** — it hard-counted exactly ONE
  queue card containing "Abliterated", but the quant-agnostic rename
  (2026-12-14) made the REAL model name carry that word too, so the live
  queue legitimately shows two. The guarded rule (long names shrink, never
  clip) was passing for both cards. The check now pins the synthetic card's
  presence and asserts NONE of the long names clip.
- **Prefill percent now climbs immediately: seeded from the model's average
  prefill t/s** (Spec, issue #6, 2026-12-18) — Strata only publishes
  `prompt_read` at 12,800-token boundaries, so the live card sat percent-less
  (or snapped) through the cold window. A fresh reading phase now seeds the
  extrapolator's read-rate with the loaded model's own `avg_prefill_tps`, so
  the % moves from the first 100 ms tick; measured boundaries keep pulling the
  seed toward reality (same EMA), and a model with no history stays exactly as
  conservative as before (no fabricated rate). Engine numbers remain truth:
  the 99% cap while reading and the 2.5 s freeze-on-silence are untouched.
  Verified by extracting the patched extrapolator and running it in node
  (seed 6000 t/s on a 40k prompt → `prefill · 15%` at +1 s; cap holds at 99;
  null history seeds 0). Status: shipped (nightly agent); glaiss restart is
  Spec's call.
- **The Unload button could lie: API stop failed, WARN in the log, engine
  kept serving** (Spec, issue #4, 2026-12-18) — the job trusted llama-swap's
  `/api/models/unload` alone, and that teardown died with `stop signal failed:
  exit status 1` (strata-swift, 2026-12-15 13:07) while the job moved on. The
  job now *proves* the unload: polite API first, then the unit's own systemd
  state; if the unit is still up it runs `sudo systemctl stop <unit>` (mpu
  sudoers allows it) and waits for `inactive`/`failed`. A unit that stays up
  FAILS the job with what both paths said — never a silent green. Row truth
  gained the same arbiter: after the last engine stops, `/running` is empty
  (not proof), so `inactive` on the model's unit now flips the row to
  `unloaded` by itself; `unknown`/no-word keeps the door's answer. Job
  deadline raised 180s → 330s so the honest settle-poll is never reaped as
  stale. Status: shipped (nightly agent) — door units untouched; glaiss
  restart is Spec's call.

- **The outgoing model stayed `loaded` through a handoff** (Spec, issue #9,
  2026-12-18) — the slot holds one engine: when B starts loading llama-swap
  has already stopped A's, but the row truth came from the door's
  last-served alone, so A claimed `loaded` for minutes over a dead engine
  ("model A says loaded and model B says loading — it's not possible that A
  is still loaded"). A row may now only claim `loaded` while its engine is
  actually up: with a reachable, non-empty `/running` view the engine's own
  word wins (A absent/not-ready → `unloaded`, same key normalization as the
  page's `modelKey`). An unreachable or still-empty view is NOT proof of
  absence (fresh boot / manual systemd start stay honest), so the door's
  word survives there. Pinned by three monitor fixtures (handoff, dead
  view, empty view) + name-normalization. Status: shipped (nightly agent);
  console-side, glaiss restart is Spec's call.
- **Logs tab: every row said "unknown" and sudo rows leaked the operator
  user** (Spec, issue #7, 2026-12-18) — the collector read `UNIT`/
  `SYSTEMD_UNIT`/`COMM`, but journalctl `-o json` carries `_SYSTEMD_UNIT` and
  `_COMM`; on the live journal `SYSTEMD_UNIT` exists in **zero** records, so
  every row fell through to the "unknown" placeholder and the llama-server
  comm-routing never fired either. Rows now label their real service (suffix
  stripped, display aliases kept) or ship an empty label — the placeholder is
  banned by contract. sudo rows become `sudo: <COMMAND>` with the `<user> :`
  prefix and TTY/PWD/USER preamble gone, and pam session open/close chatter is
  dropped at the ring. `test_journal_labels.py` + a Logs-tab hygiene check in
  the playtest pin it. Status: shipped (nightly agent) —
  `install.sh waitroom --no-restart` not needed (console-side only); glaiss
  restart is Spec's call.
- **Model loads grew a card of their own — the switch probe is now invisible
  (issue #2)** (Spec, 2026-12-15; fixed 2026-12-18) — the queue strip showed a
  card for the booting engine itself. The card was the door's OWN machinery:
  every Load click runs swap-to.sh, whose canned "model switch probe" turn is
  a real request — it took the slot, read `loading model`, and looked like the
  model announcing itself. The door now TAGS the probe (`is_swap_probe`,
  carried in the inflight/waiting/held snapshots) and the console hides it in
  every lane; the engine's live numbers that describe the probe attach to no
  card; the waiting tile no longer counts it. The first REAL request naming
  the booting model now reads `loading model` even while the probe holds the
  slot — Spec's kept behavior. A Load with no traffic shows an empty strip.
  Status: PR open (`agent/issue-2`); door change stages with
  `install.sh waitroom --no-restart` — restart is Spec's call.

- **QFN loads looked dead and got killed mid-boot — the loading card now wears
  a live elapsed timer** (Spec, 2026-12-17) — strata31/strata-swift take
  minutes to boot (tens of GB of experts staged into host RAM; the engine
  prints "still starting" heartbeats the whole time), but the head card showed
  a static `loading model` with no progress. Spec judged each boot dead and
  killed it (manual stops at ~9 min and ~2 min; a `restart glaiss` also
  severs the load's client, which trips the door's cancel-before-first-byte).
  Every kill cancels the in-flight load — the engines themselves were healthy,
  zero errors in their logs. The monitor's activating->ready observer now
  feeds `boot_elapsed_seconds` to the card: `loading model · Xm Ys` with a
  title stating minutes of booting is normal work, not a hang, and that
  restarting mid-boot cancels the load. Shipped in `a957c20` (106 tests).

- **Load/unload (every console POST) dead inside the Hermes frame over the
  tunnel; fine in a browser tab** (Spec, 2026-12-17) — in a tab the page is
  same-origin (no CORS), but inside the sandboxed frame a POST with a JSON
  media type triggers a CORS preflight, and preflight OPTIONS never carries
  cookies (fetch spec) — Cloudflare Access bounces it to its login page and
  the POST dies before sending. `post()` now sends the same JSON body as
  `text/plain;charset=UTF-8`, a SIMPLE request that carries the Access cookie
  exactly like the working GETs; Starlette's `Request.json()` parses the body
  regardless of media type, so no server change was needed. Pinned by
  `test_post_avoids_the_cors_preflight` (no `application/json` anywhere in the
  page's JS); live simple-POST check returns the parsed-body 400 + echoed CORS
  headers; playtest's real-button phases green. Commit below.
- **GlAIss-in-Hermes over the tunnel: shell renders, every tile blank,
  "console unreachable — door status unknown"** (Spec, 2026-12-16) — the
  sandboxed frame's document is opaque-origin, so its API calls are
  cross-origin requests that carried NO cookies; Cloudflare Access answers a
  cookie-less `/api/*` with a 302 to its login page (no CORS headers), and
  every poll/POST/log fetch failed while the iframe itself was fine. The page
  fetches now use `credentials:"include"` (state, history, logs, control
  posts, plugin health dot) and the CORS middleware echoes the request Origin
  with `allow_credentials` — the wildcard is illegal with credentialed CORS,
  so the day-one wildcard is what forced the redesign. `test_console_cors.py`
  re-pinned to echo + ACA-C + a real-webapp-origin case; playtest 31 phases
  green; deployed live the same day (only `glaiss.service` restarted).
- **Reset token speed records isn't a full reset** — the reset button
  deleted the model's row INCLUDING its raw engine snapshot, so the next
  fold treated the live engine's whole lifetime as a fresh baseline and
  pre-reset requests folded straight back in. Reset now blanks the sums
  but keeps the engine baseline: all-time averages count only traffic
  after the reset (new engine runs still baseline their own lifetime).
  Commit `5ba408b`; live check on the loaded Qwen: after reset the rows
  stayed blank until ONE new door request, which produced the averages
  alone (no lifetime flood).
- **Console model table went empty on the renamed box (mpu)** — the
  machine's rename sweep moved the model registry to
  `~/llama-swap/mpu_models.py`, but this repo still imported the old
  `llpc_models` name, so the collector reported "registry missing" and
  the next `install.sh waitroom` would have clobbered the live door back
  to a dead import. The repo now uses `mpu_models` everywhere and
  byte-matches every live door file. Commit `5ba408b`.

- **[2026-12-10 batch] GlAIss virtual model** — clients can name `GlAIss` at
  the door and get whatever text model is loaded when they reach the front of
  the queue: no swap armed, no intent touched, no cold-box summon, no
  switch-back; `/v1/models` lists GlAIss first with the minimum catalog
  context (262144); client thinking words off/low/high/xhigh are consumed and
  mapped per engine family (off always off, xhigh always the model's max,
  Qwen 3.8 high→medium, DS medium=62/xhigh→max, GLM off=none) and outrank
  harness-injected kwargs defaults; console queue cards read `GlAIss` while
  queued and the physical name once processing. Door suite 163/163, pytest
  90, playtest green. Commit `d7bbf1f`; console live (redeploy 2026-12-10),
  door staged (`install.sh waitroom --no-restart`), live on Spec's restart.

- **[2026-12-09 batch] Long model names get clipped** — the loaded-model tile
  and queue cards ellipsised names like `Qwen 3.8 Flash Next Abliterated Q3`;
  Spec asked for smaller text instead of a cut-off name. `fitSmaller()` now
  shrinks the font 0.5px at a time until the name fits (floors 8px / 10px; the
  ellipsis is only the floor guard), and the card status box went
  content-sized (capped 132px) so the name gets the slack. Verified on the
  deployed page: a 38-char name rendered fully (scrollWidth == clientWidth,
  9px). Commit `765df4c`, live with the console redeploy 2026-12-09.

- **[2026-12-08 batch] Load click during hysteresis is slow to switch** —
  the swap-to probe parked 170 s behind the arbiter's quantum (120 s) /
  idle-switch (30 s) handoff timers even though nothing needed the old
  model. A swap intent that is FRESH (≤ 90 s, `WAITROOM_MANUAL_SWAP_S`) and
  names the requested model now marks the probe's queue entry `manual`, and
  the handoff gate fires the moment the old model's streams drain — no
  timer wait; live streams are still never cut. Commit `6edc452`; door
  staged (`install.sh waitroom`), live on Spec's restart.
- **[2026-12-08 batch] swap-to.sh probe 401s** — its key derivation grepped
  the FIRST `strata-*` token; the 13:04 apiKeys rotation into 39/46-char
  forms turned that into a 12-char prefix off a comment line → probe and
  orphan-cleanup ran unauthorized (the console Load job died 16:08).
  `swap-to.sh` AND `keep-default-warm.sh` (the same stale pattern — the
  backstop had silently re-died at 13:04) now read the first entry under
  the config's `apiKeys:` list, the console's source. Live immediately —
  timers and console jobs read the scripts per-run. Commit `6edc452`.
- **[2026-12-08 batch] Model row says "generating" while its engine is
  still loading** — the row derived from door routing + inflight and
  ignored engine readiness, claiming a prefillable engine while Qwen
  3.8's weights were still streaming. Rows now consult llama-swap
  `/running` (already shipped to the page for the queue cards): a model
  listed NOT-ready reads `loading` until it reports ready. Pinned by
  `test_row_status_says_loading_while_engine_boots` + a playtest probe.
  Commit `6edc452`, live with the console redeploy.

- **[2026-12-05 batch] Load/unload "never fail" audit** — every A→B path
  walked and grounded in llama-swap v270 source (`internal/router/base.go`
  Unload): an unload funnels through the run loop and stops a loading
  process, but it also **drops queued waiters with an error** — so the door
  must never unload while someone waits. Sticking points fixed: (1)
  `_cancel_load` now stands down on live demand, a queued waiter, or a fresh
  intent naming the target — a cancel can no longer shoot down a re-pick
  (the "load button half the time" bug); (2) the cancelled request's own
  intent is cleared so idle backstops stop resurrecting a model whose caller
  left; (3) swap-to.sh retries the probe once before failing and cancels an
  orphan load-in-flight when nobody else wants it; (4) console Unload is
  refused only when requests FOR THAT MODEL are inflight (was: any stream
  anywhere), with force=true as the emergency exit. Cancel-during-load
  semantics already matched Spec's rule (cancel before first byte → unload;
  prefill/generation started → hysteresis); now pinned by 9 new door checks
  (130/130) — commit `5b72e2b`, console live 00:54, door staged for Spec's
  restart.
- **[2026-12-05 batch] keep-warm backstop was 401-DEAD** (root cause of
  unloaded models resurrecting): the deployed `keep-default-warm.sh` carried
  masked `Bearer ***` literals in both its /running probe and its warm curl
  (verified: real key→200, masked→401). Rewritten with the key derived from
  config.yaml plus a manual-suppression gate (model-lock or a manual-mode
  `suppress_backstops_until` stands it down); console Unload writes a 24 h
  suppression so an explicit Unload holds the slot empty. Commit `5b72e2b`;
  live immediately (timers read the script per-run).
- **[2026-12-05 batch] Status rename + colors** — model table now says
  loading/prefill/generating/loaded/unloaded/disabled (retired "processing
  prompt", "working", "ready", "parked"); disabled=red, unloaded=yellow,
  all others green, same badge style. Pinned by contract tests — `5b72e2b`,
  live.
- **[2026-12-05 batch] Smaller queue cards** — planned to a 320×52 card in a
  72px strip: name ellipsised at ~160px, status span fixed at 132px, one
  10px meta line (was 360×70/88px). Playtest re-pinned and passing —
  `5b72e2b`, live.
- **[2026-12-05 batch] Terminal follow** — the old only-if-already-at-bottom
  gate is gone; follow now pins BOTH the log box and the main pane scroller
  to the bottom every poll — `5b72e2b`, live.
- **[2026-12-05 batch] Queued requests always visible** — the door now
  publishes `held_requests` (model, phase, wait, est. tokens) for requests
  parked in the hysteresis hold or waiting on an engine-down fail-open, and
  the queue strip renders them as cards; the stat-wait tile counts them.
  Was invisible whenever the model wasn't loaded. `5b72e2b`; live after the
  door restart.
- **[2026-12-05 batch] Load time honest** — counted from the `systemctl
  start` call through unit-active UNTIL the engine reports READY in
  llama-swap /running (first prefill), instead of stopping at unit-active
  ("a few seconds" while weights were still streaming). Legacy callers
  unaffected; pinned by a new engine-metrics test — `5b72e2b`, live.
- **[2026-12-05 batch] Favicon left of the title** — brand is now
  `<img>` + GLAISS wordmark — `5b72e2b`, live.
- **[2026-12-05 batch] Top bar: proxy IP:port chip** — a 172px tile left of
  the busy tile shows the DOOR's LAN address (single-proxy rule; the console
  never proxies), click copies the OpenAI base URL `http://<ip>:8080/v1`;
  verified live at `192.168.4.164:8080`. `5b72e2b`, live.
- **[2026-12-03] slot-watchdog `parked()` counted nothing** — read the wrong
  `ss` columns (addresses instead of queue sizes) and swallowed the parse error
  in a bare except, so every count was 0. Fixed in `deaa48f`; live via the
  watchdog timer.
- **[2026-12-03] door fail-open health-gated the wrong port** — mid-forward
  FAIL-OPEN waits health-checked :8085 while forwarding to a registry port, so a
  healthy model could park 1500 s on an unrelated engine's health. Fixed in
  `7e000f4` (gates check the model's own port); staged in `~/llama-swap`,
  awaiting Spec's door restart.
- **[2026-12-03] on-demand checkbox didn't reflect the click** — the page's
  optimistic update called `apply(!enabled)`, reasserting the pre-click value
  until the next poll. Fixed in `c16f188`; live on the console.
- **[2026-12-03] DeepSeek 1-in-flight cap in the door** (`DS_CONCURRENCY_ONE`) —
  Spec: remove it; the engine limits its own queue, like every other model.
  Removed (set + `_model_limit()`; the pump admits all same-model waiters).
  `01019e7`; door suite 121/121 incl. `t_no_door_side_cap`; staged, inert until
  Spec restarts the door.
- **[2026-12-03] DeepSeek reasoning-effort rewrite in the door**
  (`guard_ds_effort`) — Spec: harnesses figure effort out; pass through as-is
  for every model. Deleted with its call site (`t_effort_passthrough` pins that
  bodies arrive verbatim AND that the guard stays gone). `01019e7`; staged.
- **[2026-12-03] on-demand/window gate could fail open on alias spellings** —
  gate now canonicalizes BOTH the file entries and the request name through the
  catalog (`on_demand_gate`), keeps raw spellings too, fails open when the
  catalog is down. `01019e7`; `t_gate_matches_any_spelling`; staged.
- **[2026-12-04] GLM requests never showed the measured cached-prompt info on
  the cards** (`length x/y` recompute/total) — glm-fast publishes the same
  truth under different names (`active`, `prompt_tokens`+`prompt_reused`,
  `prefill_tok_s_mean`); folded into the strata vocabulary in
  `parse_engine_metrics` (engine at ~/project-maya untouched). `01019e7`; live.
- **[2026-12-03] generated `onclick` attrs broke on apostrophe model names** —
  5 builders emitted raw `${JSON.stringify(name)}` into single-quoted attrs;
  now all pass through `jsAttr`. `01019e7`; contract test + playtest round-trip
  check; live.
- **[2026-12-04] VRAM tile showed `0/… GB` when collector data is missing** —
  `||0` coercion replaced with null pass-through, tile renders `—`. `01019e7`;
  live.
- **[2026-12-04] Logs unit dropdown never gained new services** — rebuild is now
  signature-driven and preserves a still-valid selection. `01019e7`; live.
- **[2026-12-04] "the queue shows weirdly depending on the tab you're in"** —
  FOUND AND FIXED: `#queue-strip` was a shrinkable flex item of the
  overflow-hidden column body, so tall tab content squeezed it per tab
  (desktop 88→23 px on Logs; phone 19/57/66/76 px) while its 70 px cards
  clipped. `flex:none` makes it shrink-proof on both axes. `01019e7`; pinned by
  `test_queue_strip_cannot_be_squeezed_by_tab_content` + per-tab height checks
  in the playtest (desktop + phone); live.
- **[2026-12-04] any console fetch failure claimed "waitroom door unreachable"**
  — poll failures now fail `consoleOk`; the door message only shows while the
  console itself answers. `e5c6063`; live.
- **[2026-12-04] llama-q4 invisible on the console after the Qwen4 cutover** —
  the cutover session left the GlAIss deploy pending; llama-qwen→llama-q4 rows,
  port map, synthetic probe and journal units shipped. `6e60a81`; live.
- **[2026-12-01-parity, reopened by audit] llama-q4 cards would load blank** —
  mainline llama.cpp has no JSON /metrics (Prometheus text; `--metrics` off by
  design), so the 2026-12-01 "all models show the same card info" rule would
  break the moment q4 first boots. `GET /slots` (always on) carries
  `n_prompt_tokens_processed`/`n_decoded` — the same reading/generating truth;
  `parse_slots_metrics` normalizes it, rates from poll deltas. `caa6f41`; live
  (adapter fixture-tested; gets its first live card when Spec boots q4).
- **[2026-12-02] most recent observed load time next to the model load button** —
  found unshipped in the history audit, now shipped: the monitor observes
  activating→active per model unit and persists the duration
  (`~/.llama-swap/model-load-times.json`); each model row shows
  `last load 4m12s` left of its Load button. `caa6f41`; live — first real
  numbers appear on the next load the console watches (honest `—` until then).

- **[2026-12-04] q4 showed no lifetime avg dec/pp** — the Models-tab averages
  fold strata-schema JSON `/metrics` totals, which mainline llama.cpp does not
  publish (Prometheus-only, `--metrics` off by design); the `/slots` parity
  work (`caa6f41`) covered cards + live rates only, so Qwen4 never entered
  `model-token-stats.json`. Fixed: `parse_slots_metrics` now synthesizes
  strata-schema `totals` from observed /slots deltas (finalized tasks + capped
  in-flight partials), so the existing per-poll `fold_engine_totals`
  accumulates them like every other engine. `4c333c4`; suite 76/76; live via
  `install.sh web`.
- **[2026-12-04] slots phase stayed "reading" on KV-cached prompts** —
  `n_prompt_processed` counts only recomputed tokens, so on a cached prompt it
  never reaches `n_prompt_tokens`; the old `processed < total` test pinned the
  phase through generation and misattributed decode time to reading (q4's
  first live task: 514 tokens, `decode_ms` 0). Phase now flips on
  `decoded > 0`. `1b184c4`; suite 77/77; live via `install.sh web`.
- **[2026-12-08] Queue card said "queued" while its model was still loading** —
  the card's status word now follows the queue itself: llama-swap reports a
  model whose engine it is starting in `/running` as NOT-ready (`booting`; the
  snapshot already carries the view as `model.llama_swap_running`), so the
  request that model's load is happening FOR reads `loading model`, and
  `queued` is only ever for requests that are NOT first in queue (head of
  queue = oldest admitted, computed per model). The head card at a ready-but-
  idle engine reads `prefill` instead of `queued` — no numbers until the
  engine reports them, and only claimed while the engine live block is
  readable. Side fix: the waiting tile now counts admitted requests whose
  engine is still loading (the old loaded-model-only math read 0 while their
  cards waited). `bb3870a`; suite 87/87; playtest green incl. the new
  synthetic-booting phase; live via `install.sh web` (page-only — the door
  was not touched or restarted).

- **[2026-12-16] Hermes plugin — GlAIss inside Hermes desktop/webapp** — Spec
  asked for GlAIss's full features inside Hermes via a sidebar icon. Shipped:
  `hermes_plugin/plugin.js` (sidebar/rail icon, `/glaiss` route, ⌘K command)
  embeds the live console page in a sandboxed iframe — same interface, zero
  drift — with a health dot, per-install base-URL setting, frame reload and
  open-in-browser. Installed by `scripts/install-hermes-plugin.sh` (FOLDER
  symlink into `~/.hermes/desktop-plugins`, hot-reload where watch events
  arrive). Two console
  changes carry the embed: CORS `Access-Control-Allow-Origin: *` for
  Origin-carrying requests (sandboxed frames fetch with an opaque origin;
  `test_console_cors.py`), and native alert/confirm/prompt replaced by the
  in-page `#dialog` overlay — in a sandboxed frame the native modals are
  suppressed silently, which would have killed reset, the window editor and
  the force-retry there (pinned by `test_no_native_modal_dialogs` + the
  playtest's dialog phase). Commit `d6a41cc`; pytest 95; console redeployed
  (`:8899` live with CORS, verified by header); playtest green incl. dialogs;
  plugin folder-installed on mpu (the Webapp
  door at `:9119` serves `desktop-plugins`, route verified 401=mounted+gated);
  renderer shows the rail icon on its next plugin scan (⌘K → Reload desktop
  plugins forces it). Same-day follow-ups: folder-level install and default
  base `https://glaiss.nuclearquads.com` per Spec (webapp is used from other
  devices; the Access login page is un-frameable, so first login per device
  goes through the open-in-browser button — mechanics in `README.md`
  §Hermes plugin). Commits `ea65da3`, `03e1678`, default → tunnel commit below.

- **[2026-12-15 batch] Last-load time closes on the FIRST PROMPT (issue #5,
  #1 folded)** — the observer clock (unit `activating` sighting → engine)
  no longer stops at llama-swap READY: READY ends only the boot phase, and
  the clock closes the first time the engine is seen working on a prompt
  (`complete_load_on_prompt` in the collectors, wired in the monitor from
  the engine live block). GLM's "1m" that was really 3–5m came from the
  clock ending at READY — the weights were still streaming (Spec: "time
  from load button clicked to starting prompt processing"). A load that
  never receives traffic records nothing until its first request; that is
  the definition, not a gap. The `last load` tooltip now states it.
  Status: shipped for merge (agent PR, issue #5); `install.sh waitroom
  --no-restart` stages — restart is Spec's call.

## Decisions (no change)

- **Media (Comfy) slot protection** — Spec: "sounds fine?" → verdict: keep.
  Load-bearing for the single-GPU-slot design (text requests must not eject a
  live Comfy render); no change.
- **Naming chain for nameless requests** (last-model → intent → default → Qwen
  fallback) — answer to Spec's question: no, nameless requests are served by
  whatever is loaded; the chain only decides what a nameless request adopts
  when the box is empty and a warm is landing. No change.
- **Charts bridge null samples across gaps** (line advances x on null) — Spec:
  "sounds fine as-is". Reverted to the bridge; `e5c6063` pins the bridge form
  so it can't be "fixed" uninvited.

## History audit (2026-12-04, per Spec's request)

Swept past sessions for GlAIss asks that never completed:
- 2026-12-01 nine-item UI-stability list: all shipped in that campaign
  (fixed sizes/10 Hz/waited-time/loading badge/cards-while-unloading); the
  "27B → Q8" rename item is MOOT — the 27B was deleted in the 2026-12-04 Qwen4
  cutover. Card parity was the exception that q4 re-opened: fixed above.
- 2026-12-02 load-time-by-the-load-button: NOT shipped → fixed above.
- 2026-12-04 Qwen4 cutover's pending "GlAIss deploy": fixed above (`6e60a81`).
- Door FALLBACK_MODEL "Qwen 3.8 Flash Next Q4" verified still valid (that is
  the strata31 catalog entry, weights intact — the cutover replaced the :8086
  llama.cpp slot only).

  ## 2026-12-16

  - **Show Qwen 4's speed in the Models-tab averages** (Spec: "Make it show the
  speed in glaiss in the average section"). NInfer (the Qwen 4 engine, live on
  mpu since 2026-12-16) serves Prometheus TEXT at /metrics mixing `ninfer:`
  and `llamacpp:` families — the collector's JSON parsers could not read it,
  the fold stayed empty, and the row's all-time averages sat at "—" while the
  engine served at ~161 t/s. Fix: `parse_ninfer_metrics` maps the llamacpp:
  counters onto the fold schema — every mapping verified against the engine's
  own rate gauges to the decimal (`tokens_predicted_total /
  tokens_predicted_seconds_total` = `predicted_tokens_seconds`;
  `prompt_tokens_total / prompt_seconds_total` = `prompt_tokens_seconds`, with
  the excluded reused tokens restored from `ninfer:reused_prompt_tokens_total`
  so `prompt_read` stays the recomputed count). Live rates are poll deltas
  (the engine's gauges are lifetime averages — honest fallback, misleading
  "now"); `since` is the floored process-start stamp from `uptime_seconds`, so
  a console restart keeps the run's identity and an engine restart
  re-baselines. Status: shipped in `0094309` (deployed 2026-12-16 22:17;
  verified live — Qwen 4 row: avg 189.3 dec / 6540.5 prefill over 39
  measured requests, QFN's averages untouched).
- **Qwen 4 card: gen token count + prefill %** (Spec: "In the cards it doesn't
  show the gen token amount or pp percentage"). NInfer has no per-request live
  block; probes of the running engine (2026-12-16) established the truth it
  does expose: `/slots` while busy carries `is_processing` + the in-flight
  prompt's TOTAL (`n_prompt_tokens` == `usage.prompt_tokens` exactly,
  `n_prompt_tokens_cache` == `cached_tokens`), and the `/metrics` counters
  delta exactly per request (`prompt_tokens_total`, `tokens_predicted_total`).
  The parser now tracks the request boundary (`requests_processing` +
  `requests_total`) and fills `live_prompt_read/total` + `live_generated` (the
  card's `prefill · X%` / `generating · N tokens`) plus the completed
  request's `length x/y` numbers; a boundary missed between polls degrades to
  no live fields, never to wrong ones. Phase is now window-honest too: a
  request that just became busy reads first. Status: shipped in `35d753f`
  (deployed 22:26; verified live with an uncached 57,088-token request —
  live_prompt_read climbed 0→49,152 in the engine's 8,192-token read blocks
  against live_prompt_total 57,088 == usage.prompt_tokens exactly, then the
  completed request's 52,992 landed in prompt_total/prompt_read; 104 tests).

## 2026-12-17

- **Quant-agnostic rename left door fallbacks stale** (found in the drift
  audit behind "are the fixes deployed?"). The 2026-12-14 rule renamed the
  live catalog entry to `Qwen 3.8 Flash Next` (config.yaml is the arbiter),
  but the repo's `waitroom.py` still carried `FALLBACK_MODEL = "Qwen 3.8
  Flash Next Q4"` — the deployed copy had that correction only as an
  uncommitted in-place edit (the drift the installer silently overwrites) —
  and `slot-watchdog.py` returned the dead `...Q4` name as its last-resort
  fallback in BOTH repo and deployed copy, so a stickiness-chain miss there
  targets a model that no longer exists. Supersedes the 2026-12-13 note that
  the Q4 name was "still valid": the rename landed the next day. Both files
  reconciled to the live name; suites green (console 106, door 163/163).
  Also found: deployed `model_control.py` predates the llpc→mpu rename
  (`C.LLPC_SWAP_TO` — deployed collectors export only `MPU_SWAP_TO`); the
  repo copy is correct and syncs at the next `install.sh waitroom`. Status:
  fixed in this commit; staging + door restart remain Spec's call.

## 2026-12-20

- **Wall power must be the Mac Pro smart plug only + $/M-token cost rows**
  (Spec). The HA plug "Mac Pro" (`sensor.mac_pro_power`) is now the console's
  ONLY wall source — `estimate_wall_power`, `AC_LOSS_FACTOR`/`AC_ALWAYS_ON_W`
  and `system_power_ac_w` are deleted; the tile reads `wall` and the chart
  plots `wall_w`, blanking with a reason on stale/outage instead of guessing.
  New `collectors.ha_plug()` also reads the plug's cumulative kWh counter and
  the fold attributes its per-poll Wh to the loaded model only while the
  engine worked (90 s plug-report-lag grace for late steps; deep idle free;
  no idle-baseline subtraction — rates are upper bounds). Each model row gains
  `Cost/M tok`: `in`/`cch`/`out` priced at `GLAISS_PRICE_KWH` (default 0.13),
  energy split prompt-vs-decode by measured phase times over OBSERVED windows
  only, fresh-vs-cached time split by least squares on (Δprompt_ms, fresh,
  cached) pairs. Legacy `cost` dicts without observed-window sums migrate to
  fresh (their Wh had no paired time base). Tested on the one loaded Qwen only
  (Spec's scope); 135 console tests + door 180/180 + playtest `failures: []`.
  Status: fixed in this commit (deployed `install.sh web`).
- **Say "power", not "wall"** (Spec follow-up same day). Tile `wall` →
  `power`, chart `Power at the wall` → `Power`; UI contract now forbids any
  visible "wall" wording (internal `wall_w` JSON keys stay, hidden). Status:
  fixed, commit `e1e45d0`, deployed.

## 2026-12-24

- **Buttons greyed out while a model loads/unloads** (Spec, issue #19) —
  `syncJobBadge` disabled EVERY `.mini` button whenever any control job was
  queued or running, so Load/Unload/window-`set`/`reset` all died for the whole
  load or unload. Spec's rule: those buttons are a direct `systemctl start` /
  `stop` against that model's OWN unit, which is independent of whatever
  request happens to be streaming — and switching models mid-load is exactly
  when he reaches for them. The blanket disable is gone; the job list now drives
  the header badge only. The one disable that stays is per-row and earned: an
  `unlisted` model has no unit to start (`modelActions`). Pinned by
  `test_model_buttons_stay_clickable_while_a_job_runs` (console 136, door
  180/180). Status: PR open (`agent/issue-19`); console-side only — `install.sh
  web` stages it, the glaiss restart is Spec's call.
