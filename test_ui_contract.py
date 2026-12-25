"""Guard the console page's JS against DOM drift.

Two outage classes have already happened here, both invisible to the API:
`$('…')` is `getElementById` while a call site passed a CSS selector, so the
render loop threw every 2 s and the page stayed blank while every endpoint
returned 200; and dead status chrome (live/connected/door/arbiter tiles, a
placeholder queue box) told lies about state that was already shown elsewhere.
These checks pin the contract the page must keep.
"""

from __future__ import annotations

import re
from pathlib import Path

STATIC = Path(__file__).resolve().parent / "glaiss_app" / "static" / "index.html"

# Chrome that used to sit in the header and said nothing useful (Spec 2026-11-21).
BANNED_IDS = ("stat-live", "stat-monitor", "stat-door", "stat-active",
              "ws-dot", "monitor-dot", "job-status", "waitroom-lane",
              "stat-pp", "stat-decode", "last-event", "live-state")
BANNED_WORDS = ("arbiter", "/api/cancel", "/api/config", "provider_host",
                "prompt-body", "response-body", "openResponses", "stat-proxy",
                "in flight")


def _html_and_js():
    html = STATIC.read_text()
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)
    assert scripts, "console page must ship an inline script"
    return html, "\n".join(scripts)


def test_all_js_element_ids_exist():
    html, js = _html_and_js()
    ids = set(re.findall(r'id="([A-Za-z0-9_-]+)"', html))
    used = set(re.findall(r"\$\('#?([A-Za-z0-9_-]+)'\)", js))
    assert used, "expected the page to look elements up by id"
    missing = sorted(used - ids)
    assert not missing, f"JS looks up ids that the page does not define: {missing}"


def test_dollar_helper_tolerates_selector_prefix():
    """`$` must strip a leading '#', otherwise selector-style call sites return null."""
    _, js = _html_and_js()
    decl = re.search(r"const \$ = ([^\n]+)", js)
    assert decl, "expected a const $ helper"
    assert "getElementById" in decl.group(1)
    assert re.search(r"replace\(/\^#", decl.group(1)), "$ must normalize '#id' to 'id'"


def test_dead_chrome_stays_dead():
    """No connection tiles, no door address, no 'arbiter' label, no fake queue box."""
    html, js = _html_and_js()
    for token in BANNED_IDS:
        assert token not in html, f"{token}: removed status chrome is back"
    for word in BANNED_WORDS:
        assert word not in html, f"{word}: removed/dead concept is back"
    assert "setStatus" not in js, "the dot/status helpers went away with the tiles"
    assert "nothing queued" not in html, "the queue must not show a placeholder request"


def test_brokenness_is_what_shows_the_indicator():
    """Quiet when healthy; one named reason when the channel or the door is down."""
    html, js = _html_and_js()
    assert 'id="offline"' in html and 'id="offline-text"' in html
    assert "#offline{" in html and "#offline.show{display:inline-flex}" in html, \
        "the offline pill must be hidden by default"
    assert "state.wsOpen" in js and "state.doorOk" in js
    for reason in ("console channel down", "waitroom door unreachable"):
        assert reason in js, f"offline indicator must name '{reason}'"


def test_redundant_manual_controls_are_removed():
    """Spec 2026-11-22: AUTO / Resume auto / NO LOCK / Unlock duplicated the
    per-model enable checkboxes and are gone. Load is a plain model action."""
    html, js = _html_and_js()
    for cid in ("chip-mode", "chip-lock", "chip-mode-text", "chip-lock-text",
                "resume-auto", "unlock-btn"):
        assert f'id="{cid}"' not in html, f"{cid} must not be in the page"
    for token in ("Resume auto", "Unlock", "AUTO", "MANUAL", "NO LOCK", "LOCKED ·"):
        assert token not in html and token not in js, f"removed control token reappeared: {token}"
    assert "/api/control/unlock" not in js and "/api/control/resume_auto" not in js
    assert "lock_after_load" not in js, "Load must not re-add the lock action"


def test_prompt_sizes_render_on_queue_boxes():
    """Spec 2026-11-24 (fixed 2026-11-25): every queue card carries a
    prompt-size stat. The ENGINE's measured numbers belong to the ONE request
    its live block tracks, so only that card shows them — every other card
    shows the door's ~4-chars/token estimate (previously all running cards
    echoed the same engine numbers and jumped together). Whole numbers,
    thousands separators."""
    html, js = _html_and_js()
    assert "function promptSpan" not in js and "const promptSpan" in js, \
        "the queue section builds one prompt stat span per box"
    assert "engine_prompt_total" in js and "engine_prompt_read" in js, \
        "the exact engine numbers drive the box"
    box_src = js.split("const promptSpan")[1].split("};")[0]
    assert box_src.count("length ") >= 2, \
        "Spec 2026-12-01: the prompt stat reads 'length x/y' — recompute/total on the live card"
    assert "cached" not in box_src, \
        "Spec 2026-11-25: prompt + to-process make cached redundant — no cached metric in the box"
    assert "prompt_tokens_est" in js, "the door estimate feeds queued/running boxes"
    assert "toLocaleString('en-US')" in js, "token counts render whole with separators"
    assert "length ~" in box_src, \
        "an estimate is labeled approximate, never dressed as exact (Spec 2026-12-01 wording)"
    # A QUEUED box must never wear the engine's exact numbers: they belong to
    # the request the engine is actually working on, not one that has not
    # reached it yet — the waiting list calls the span with no request model.
    queue_block = js.split("(m?.waiting||[]).forEach")[1].split("});")[0]
    assert "promptSpan(null" in queue_block, \
        "queued boxes show only the estimate, never the running request's exact numbers"


