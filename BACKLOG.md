# GlAIss — Spec's bug & feature tracker

Standing rule (Spec, 2026-12-04): every bug/feature he hands over goes in here
FIRST, then gets implemented, then gets marked fixed. One line per item, newest
at the bottom of its section. Nothing leaves this file when fixed — status just
flips, with the commit/deploy reference.

## Fixed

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

## Open — model-difference round (2026-12-03, verdicts from Spec)

1. **DeepSeek 1-in-flight cap in the door** (`DS_CONCURRENCY_ONE`) — Spec:
   remove it; the engine should be the one limiting and managing its queue, like
   every other model. Status: fix in progress.
2. **DeepSeek reasoning-effort rewrite in the door** (`guard_ds_effort`) —
   Spec: let the harnesses figure effort out; pass through as-is for all
   models. Status: fix in progress.
3. **Media (Comfy) slot protection** — Spec: "sounds fine?" → Agent verdict:
   keep. It is load-bearing for the single-GPU-slot design (text requests must
   not eject a live Comfy render); no change.
4. **On-demand/window gate spelling + parked-waiter semantics** — Spec: resolve
   as I think best → verdict: keep the parked-waiter semantics (excluded from
   idle-handoff, re-pumped on re-enable); make the gate match any known
   spelling of a model (canonicalize through the catalog) so a disabled entry
   can't fail open on an alias. Status: fix in progress.
5. **Naming chain for nameless requests** (last-model → intent → default →
   Qwen fallback) — Spec asked "don't all requests need to name a model?" →
   answer: no. A request WITHOUT a model is served by whatever is loaded; the
   chain only decides what a nameless request adopts when the box is empty and
   a warm is landing. No change; documented here.

## Open — UI bug round (2026-12-03, verdicts from Spec)

1. **Generated `onclick` attrs break on apostrophe model names**
   (`onclick='${JSON.stringify(name)}'` in 5 builders) — Spec: fix. Status: fix
   in progress.
2. **VRAM tile shows `0/… GB` instead of `—` when collector data is missing**
   (`(s.vram_used_mib||0)*1048576`) — Spec: fix. Status: fix in progress.
3. **Logs unit dropdown never gains new services** (options appended only when
   exactly 1 option exists) — Spec: fix. Status: fix in progress.
4. **Any console fetch failure flips the pill to "waitroom door unreachable"**
   (poll catch sets doorOk) — Spec: fix (split console-unreachable from
   door-unreachable). Status: fix in progress.
5. **Charts bridge null samples across gaps** (line advances x on null) —
   Spec: sounds fine as-is. No change.

## Open — queue display

- **[2026-12-03] "the queue shows weirdly depending on the tab you're in"** —
  Probed 4 ways on the live page: strip DOM is byte-stable across tabs under
  frozen state; render cadence is clean on every tab even during a 10/s door
  event flood; strip scrollLeft persists across the 1 s rebuilds; CSS has no
  tab-keyed rule touching the strip. Asked Spec for the concrete symptom
  (2026-12-03); awaiting his answer. NOT FIXED — do not guess a fix.
- **[2026-12-04] GLM requests never show the measured cached-prompt info on the
  cards** (`length x/y` — recompute/total); worked on Qwen, so cards are not
  equal across models. Root cause: the glm-fast engine publishes the same truth
  under different names — live `active` (not `running`), `prompt_tokens` +
  `prompt_reused` (not `prompt_total` + `prompt_read`), per-request
  `prompt_tokens` + `reused`, `prefill_tok_s_mean` (not `prefill_tok_s`) — so
  the console parser never fills the measured fields and the card sits on the
  rough `length ~N` estimate forever. Spec: "The cards should have all the same
  info regardless of model." Fix: fold GLM's names into the strata vocabulary
  in `parse_engine_metrics` (console-side; the engine at ~/project-maya is the
  live serving unit — hands off). Status: fix in progress.