def test_redundant_tiles_and_queue_jargon_are_gone():
    """Spec 2026-11-24: the hold tile, the engine-requests tile and the
    'llpc waitroom console' subtitle are gone; the queue boxes stopped speaking
    door internals (quantum/handoffs) and the loaded-model name is not echoed
    next to the loaded-model tile."""
    html, js = _html_and_js()
    for cid in ("stat-hold", "stat-reqs"):
        assert f'id="{cid}"' not in html, f"{cid} must not be in the page"
    assert "llpc waitroom console" not in html, "the brand line is just GLAISS"
    assert ">waiting<" in html and ">generating<" in html, \
        "the top bar shows generating and waiting as two DISTINCT tiles (Spec 2026-11-25)"
    assert "queue length" not in html, "the containment-based 'queue length' tile is gone"
    busy_line = next((l for l in js.splitlines() if "$('stat-busy').textContent" in l), "")
    assert "m.active" not in busy_line, "the generating tile must not echo the model name"
    assert "quantum" not in js.split("function activityBoxes")[1].split("function renderQueue")[0], \
        "queue boxes are one box per request, not quantum counters"
    assert "handoffs" not in js.split("function activityBoxes")[1].split("function renderQueue")[0]
    assert "quantum left" not in js, "the Models tab must say it in plain words"


def test_queue_shows_only_live_activity_for_five_seconds():
    html, js = _html_and_js()
    assert re.search(r"const DONE_SHOW_S = 5;", js), "finished requests age out after 5 s"
    assert "state.done = state.done.filter" in js
    assert "m.inflight > 0" in js, "a box only counts as generating with work in flight"
    assert 'id="queue-hint"' in html and "nothing generating or queued" in html, \
        "an empty queue reads as a hint, never as a request box"


def test_token_chart_shows_decode_and_prefill_on_two_axes():
    html, js = _html_and_js()
    assert "function drawTokenChart" in js
    assert "decode t/s" in js and "prefill t/s" in js, "both series must be labeled"
    assert "drawChart('tps-chart'" not in js, "token speed is no longer decode-only"
    assert "inflight_requests" in js, "the queue renders one box per in-flight request"


def test_queue_is_horizontal_and_logs_scroll_only_inside_the_box():
    """Mobile: the queue is a left/right strip and the PAGE never scrolls
    (Spec, 2026-11-24: the earlier whole-page-scroll mobile rule created a
    second scroll area that stranded log follow). Scrolling happens inside the
    ops pane, and on the Logs tab only inside #log-box."""
    html, _ = _html_and_js()
    assert re.search(r"\.qboxes\{[^}]*flex-wrap:nowrap", html), "queue boxes must not stack"
    assert re.search(r"#queue-strip\{[^}]*overflow-x:auto", html)
    assert re.search(r"body\{[^}]*overflow:hidden", html), "the page itself must not scroll"
    mob = re.search(r"@media\(max-width:700px\)\{(.*?)\}\s*</style>", html, re.S)
    assert mob, "expected a mobile block in the stylesheet"
    css = mob.group(1)
    assert "overflow:auto" not in css and "overflow:visible" not in css, \
        "mobile must not re-introduce a page-level scroll container"
    assert re.search(r"\.stats\{[^}]*overflow-x:auto", html), "stats must swipe away, not stack"
    assert re.search(r"#pane-logs\.active\{[^}]*display:flex", html), \
        "the logs pane must be a flex column so the box can fill the screen"
    assert re.search(r"#log-box\{[^}]*flex:1", html), "the log box fills the pane"
    assert re.search(r"#log-box\{[^}]*overflow:auto", html), "the log box owns the scroll"
    assert "box.scrollTop = box.scrollHeight" in html, "follow mode pins the newest line"


def test_on_demand_switch_lives_in_the_model_catalog():
    html, js = _html_and_js()
    assert 'id="models-body"' in html and "On demand" in html
    assert "type=\"checkbox\"" in html and "setOnDemand(" in js
    assert "/api/control/on_demand" in js
    assert "on_demand_disabled" in js, "the parked list comes from the door state"
    assert 'id="ondemand-warn"' in html, "parking every model must be called out"


def test_model_table_does_not_repaint_under_a_click():
    """The 2 s poll must not rebuild the catalog when nothing changed: a rebuild
    replaces the checkbox a click is landing on, and showed a stale value for a
    cycle after toggling (found in the rendered DOM, 2026-11-21)."""
    _, js = _html_and_js()
    assert re.search(r"const sig=JSON\.stringify\(", js), "row signature required"
    assert re.search(r"if \(sig===state\.modelsSig\) \{ updateSpeedCells\(rows\); return; \}", js), \
        "an unchanged model table must not be re-built (speeds refresh in place)"
    assert "state.modelsSig=null" in js, "a toggle must force the row to repaint"
    assert re.search(r"r\.name===name\) r\.on_demand=on", js), \
        "the toggle must update the row optimistically, not wait for the next poll"


def test_model_rows_carry_their_own_speed_and_window():
    """Per-model ALL-TIME averages live in the catalog row (Spec 2026-11-25:
    shown for every model all the time, with a reset), and the schedule window
    is editable there too."""
    html, js = _html_and_js()
    assert "modelSpeedText" in js and "updateSpeedCells" in js
    assert "x.avg_decode_tps" in js and "x.avg_prefill_tps" in js, \
        "rows show all-time averages, not just-loaded numbers"
    assert "resetModelStats" in js and "/api/control/reset_stats" in js, \
        "each model's stats row has a reset button"
    assert "Avg speed" in html
    assert "/api/control/schedule" in js and "editWindow" in js
    assert "Window" in html, "the catalog has a schedule column"


def test_running_card_shows_live_prompt_progress_then_generation_count():
    """Spec 2026-11-25 (two clarifications): the live readout lives in the
    TOP-RIGHT OF THE REQUEST CARD, and cards that have not started prompt
    processing / generation yet must say `queued` with the dimmed green outline
    — only as many cards wear the active accent border as the engine actually
    runs in parallel (engine_live_running; serving=1 today, so exactly one).
    Superseded in part 2026-12-08: `queued` is only for cards that are NOT
    first in queue (see test_first_card_says_loading_model_not_queued)."""
    html, js = _html_and_js()
    split = js.split("function engineSplit")[1].split("function anchorLive")[0]
    assert "engine_live_running" in split, \
        "the active-card count comes from the ENGINE's own slot count"
    extrap = js.split("function anchorLive")[1].split("function activityBoxes")[0]
    assert "prefill ·" in extrap and "generating ·" in extrap, \
        "the extrapolator produces prefill percent, then the generated token count"
    assert "engine_live_prompt_read" in extrap and "engine_live_prompt_total" in extrap \
        and "engine_live_generated" in extrap, "the engine live block feeds the anchor"
    block = js.split("function activityBoxes")[1].split("function renderQueue")[0]
    assert "const ls = liveStatus();" in block, \
        "the active card's status comes from the extrapolator, not raw fields"
    assert "engine_live_generated" not in block, \
        "raw live fields moved into the anchor — the card must not read them twice"
    assert "'queued'" in block and "es.liveTarget" in block, \
        "cards waiting their turn at the engine say 'queued', never the active status"
    assert "'qbox running' + (isActive ? '' : ' behind')" in block, \
        "only engine-slot cards keep the accent border; the rest get .behind"
    assert "running.behind" in html and "rgba(66,211,163,.38)" in html, \
        ".behind renders the dimmed green outline"
    assert "waiting <b>" in block, "engine-queued cards count their waiting time"
    assert "waited <b>" not in block, \
        "Spec 2026-12-01: a card shows ONE time value — 'running x' while the engine " \
        "works on it, never a separate door-wait line"
    assert "request <b>" not in block and "req_id" not in block, \
        "Spec 2026-12-01: no 'request N' labels and no ids on the cards"
    assert "promptSpan(i === liveT" in block, \
        "the engine's MEASURED prompt numbers go on the live card ONLY — " \
        "before this every card echoed them and they all moved together " \
        "(liveT = liveTarget, probe-guarded per issue #2)"
    waiting_block = js.split("(m?.waiting||[]).forEach")[1].split("});")[0]
    assert "waiting <b>" in waiting_block, "door-queue cards count their wait as 'waiting x' (Spec 2026-12-01)"


def test_first_card_says_loading_model_not_queued():
    """Spec 2026-12-08: a request waiting for its model to load must read
    `loading model` where the status word goes; `queued` is for requests that
    are NOT first in queue. The proof that the engine is loading is llama-swap
    reporting the model in /running with a NON-ready state ('booting') — the
    snapshot carries that as model.llama_swap_running. The head card at an
    idle-but-ready engine reads `prefill` (no numbers until the engine
    reports them)."""
    html, js = _html_and_js()
    assert "function bootingModels" in js and "llama_swap_running" in js, \
        "the loading signal comes from llama-swap /running's non-ready state"
    block = js.split("function activityBoxes")[1].split("function renderQueue")[0]
    assert "'loading model'" in block, "the load-waiting head card says 'loading model'"
    assert "headIdx" in block and "isHead" in block, \
        "head-of-queue is COMPUTED per model (oldest admitted), never assumed"
    assert "boot.has(k)" in block and "headIdx[k] === i" in block, \
        "the loading label is gated on the head of that model's queue"
    assert "'prefill'" in block and "engineOk" in block, \
        "the head at an idle-but-ready engine says prefill, and only while " \
        "the engine's live block is readable (collectors.engine.ok)"
    assert block.index("boot.has(k)") < block.index("k === loadedKey"), \
        "an engine load outranks the idle-engine prefill label"


def test_queue_strip_never_grows_model_load_or_unload_cards():
    """Spec 2026-12-15 (issue #2): loading or unloading a model must NEVER
    grow a queue card of its own. The only 'loading' signal stays the first
    card of the REAL requests that asked for that model. The card the strip
    used to grow is the door's switch probe — swap-to.sh's canned turn that
    the console's Load button runs: it is machinery, so the door TAGS it and
    the console hides it in every lane (inflight, held, waiting)."""
    html, js = _html_and_js()
    block = js.split("function activityBoxes")[1].split("function renderQueue")[0]
    assert "if (r.probe) return;" in block and "if (h.probe) return;" in block \
        and "if (w.probe) return;" in block, \
        "the switch probe grows no card in any queue lane"
    assert block.index("if (r.probe) return;") < block.index("const k = modelKey"), \
        "the probe is skipped BEFORE head-of-queue is computed — it must " \
        "never steal the 'loading model' label from the user's request"
    assert "reqs[es.liveTarget].probe" in block, \
        "live engine numbers that describe the probe attach to NO card"
    assert "headW" in block and "'loading model' : 'waiting'" in block, \
        "while the probe holds the booting slot, the first WAITING user " \
        "request naming the model reads 'loading model'"
    split = js.split("function engineSplit")[1].split("function anchorLive")[0]
    assert "queuedProbes" in split, \
        "engine-queued count subtracts probe work so the tiles stay honest"
    door = (Path(__file__).resolve().parent / "llpc" / "waitroom.py").read_text()
    assert "def is_swap_probe" in door, \
        "the door itself identifies the switch probe (single source of truth)"
    assert door.count('"probe": bool(e.get("probe"))') >= 3, \
        "inflight, waiting and held snapshots all carry the probe tag"


def test_booting_head_card_wears_a_live_elapsed_timer():
    """Spec 2026-12-17: QFN-class engines stage tens of GB of experts into RAM
    and boot for several minutes; a static 'loading model' label read as a hang
    and working boots got killed mid-progress (every kill cancels the load, so
    the model never came up). The head card must show how long the boot has
    been running, and the monitor must supply it from the activating->ready
    observer (the same one behind the 'last load' chip)."""
    html, js = _html_and_js()
    block = js.split("function activityBoxes")[1].split("function renderQueue")[0]
    assert "boot_elapsed_seconds" in block, \
        "the loading head card wears the monitor's live boot timer"
    assert "fmtLoadDur" in block, "the timer formats like the last-load chip"
    assert "not a hang" in block, \
        "the card's title says the quiet part: minutes of booting is normal " \
        "work, and restarting mid-boot cancels the in-flight load"
    mon = (Path(__file__).resolve().parent / "glaiss_app" / "monitor.py").read_text()
    assert "boot_elapsed_seconds" in mon, \
        "the monitor computes boot_elapsed_seconds while a unit is starting"


def test_row_status_says_loading_while_engine_boots():
    """Spec 2026-12-08: a model row must read `loading` while llama-swap
    reports its engine NOT-ready in /running — 'generating' claimed a
    prefillable engine the weights hadn't reached. The readiness gate lives
    in modelRowStatus BEFORE the loaded/prefill/generating branches."""
    html, js = _html_and_js()
    row = js.split("function modelRowStatus")[1].split("function modelSpeedText")[0]
    assert "bootingModels" in row and "modelKey" in row, \
        "row status must consult llama-swap /running readiness"
    assert "badge('loading','loaded')" in row, \
        "a booting model's row wears the green loading badge"
    assert row.index("bootingModels") < row.index("badge('generating'"), \
        "loading outranks generating while the engine is still booting"


def test_top_bar_counts_engine_state_not_door_admission():
    """Spec 2026-11-25: five door-admitted requests with serving=1 must read
    'generating 1 / waiting 4', not 'generating 5 / waiting 0'.
    Spec 2026-12-08: engine-queued also counts requests whose engine is still
    loading — the old onLoaded-only math read 0 while their cards waited."""
    html, js = _html_and_js()
    assert "$('stat-busy').textContent = es.activeIdx.length;" in js, \
        "generating tile = requests in an engine serving slot"
    assert ("$('stat-wait').textContent = (m.waiting || []).filter(w => !w.probe).length" in js
            and "es.engineQueued - (es.queuedProbes || 0)" in js), \
        "waiting tile = door-held (swap parks + engine-down waits) PLUS " \
        "admitted-but-engine-queued — and the internal switch probe counts as nobody (issue #2)"
    split = js.split("function engineSplit")[1].split("function anchorLive")[0]
    assert "reqs.length - idx.length" in split, \
        "engine-queued = every admitted request without a slot, load-waiters included"


def test_ram_and_vram_tiles_show_used_over_total():
    """Spec 2026-11-25: RAM and VRAM read like '120/128 GB' and '37/40 GB'.
    Spec 2026-12-04: VRAM must pass MISSING data through as null so the tile
    reads '—' — the old `||0` coercion dressed a dead collector up as 0 GB."""
    html, js = _html_and_js()
    assert "fracGB" in js and "const fracGB" in js
    assert "fracGB(s.ram_used_bytes, s.ram_total_bytes)" in js
    assert "||0)*1048576" not in js, "no null-coercion left on the VRAM tile"
    assert "s.vram_used_mib==null?null:s.vram_used_mib*1048576" in js
    assert "s.vram_total_mib==null?null:s.vram_total_mib*1048576" in js


def test_attribute_values_survive_apostrophes():
    """A model name with an apostrophe must not split a generated onclick/
    onchange attribute open (latent XSS-ish breakage; Spec's UI bug 1)."""
    html, js = _html_and_js()
    assert "const jsAttr = v => esc(JSON.stringify(String(v)));" in js, \
        "jsAttr = JSON-encode then HTML-escape is the single quoting helper"
    assert not re.search(r"on(?:click|change)='[^']*\$\{JSON\.stringify", js), \
        "no attribute may be built with raw JSON.stringify anymore"
    for call in ("loadModel(", "unloadModel(", "editWindow(",
                 "resetModelStats(", "setOnDemand("):
        assert re.search(re.escape(call) + r"\$\{jsAttr\(x\.name\)\}", js), \
            f"{call}) must be quoted through jsAttr"


def test_log_dropdown_learns_services_added_after_load():
    """The unit dropdown rebuilds when the service SET changes — the old
    once-guard never learned a unit started after the page load."""
    html, js = _html_and_js()
    assert "sel.options.length===1" not in js, "the once-guard is gone"
    assert "state.logUnitSig" in js, "set signature drives the rebuild"
    assert 'sel.value = (keep===\'\' || names.includes(keep)) ? keep : \'\';' in js, \
        "a rebuild must keep a selection that still exists"


def test_charts_keep_the_ruled_as_is_null_bridge():
    """Spec's UI ruling 2026-12-04 on drawChart bridging null samples: 'sounds
    fine as-is' — an agent must not 'fix' the gap-bridge uninvited. This pin
    keeps the BRIDGE form until Spec rules otherwise."""
    html, js = _html_and_js()
    assert "i?g.lineTo(px,py):g.moveTo(px,py)" in js, \
        "drawChart keeps its null-gap bridge (Spec's ruling)"
    assert "if(v==null){first=true;return;}" not in js, \
        "the gap-break rewrite was reverted per Spec — do not re-add it"


def test_offline_pill_blames_the_right_hop():
    """A failed console fetch must not read 'waitroom door unreachable'
    (Spec's UI bug 4): poll-catch sets consoleOk now, and the door message is
    gated on the console having answered."""
    html, js = _html_and_js()
    assert "state.consoleOk=false" in js and "state.doorOk=false" not in js, \
        "poll-catch must fail consoleOk, never the doorOk flag"
    assert "if (!state.consoleOk) problems.push('console unreachable — door status unknown');" in js
    assert "else if (!state.doorOk) problems.push('waitroom door unreachable');" in js, \
        "the door message is only trusted while the console answers"


def test_queue_strip_cannot_be_squeezed_by_tab_content():
    """Spec 2026-12-04 ('the queue shows weirdly depending on the tab'): the
    strip is a flex item of the column body and the #ops min-height floor
    makes tall tab content squeeze the STRIP — so the strip rule must pin its
    size on both axes: fixed height AND flex:none (no shrink, no grow)."""
    html, js = _html_and_js()
    m = re.search(r"#queue-strip\{([^}]*)\}", html)
    assert m, "the #queue-strip base rule must exist"
    assert "height:72px" in m.group(1), "fixed height (52px card + padding, 2026-12-05 resize)"
    assert "flex:none" in m.group(1), "flex:none — the strip never shrinks (2026-12-04)"


def test_honest_state_words_no_parked_and_loaded_together():
    """Spec 2026-12-05 vocabulary: loading, prefill (was 'processing prompt'),
    generating (was 'working'), loaded (was 'ready'), unloaded (was 'ready'
    small text), disabled (was 'parked'). The old words stay dead."""
    html, js = _html_and_js()
    for word in ("unloading", "loading", "prefill", "generating", "loaded",
                 "unloaded", "disabled", "crashed"):
        assert word in js, f"modelRowStatus must be able to say '{word}'"
    for old in ("badge('parked'", "badge('working'", "badge('processing prompt'",
                "window closed"):
        assert old not in js, f"retired status word is back: {old}"
    assert "badge('idle'" not in js, "the catalog no longer labels a loaded model idle"


def test_model_status_colors_disabled_red_unloaded_yellow():
    """Spec 2026-12-05: disabled = red badge, unloaded = yellow badge, every
    other status keeps the green loaded badge — same highlight style, one
    color per case."""
    _, js = _html_and_js()
    assert "badge('disabled','error')" in js, "disabled wears the red badge"
    assert "badge('crashed','error')" in js, "crashed wears the red badge (issue #8)"
    assert "badge('unloaded','locked')" in js, "unloaded wears the yellow badge"
    for word in ("loading", "prefill", "generating", "loaded", "unloading"):
        assert f"badge('{word}','loaded')" in js, f"'{word}' stays green"


def test_cards_are_the_2026_12_05_compact_size():
    """Spec 2026-12-05: cards shrunk to 320x52 (status span capped at 132px
    — content-sized since 2026-12-09 so long names get the slack — one meta
    line), the strip follows at 72px. Pinned so a stray edit cannot grow them
    back silently."""
    html, _ = _html_and_js()
    box = re.search(r"\.qbox\{([^}]*)\}", html)
    assert box and "width:320px" in box.group(1) and "height:52px" in box.group(1), \
        "cards are 320x52"
    st = re.search(r"\.qbox \.st\{([^}]*)\}", html)
    assert st and "max-width:132px" in st.group(1) and "flex:0 0 132px" not in st.group(1), \
        "status span is content-sized up to 132px (name gets the slack)"
    m = re.search(r"\.qbox \.m\{([^}]*)\}", html)
    assert m and "font-size:10px" in m.group(1) and "max-height:14px" in m.group(1), \
        "the meta line is the single 10px line"


def test_long_model_names_shrink_instead_of_clipping():
    """Spec 2026-12-09: a long model name must SHRINK to fit, not clip —
    fitSmaller drives the card names and the loaded-model tile; the CSS
    ellipsis survives only as the size-floor guard."""
    html, js = _html_and_js()
    assert "function fitSmaller" in js, "the shrink-to-fit helper exists"
    assert "fitSmaller(x.querySelector('.a b')" in js, \
        "queue-card names shrink to fit"
    assert "fitSmaller($('stat-loaded')" in js, \
        "the loaded-model tile shrinks long names to fit"
    assert "text-overflow:ellipsis" in html, \
        "ellipsis stays as the last-resort guard at the size floor"


def test_queue_cards_prefer_the_virtual_name():
    """Spec 2026-12-10: a queued GlAIss request reads GlAIss — the waiting
    card prefers the snapshot's virtual display name and falls back to the
    physical model. The physical name stays the arbiter's routing truth and
    shows once the request is processing."""
    _, js = _html_and_js()
    assert "w.virtual || w.model" in js, \
        "waiting cards show GlAIss, not the physical model it happened to hit"


def test_brand_carries_the_favicon_left_of_the_title():
    """Spec 2026-12-05: the icon sits left of the GLAISS title."""
    html, _ = _html_and_js()
    brand = re.search(r'<div id="brand">(.*?)</div>', html)
    assert brand, "the brand element exists"
    assert brand.group(1).startswith("<img "), \
        "the icon is the first child, left of the title"


def test_proxy_chip_shows_the_door_address():
    """Spec 2026-12-05: a small top-bar chip shows the door's ip:port for
    pointing harnesses at, click copies the base URL. The console itself never
    proxies — the chip always names the door."""
    html, js = _html_and_js()
    assert 'id="proxy-tile"' in html and 'id="proxy-endpoint"' in html
    assert "m.proxy_endpoint" in js, "the chip reads the monitor's proxy_endpoint"
    assert "proxy_endpoint" in js.split("function renderMonitor")[1][:2600], \
        "the chip is filled from the monitor snapshot on every poll"
    assert "clipboard.writeText" in js and "/v1" in js, "click copies the OpenAI base URL"
    assert "stat-proxy" not in html, "the removed door-address tile name stays dead"


def test_held_requests_are_visible_in_the_queue():
    """Spec 2026-12-05: a request the DOOR holds (swap park, engine-down wait)
    must show even when its model is not loaded — before this, only requests
    the door had admitted were visible."""
    html, js = _html_and_js()
    assert "held_requests" in js, "the door's held list feeds the queue strip"
    held_block = js.split("(m?.held_requests||[]).forEach")[1].split("});")[0]
    assert "waiting for a text slot" in held_block and "holding (recent swap)" in held_block, \
        "held cards say WHY they are held"
    assert "waiting <b>" in held_block, "held cards count their wait"
    assert "promptSpan(null, h.prompt_tokens_est)" in held_block, \
        "held cards show the door estimate, like queued cards"


def test_log_follow_forces_the_main_scroller_down():
    """Spec 2026-12-05: with follow on, the newest line must be pinned — the
    old only-if-already-at-bottom gate left him scrolling ~500 lines to the
    newest entry on every page load. Both the log box AND the pane scroller
    behind it get forced down."""
    _, js = _html_and_js()
    assert "box.scrollTop = box.scrollHeight" in js, "the log box is pinned"
    assert "pane.scrollTop = pane.scrollHeight" in js, "the main scroller is pinned too"
    assert "atBottom" not in js, "the already-at-bottom gate is gone"


def test_secondary_stats_render_as_whole_numbers():
    """Spec, 2026-11-24: 'all second stats don't show decimals — round to the
    nearest one'. The shared fmt/bytes helpers must round to integers."""
    html, js = _html_and_js()
    assert re.search(r"const fmt = \(x,suf=''\) => x==null \? '—' : \(Number\.isFinite\(\+x\) \? Math\.round\(\+x\) : x\)\+suf;", js)
    assert "Math.round(n)+' '+u[i]" in js, "byte sizes round to whole units too"


def test_the_tab_bar_wraps_rather_than_hiding_its_actions():
    """"I… after the metrics tab" (Spec, 2026-11-21): the bar scrolled sideways,
    so anything past the last visible tab was unreachable. Content inside
    #ops-tabs must wrap into view instead."""
    html, _ = _html_and_js()
    tabs_css = re.search(r"#ops-tabs\{([^}]*)\}", html).group(1)
    assert "flex-wrap:wrap" in tabs_css
    assert "overflow" not in tabs_css, "no scroll container inside the tab bar"
    actions_css = re.search(r"#ops-actions\{([^}]*)\}", html).group(1)
    assert "flex-wrap:wrap" in actions_css


def test_page_only_calls_routes_the_console_serves():
    """The inverse of the route-surface test: no call site pointing at dead code."""
    from test_single_proxy import console_routes

    _, js = _html_and_js()
    called = set(re.findall(r"(?:fetch|post)\('(/[^']*)'", js))
    called |= {"/ws"} if "WebSocket(`${p}://${location.host}/ws`)" in js else set()
    called = {p.split("?")[0] for p in called}
    unknown = sorted(p for p in called if p not in console_routes())
    assert not unknown, f"page calls routes that do not exist: {unknown}"


def test_power_shown_is_the_smart_plug_measurement():
    """Spec 2026-12-20: the Mac Pro's smart plug in Home Assistant replaced
    the wall estimate ENTIRELY, and the label is `power`, not `wall`. The tile
    and the power chart must both carry the plug reading and NOTHING else —
    no estimate key, no '~' hedge, and no sensor-sum cosmetics smuggled back
    into the power UI."""
    html, js = _html_and_js()
    assert ">power<" in html, "the tile is labelled power"
    assert ">wall<" not in html and "Power at the wall" not in html, \
        "Spec 2026-12-20: the page never says 'wall'"
    assert "wall ~" not in html, "the estimate hedge is gone with the estimate"
    assert "s.wall_w" in js, "the tile shows the plug reading"
    assert "drawChart('power-chart','wall_w'" in js, \
        "the Metrics chart plots the plug reading"
    assert "system_power_ac" not in html and "system_power_ac" not in js, \
        "the retired estimate must not be referenced by the page at all"


def test_model_rows_price_tokens_like_an_api():
    """Spec 2026-12-20: every model row carries cost per million tokens next
    to the speed values, split input / cached input / output like a real AI
    API bill — sourced only from the smart plug's kWh counter."""
    html, js = _html_and_js()
    assert ">Cost/M tok<" in html, "the catalog has a cost column beside Avg speed"
    assert "Avg speed</th><th" in html, "the cost column sits next to the speed column"
    assert "function modelCostText" in js
    block = js.split("function modelCostText")[1].split("window.resetModelStats")[0]
    assert "in <b>" in block and "cch <b>" in block and "out <b>" in block, \
        "the cell bills input, cached input and output separately"
    assert "cost_input_per_m" in block and "cost_cached_per_m" in block \
        and "cost_output_per_m" in block
    assert "smart plug" in block.lower(), "the tooltip says where the energy came from"
    row = js.split("function renderModels")[1].split("function renderServices")[0]
    assert "modelCostText(x)" in row and 'id="cst-${i}"' in row, \
        "every rendered row emits its cost cell"
    upd = js.split("function updateSpeedCells")[1].split("\nfunction ")[0]
    assert "cst-" in upd, "live cost cells refresh in place like the speed cells"


def test_live_progress_extrapolates_at_10_hz():
    """Spec 2026-11-26: prefill % and generated tokens must move ~10 Hz, not
    once per poll. The page anchors every snapshot and extrapolates between
    anchors — honestly: prefill caps at 99 while the engine still says
    'reading', tokens cap at max_tokens, extrapolation freezes 2.5 s after the
    last anchor, and a re-render of the SAME snapshot never snaps the display
    backwards."""
    _, js = _html_and_js()
    assert "function anchorLive" in js and "function liveStatus" in js
    assert "anchorLive(s);" in js.split("function renderMonitor")[1][:400], \
        "every snapshot (poll or WS push) re-anchors the extrapolator"
    assert "setInterval(tickLive, 100)" in js, "10 Hz patch ticker"
    assert "Math.min(2.5," in js, "extrapolation freezes when samples stop"
    assert "Math.min(99," in js, "reading never claims 100% before the flip"
    assert "Math.min(g, Math.round(a.mx))" in js, "tokens cap at max_tokens"
    assert "prev.rd === rd" in js, "same-snapshot re-render keeps the old anchor"
    assert "a.rateRead * dt" in js and "a.rateGen * dt" in js, \
        "both progress kinds extrapolate from a learned rate"


def test_prefill_percent_seeds_from_average_prefill_rate():
    """Spec 2026-12-15 (issue #6): a fresh reading phase must not start from
    zero — the extrapolator seeds rateRead with the loaded model's own
    avg_prefill_tps so the percent climbs from the first tick through Strata's
    cold read-block. Measured boundaries still pull the seed toward reality,
    and a model with NO history stays conservative (no seeded percent)."""
    _, js = _html_and_js()
    extrap = js.split("function anchorLive")[1].split("function liveStatus")[0]
    assert "avg_prefill_tps" in extrap, \
        "the reading rate must be seeded from the model's average prefill t/s"
    assert "prev.rateRead : _avgPre" in extrap, \
        "same-phase anchors keep the learned rate; only a fresh phase re-seeds"
    assert "Number.isFinite(+_avgRow.avg_prefill_tps)" in extrap, \
        "null/NaN history must seed 0, never fabricate a rate"
    # The honesty rails that bound the guess stay pinned (11-26 contract):
    assert "Math.min(99," in js and "Math.min(2.5," in js


def test_fresh_mid_generation_anchor_adopts_engine_rate_immediately():
    """First snapshot that shows 'generating' already carries tok_s — adopting
    it at once avoids one whole poll cycle of a frozen counter (Spec 2026-11-26
    probe found this: the very first anchor sat at rate 0). Crucially the rates
    are PER-PHASE: a reading→generating flip has a prev anchor too, and the old
    phase's rate must not carry over — the probe caught exactly that variant."""
    _, js = _html_and_js()
    assert "prev && prev.phase === phase ? prev.rateGen" in js, \
        "phase flip drops the old rate instead of inheriting it"
    assert "phase === 'generating' && tps > 0" in js, "engine tok_s adopted on first sight"


def test_load_button_carries_the_last_observed_load_time():
    """Spec 2026-12-02: most recent observed load time next to the load button."""
    html = STATIC.read_text()
    assert "function loadTimeText" in html, \
        "the chip reads last_load_seconds off the model row the monitor attaches"
    assert '${loadTimeText(x)}<button class="mini"' in html, \
        "the chip sits immediately left of the Load button in modelActions"
    assert "last load " in html


def test_load_unload_fire_without_confirmation_dialogs():
    """Spec 2026-12-05: Load/Unload clicks act immediately — no pre-action confirm()
    dialogs. The surviving confirm is the FAILURE-path emergency force-retry prompt,
    which asks about an exceptional escalation, not about the action itself."""
    html, js = _html_and_js()
    assert "if(!confirm(`Load" not in js and "if(!confirm(`Unload" not in js, \
        "load/unload must not gate on a confirmation popup"
    assert "window.loadModel=async name=>{ try{" in js
    assert "Retry as a force/break-lock emergency action" in js, \
        "the emergency force-retry prompt (error path only) stays"


def test_no_native_modal_dialogs():
    """2026-12-16 (Hermes plugin): the page is embedded in a SANDBOXED iframe
    where native modals are suppressed silently — reset, the window editor and
    the force-retry died without a word there. The #dialog overlay behind
    dlgAlert/dlgConfirm/dlgPrompt is the only dialog style. (The page's own
    comments must avoid the `alert(`/`confirm(`/`prompt(` spellings too —
    substring scan, like every pin here.)"""
    html, js = _html_and_js()
    assert 'id="dialog"' in html and 'id="dialog-text"' in html \
        and 'id="dialog-input"' in html, "the overlay and its parts live in the page"
    assert "#dialog{" in html and "#dialog.show{" in html, \
        "the overlay must be hidden by default and shown via .show"
    for native in ("alert(", "confirm(", "prompt("):
        assert native not in js, f"native {native} is back — dead in a sandboxed frame"
    for helper in ("dlgAlert", "dlgConfirm", "dlgPrompt"):
        assert f"const {helper}" in js, f"{helper} must stay the page's dialog door"


def test_post_avoids_the_cors_preflight():
    """2026-12-17 (Hermes plugin, through the tunnel): Cloudflare Access
    never sees a preflight OPTIONS carrying cookies — the fetch spec sends
    none on preflights — so any credentialed POST using a non-simple media
    type dies at the edge and the buttons do nothing inside the sandboxed
    frame, while the same page works in a browser tab (same-origin, no CORS).
    `post()` must stay on the simple `text/plain` media type; Starlette's
    Request.json() parses the body regardless of media type."""
    html, js = _html_and_js()
    assert "text/plain;charset=UTF-8" in js, \
        "post() must send a simple media type so no preflight is triggered"
    assert "application/json" not in js, \
        "a JSON media type re-introduces the preflight that Access bounces"


def test_log_rows_carry_a_real_service_or_no_label():
    """Issue #7 (2026-12-18, Spec): the Logs tab labeled every line 'unknown'
    (the collector read a journal field that journalctl never emits) and showed
    the sudo user field. Rows now name the real service or ship an empty
    label — the word 'unknown' as a placeholder is banned from the renderer,
    and the backend module must read _SYSTEMD_UNIT (the field that exists)."""
    html, js = _html_and_js()
    log_row = js[js.index("d.logs.map("):js.index("d.logs.map(") + 600]
    assert "(x.unit||[]).join(',')" in log_row, \
        "the unit column renders exactly what the ring labeled"
    assert "unknown" not in log_row, \
        "'unknown' placeholder is back — rows ship an empty label instead"
    journal = (STATIC.parent.parent / "journal.py").read_text()
    assert "_SYSTEMD_UNIT" in journal, \
        "journalctl -o json names the unit _SYSTEMD_UNIT; reading UNIT alone " \
        "silently labels everything unknown (live-journal confirmed 2026-12-18)"
    assert '"graffunder"' not in journal


def test_requests_tab_replaces_queue_strip():
    """Issue #18 (2026-12-25): the horizontal card queue is replaced by a
    Requests tab with a table. The tab button, table, and render function
    must all exist; the old queue-strip is hidden (display:none) but its
    elements stay in the DOM so the existing render loop doesn't break."""
    html, js = _html_and_js()
    # Tab button exists
    assert 'data-tab="requests"' in html, "Requests tab button missing"
    assert 'id="request-count"' in html, "request-count badge missing"
    # Table pane exists
    assert 'id="pane-requests"' in html, "Requests tab pane missing"
    assert 'id="requests-table"' in html, "requests-table element missing"
    assert 'id="requests-body"' in html, "requests-body tbody missing"
    assert 'id="requests-empty"' in html, "requests-empty message missing"
    # Render function exists
    assert "function renderRequestsTable" in js, "renderRequestsTable function missing"
    # Called from renderMonitor
    assert "renderRequestsTable(m)" in js, "renderRequestsTable not called from renderMonitor"
    # Queue-strip is hidden but elements remain
    assert 'id="queue-strip" style="display:none"' in html, \
        "queue-strip must be hidden (display:none) but keep its elements"
    assert 'id="queue-boxes"' in html, "queue-boxes element must remain for the old render loop"
