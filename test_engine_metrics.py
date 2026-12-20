"""Engine token-speed collector tests."""

from __future__ import annotations

from glaiss_app import collectors as C
from glaiss_app.monitor import History
from urllib.parse import urlparse

ENGINE_FIXTURE = {
    "live": {"state": "decoding", "phase": "generating", "prompt_tokens": 51081,
             "generated": 120, "tok_s": 64.2, "queued": 4, "running": 1},
    "requests": [
        {"time": 1, "prompt_total": 81709, "prompt_read": 200, "prompt_ms": 5000.0,
         "decode_ms": 4000.0, "decode_tok_s": 66.7, "hit_rate": 0.789},
        {"time": 2, "prompt_total": 171122, "prompt_read": 196, "prompt_ms": 5353.1,
         "decode_ms": 3623.5, "decode_tok_s": 67.1, "hit_rate": 0.773},
    ],
    "history": {"tok_s": [61.9, 0.0, 72.0]},
    "totals": {"requests": 250, "prompt_tokens": 25359010, "prompt_ms": 1856541.6},
}


def test_parse_engine_metrics_prefers_live_then_last_request():
    out = C.parse_engine_metrics(ENGINE_FIXTURE)
    assert out["ok"] is True
    # An actively generating engine reports tok_s; that live rate beats the
    # finished request's average (the fixture's live tok_s is 64.2). Speeds are
    # whole t/s — Spec: secondary stats never show decimals.
    assert out["decode_tps"] == 64
    # prefill must use prompt_read (recomputed tokens), not prompt_total (KV-reused)
    assert out["prefill_tps"] == round(196 / 5.3531)
    assert out["cache_hit_rate"] == 0.773
    assert out["phase"] == "generating"
    assert out["live_running"] == 1 and out["live_queued"] == 4, \
        "engine slot/queue counts pass through — the console splits cards and " \
        "top-bar tiles with them (Spec 2026-11-25: 1 generating / 4 waiting)"
    assert out["live_tok_s"] == 64.2, \
        "instant decode rate passes through — the page extrapolates 10 Hz " \
        "token ticks from it between samples (Spec 2026-11-26)"
    assert out["requests"] == 2
    assert out["lifetime_requests"] == 250

    # Idle engine: no live tok_s, so the last finished request's rate is used.
    idle = {**ENGINE_FIXTURE, "live": {"state": "idle"}}
    assert C.parse_engine_metrics(idle)["decode_tps"] == 67


def test_parse_engine_metrics_falls_back_to_history_tail():
    fixture = {"history": {"tok_s": [10.0, 0.0, 45.5, 0.0]}, "live": {}}
    out = C.parse_engine_metrics(fixture)
    assert out["decode_tps"] == round(45.5)
    assert out["prefill_tps"] is None


def test_parse_engine_metrics_handles_missing_payload():
    for bad in (None, "text", {}):
        out = C.parse_engine_metrics(bad)
        assert out["ok"] is False
        assert out["decode_tps"] is None


def test_history_records_engine_speed_only():
    """The console is not in the request path, so history has no proxy fallback."""
    hist = History(maxlen=10)
    hist.add({
        "time": 1.0,
        "system": {"decode_tps": 67.1, "prefill_tps": 36.6, "token_speed_source": "engine/metrics"},
    })
    hist.add({"time": 2.0, "system": {"decode_tps": None, "prefill_tps": None}})
    samples = hist.samples
    assert samples[0]["decode_tps"] == 67.1 and samples[0]["prefill_tps"] == 36.6
    assert samples[0]["token_speed_source"] == "engine/metrics"
    assert samples[1]["decode_tps"] is None and "traffic" not in samples[1]


# ── GLM (glm-fast / project-maya) schema ────────────────────────────────────
# Captured live from :8089/metrics. GLM publishes the same truth under other
# names: `active` instead of `running`, `prompt_tokens` + `prompt_reused`
# instead of `prompt_total` + `prompt_read`, and per-request `prompt_tokens` +
# `reused`. The cards must carry identical measured `length x/y` info for every
# model (Spec 2026-12-04) — so the parser folds GLM into the strata vocabulary.
GLM_READING = {
    "live": {"state": "reading", "phase": "reading the prompt",
             "prompt_tokens": 101065, "prompt_read": None, "prompt_total": None,
             "prompt_reused": None, "generated": 0, "max_tokens": 32768,
             "active": 1, "writing": 0, "queued": 0, "tok_s": None,
             "prefill_tok_s_mean": 2110.0},
    "requests": [], "totals": {"requests": 22, "prompt_tokens": 2664849},
}
GLM_GENERATING = {
    "live": {"state": "generating", "phase": "thinking",
             "prompt_tokens": 101219, "prompt_read": None, "prompt_total": None,
             "prompt_reused": 101064, "generated": 44, "max_tokens": 32768,
             "active": 1, "writing": 1, "queued": 0, "tok_s": 16.0},
    "requests": [{"time": 9.0, "prompt_tokens": 101219, "reused": 101064,
                  "prompt_ms": 4500.0, "decode_ms": 3000.0,
                  "decode_tok_s": 61.3, "prefill_tok_s": 34.4, "hit_rate": 0.998}],
    "totals": {"requests": 23, "prompt_tokens": 2766068},
}


def test_glm_metrics_fold_gives_cards_the_same_info_as_strata():
    reading = C.parse_engine_metrics(GLM_READING)
    assert reading["ok"] is True
    assert reading["live_prompt_total"] == 101065, \
        "GLM prompt_tokens IS the prompt total — the card shows the measured " \
        "total from the first sample instead of a rough estimate forever"
    assert reading["live_prompt_read"] is None, \
        "no reuse number exists yet mid-read — show total only, never a guess"
    assert reading["live_running"] == 1, \
        "GLM `active` is the serving-slot count (strata `running`) — engineSplit " \
        "must get it or the active card is a guess"
    assert reading["prefill_tps"] == 2110, \
        "GLM has no instantaneous prefill rate; its windowed mean is honest"

    gen = C.parse_engine_metrics(GLM_GENERATING)
    assert gen["live_prompt_read"] == 155, \
        "recompute = prompt_tokens - prompt_reused once the engine reveals reuse"
    assert gen["live_prompt_total"] == 101219
    assert gen["decode_tps"] == 16
    assert gen["prefill_tps"] == round(155 / 4.5), \
        "per-request prompt_tokens substitutes for prompt_total in the DS4-style " \
        "reused derivation already used for DeepSeek"
    assert gen["cache_hit_rate"] == 0.998

    # Strata's own names must never be overwritten by the fold.
    strata = {"live": {"state": "reading", "prompt_total": 5000,
                       "prompt_read": 1200, "prompt_tokens": 5000, "running": 2}}
    out = C.parse_engine_metrics(strata)
    assert out["live_prompt_read"] == 1200 and out["live_running"] == 2


# ---- mainline llama.cpp (llama-q4): /slots normalization ------------------
# Real field names from ~/llama-q4 tools/server/server-context.cpp slot.to_json.

def _q4_slot(processed, total, decoded, cached=0, slot_id=0, task_id=10):
    return [{"id": slot_id, "n_ctx": 262144, "speculative": True,
             "is_processing": True, "id_task": task_id,
             "n_prompt_tokens": total, "n_prompt_tokens_processed": processed,
             "n_prompt_tokens_cache": cached, "params": {},
             "next_token": [{"has_next_token": decoded > 0, "has_new_line": False,
                             "n_remain": 8000, "n_decoded": decoded}]}]


def test_llama_slots_read_like_strata_cards():
    p1 = _q4_slot(8000, 40000, 0, cached=30000)
    out1, prev, _ = C.parse_slots_metrics(p1, {}, 100.0)
    assert out1["ok"] is True and out1["phase"] == "reading"
    assert out1["live_prompt_total"] == 40000 and out1["live_prompt_read"] == 8000
    assert out1["cache_hit_rate"] == 0.75, \
        "n_prompt_tokens_cache/n_prompt_tokens is the same KV-reuse truth " \
        "strata's hit_rate feeds the card"
    assert out1["prefill_tps"] is None, "first sample has no delta — no rate yet"

    out2, prev2, _ = C.parse_slots_metrics(_q4_slot(13000, 40000, 0, 30000), prev, 102.5)
    assert out2["prefill_tps"] == 2000, "5000 recomputed tokens / 2.5 s"

    gen, prev3, _ = C.parse_slots_metrics(_q4_slot(40000, 40000, 40, 39000), prev2, 105.0)
    assert gen["phase"] == "generating" and gen["decode_tps"] == 16
    assert gen["live_generated"] == 40 and gen["live_tok_s"] == 16.0

    idle_payload = [{"id": 0, "is_processing": False, "n_ctx": 262144}]
    idle, prev4, _ = C.parse_slots_metrics(idle_payload, prev3, 107.5)
    assert idle["phase"] == "idle" and idle["live_running"] == 0
    assert prev4 == {}


def test_llama_slots_prefer_the_reading_slot():
    payload = (_q4_slot(40000, 40000, 12, slot_id=0) + _q4_slot(900, 5000, 0, slot_id=1))
    out, _, _ = C.parse_slots_metrics(payload, {}, 50.0)
    assert out["live_running"] == 2
    assert out["phase"] == "reading" and out["live_prompt_total"] == 5000, \
        "with --parallel >1 the slot still reading its prompt is the honest " \
        "progress source for the active card"


def test_llama_slots_totals_fold_into_lifetime_averages(tmp_path):
    """Mainline engines earn the same all-time averages: /slots deltas
    synthesize strata-schema totals and fold_engine_totals accumulates them."""
    from glaiss_app import model_state as MS
    stats = tmp_path / "token-stats.json"
    # One task: reading (2 polls) -> generating (2 polls) -> idle finalization
    out1, prev, cum = C.parse_slots_metrics(_q4_slot(8000, 40000, 0, cached=30000), {}, 100.0)
    t0 = out1["totals"]
    assert t0["requests"] == 0 and t0["since"] == 100.0
    assert t0["prompt_tokens"] == 38000 and t0["reused"] == 30000, \
        "in-flight partial: processed+cached, capped at the task total"
    out2, prev, cum = C.parse_slots_metrics(_q4_slot(24000, 40000, 0, cached=30000), prev, 102.0, cum)
    assert out2["phase"] == "reading"
    out3, prev, cum = C.parse_slots_metrics(_q4_slot(40000, 40000, 0, cached=30000), prev, 104.0, cum)
    assert out3["phase"] == "generating"
    out4, prev, cum = C.parse_slots_metrics(_q4_slot(40000, 40000, 20, cached=30000), prev, 106.0, cum)
    idle = [{"id": 0, "is_processing": False, "n_ctx": 262144}]
    out5, _prev, cum = C.parse_slots_metrics(idle, prev, 108.0, cum)
    t = out5["totals"]
    assert out5["phase"] == "idle"
    assert t["requests"] == 1
    assert t["prompt_tokens"] == 40000 and t["reused"] == 30000
    assert t["output_tokens"] == 20
    # Poll-granularity time: reading 100->102 (2 s); the 102->104 and 104->106
    # intervals attribute to generating (phase flips at 104).
    assert t["prompt_ms"] == 2000.0 and t["decode_ms"] == 4000.0

    MS.fold_engine_totals("Qwen 4.0 35B A3B Q4", t, path=stats)
    row = MS.read_token_stats(path=stats)["Qwen 4.0 35B A3B Q4"]
    assert row["avg_decode_tps"] == 5.0      # 20 tokens / 4.0 s
    assert row["avg_prefill_tps"] == 5000.0  # (40000-30000) recomputed / 2.0 s
    assert row["requests"] == 1


def test_llama_slots_cached_prompt_phase_and_decode_time():
    """A KV-cached prompt never lets n_prompt_tokens_processed reach the total
    (only recomputed tokens count), so the phase must flip on decoded>0 —
    otherwise generation time is misattributed to reading (q4's first live
    task: 189261/189922 cached, decode_ms stayed 0)."""
    out1, prev, cum = C.parse_slots_metrics(
        _q4_slot(661, 189922, 0, cached=189261), {}, 100.0)
    assert out1["phase"] == "reading"
    out2, prev, cum = C.parse_slots_metrics(
        _q4_slot(661, 189922, 300, cached=189261), prev, 103.0, cum)
    assert out2["phase"] == "generating", \
        "decoded>0 flips the phase even though processed < total (KV cache)"
    assert out2["decode_tps"] == 100, "300 tokens / 3.0 s"
    out3, prev, cum = C.parse_slots_metrics(
        _q4_slot(661, 189922, 600, cached=189261), prev, 106.0, cum)
    assert out3["decode_tps"] == 100
    idle = [{"id": 0, "is_processing": False}]
    out4, _prev, cum = C.parse_slots_metrics(idle, prev, 108.0, cum)
    t = out4["totals"]
    assert t["decode_ms"] == 6000.0, "3.0 + 3.0 s attributed to generating"
    assert t["output_tokens"] == 600
    assert t["prompt_tokens"] == 189922 and t["reused"] == 189261


def test_llama_slots_totals_monotonic_across_task_switch():
    """A new task finalizes the old one inside the poll; every counter stays
    non-decreasing (fold_engine_totals rejects a run that goes backwards)."""
    out1, prev, cum = C.parse_slots_metrics(_q4_slot(20000, 40000, 0, cached=10000), {}, 100.0)
    out2, prev, cum = C.parse_slots_metrics(_q4_slot(40000, 40000, 50, 10000), prev, 102.0, cum)
    t1 = out2["totals"]
    # Task 11 starts within the same poll gap (no idle sighting): finalize 10,
    # init 11.
    out3, prev, cum = C.parse_slots_metrics(_q4_slot(500, 5000, 0, cached=0, task_id=11), prev, 104.0, cum)
    t2 = out3["totals"]
    assert t2["requests"] == 1, "task 10 finalized, task 11 in flight"
    # Idle finalizes task 11.
    out4, _prev, cum = C.parse_slots_metrics([{"id": 0, "is_processing": False}], prev, 106.0, cum)
    t3 = out4["totals"]
    assert t3["requests"] == 2
    assert t3["prompt_tokens"] == 45000 and t3["output_tokens"] == 50
    keys = ("requests", "prompt_tokens", "reused", "output_tokens", "prompt_ms", "decode_ms")
    for before, after in ((t1, t2), (t2, t3)):
        for k in keys:
            assert after[k] >= before[k], f"{k} went backwards: {before[k]} -> {after[k]}"


def test_note_unit_load_phase_measures_activating_to_active():
    ph = {}
    assert C.note_unit_load_phase(ph, "llama-q4", "inactive", "dead", 0) is None
    assert C.note_unit_load_phase(ph, "llama-q4", "activating", "start-pre", 10) is None
    assert C.note_unit_load_phase(ph, "llama-q4", "activating", "start", 12) is None
    dur = C.note_unit_load_phase(ph, "llama-q4", "active", "running", 130)
    assert dur == 120.0, "t0 stays at the FIRST activating sighting"
    assert C.note_unit_load_phase(ph, "llama-q4", "active", "running", 200) is None, \
        "a model staying resident never re-reports a load"
    assert C.note_unit_load_phase(ph, "llama-q4", "inactive", "dead", 300) is None


def test_note_unit_load_phase_clock_closes_on_first_prompt():
    """Issues #1/#5 (Spec: "time from load button clicked to starting prompt
    processing"): engine READY ends the BOOT phase but the load clock stays
    open until the engine is first seen working on a prompt
    (complete_load_on_prompt). A ready-but-idle engine records nothing; a
    load that never gets traffic keeps its clock open for its first request.
    Legacy callers (ready_now=None) keep the old activating->active end."""
    assert C.note_unit_load_phase({}, "u", "activating", "start", 10) is None
    ph = {}
    assert C.note_unit_load_phase(ph, "u", "activating", "start", 10, ready_now=False) is None
    assert C.note_unit_load_phase(ph, "u", "active", "running", 60, ready_now=False) is None, \
        "unit active but the engine is not READY yet: keep waiting"
    assert C.note_unit_load_phase(ph, "u", "active", "running", 65, ready_now=True) is None, \
        "engine READY ends the boot but must NOT close the clock"
    assert ph["u"]["phase"] == "ready" and ph["u"]["t0"] == 10, \
        "the boot timer must survive into the ready phase (t0 unchanged)"
    assert C.complete_load_on_prompt(ph, "u", False, 70) is None, \
        "a ready, idle engine is not prompt processing yet"
    dur = C.complete_load_on_prompt(ph, "u", True, 80)
    assert dur == 70.0, "clock runs from the FIRST activating sighting to the first prompt"
    assert C.complete_load_on_prompt(ph, "u", True, 90) is None, \
        "a resident model never re-reports a load"


def test_proxy_endpoint_names_the_door():
    """2026-12-05: the console chip shows the DOOR's ip:port (single-proxy
    rule) — LAN ip + the waitroom URL's port, never the console's own."""
    import glaiss_app.collectors as C2
    from glaiss_app.monitor import Monitor

    class _Mon:
        proxy_endpoint = Monitor.proxy_endpoint

    orig = C2.lan_ip
    C2.lan_ip = lambda: "10.0.0.5"
    try:
        got = _Mon().proxy_endpoint()
    finally:
        C2.lan_ip = orig
    assert got == f"10.0.0.5:{urlparse(C2.WAITROOM_URL).port or 8080}", got
    assert got.endswith(":8080"), "the chip always names the door's port"


def test_load_times_roundtrip(tmp_path):
    from glaiss_app import model_state as MS
    p = tmp_path / "model-load-times.json"
    assert MS.read_load_times(path=p) == {}
    MS.record_load_time("xolotl-dsv41", 61.24, 123.0, path=p)
    MS.record_load_time("llama-q4", 9.9, 130.0, path=p)
    got = MS.read_load_times(path=p)
    assert got["xolotl-dsv41"]["seconds"] == 61.2 and got["xolotl-dsv41"]["at"] == 123.0
    MS.record_load_time("xolotl-dsv41", 55.0, 400.0, path=p)
    assert MS.read_load_times(path=p)["xolotl-dsv41"]["seconds"] == 55.0, \
        "the most recent observed load replaces the previous one"


# ---- NInfer (ninfer-qwen4): Prometheus-text /metrics ------------------------
# Real series names + values captured from the live engine on 2026-12-16 (mpu,
# Qwen 4 UD-Q4_K_M): the llamacpp: family carries the fold's counters (each
# verified against the engine's own rate gauges to the decimal), ninfer:
# carries the cache-hit share and the run's uptime.

def _ninfer(processed=0, reused=0, predicted=0, decode_s=0.0, prompt_s=0.0,
            requests=0, processing=0, deferred=0, uptime=100.0,
            gauge_decode=None):
    lines = [
        "# HELP llamacpp:prompt_tokens_total Prompt tokens evaluated by prefill.",
        "# TYPE llamacpp:prompt_tokens_total counter",
        f"llamacpp:prompt_tokens_total {processed}",
        f"llamacpp:prompt_seconds_total {prompt_s}",
        f"llamacpp:tokens_predicted_total {predicted}",
        f"llamacpp:tokens_predicted_seconds_total {decode_s}",
        f"llamacpp:requests_processing {processing}",
        f"llamacpp:requests_deferred {deferred}",
        f"ninfer:requests_total {requests}",
        f"ninfer:reused_prompt_tokens_total {reused}",
        f"ninfer:uptime_seconds {uptime}",
    ]
    if gauge_decode is not None:
        lines.append(f"llamacpp:predicted_tokens_seconds {gauge_decode}")
    return "\n".join(lines) + "\n"


def test_ninfer_totals_map_the_fold_counters():
    """The fold's prompt_read must stay the RECOMPUTED count: NInfer's
    prompt_tokens_total excludes reused tokens, so totals carry processed +
    reused and let fold_engine_totals subtract the pair back."""
    text = _ninfer(processed=171760, reused=1329111, predicted=32957,
                   decode_s=204.129, prompt_s=26.14, requests=19,
                   processing=0, uptime=340.2)
    out, st = C.parse_ninfer_metrics(text, {}, 1000.0)
    t = out["totals"]
    assert out["ok"] is True and out["error"] is None
    assert t["requests"] == 19
    assert t["prompt_tokens"] == 171760 + 1329111
    assert t["reused"] == 1329111
    assert t["output_tokens"] == 32957
    assert abs(t["prompt_ms"] - 26140.0) < 1e-6
    assert abs(t["decode_ms"] - 204129.0) < 1e-6
    assert t["since"] == int(1000.0 - 340.2), "floored process start identifies the run"
    assert st["start"] == t["since"]


def test_ninfer_live_rates_are_window_deltas():
    """The engine's gauges are LIFETIME averages; the honest "now" rates are
    deltas between polls — the same discipline as the mainline /slots path."""
    text1 = _ninfer(processed=1000, reused=500, predicted=100, decode_s=1.0,
                    prompt_s=0.5, requests=3, processing=1, uptime=100.0,
                    gauge_decode=161.5)
    out1, st1 = C.parse_ninfer_metrics(text1, {}, 200.0)
    assert out1["prefill_tps"] is None
    assert out1["decode_tps"] == 162, "first sample has no delta; the engine's own gauge is the fallback"
    assert out1["phase"] == "reading", "a request that just became busy reads first — no per-request movement yet"
    assert out1["live_running"] == 1

    # decode-only window: +310 predicted tokens over 2.5 s of decode time
    text2 = _ninfer(processed=1000, reused=500, predicted=410, decode_s=3.5,
                    prompt_s=0.5, requests=3, processing=1, uptime=101.5)
    out2, st2 = C.parse_ninfer_metrics(text2, st1, 201.5)
    assert out2["decode_tps"] == 124 and out2["prefill_tps"] is None
    assert out2["phase"] == "generating"

    # prefill-only window: 4000 recomputed tokens over 1.0 s of prefill time
    text3 = _ninfer(processed=5000, reused=500, predicted=410, decode_s=3.5,
                    prompt_s=1.5, requests=3, processing=1, uptime=102.5)
    out3, st3 = C.parse_ninfer_metrics(text3, st2, 202.5)
    assert out3["prefill_tps"] == 4000 and out3["decode_tps"] is None
    assert out3["phase"] == "reading"

    # idle: nothing moves, nothing in flight
    text4 = _ninfer(processed=5000, reused=500, predicted=410, decode_s=3.5,
                    prompt_s=1.5, requests=4, processing=0, uptime=104.0)
    out4, st4 = C.parse_ninfer_metrics(text4, st3, 204.0)
    assert out4["phase"] == "idle" and out4["decode_tps"] is None
    assert out4["totals"]["requests"] == 4
    assert st4["start"] == st1["start"], "same engine run keeps its stamp"


def test_ninfer_engine_restart_rebaselines():
    """uptime going backwards means a new engine process: fresh `since`,
    deltas dropped, whole lifetime re-baselined (the fold then treats the
    new run as first seen)."""
    text1 = _ninfer(processed=900, reused=10, predicted=90, decode_s=9.0,
                    prompt_s=1.0, requests=9, processing=1, uptime=500.0)
    _, st1 = C.parse_ninfer_metrics(text1, {}, 600.0)
    text2 = _ninfer(processed=900, reused=10, predicted=90, decode_s=9.0,
                    prompt_s=1.0, requests=9, processing=1, uptime=500.0)
    out2, st2 = C.parse_ninfer_metrics(text2, st1, 602.0)
    assert out2["totals"]["since"] == st1["start"], "same run keeps its stamp"
    text3 = _ninfer(processed=5, reused=0, predicted=1, decode_s=0.1,
                    prompt_s=0.0, requests=0, processing=1, uptime=3.0)
    out3, st3 = C.parse_ninfer_metrics(text3, st2, 605.0)
    assert out3["totals"]["since"] == int(605.0 - 3.0), "fresh process, fresh stamp"
    assert out3["decode_tps"] is None, "no deltas against a new run"


def test_ninfer_missing_series_is_an_error_not_a_zero():
    out, _ = C.parse_ninfer_metrics("# nothing here\n", {}, 10.0)
    assert out["ok"] is False and "missing series" in out["error"]


def test_ninfer_totals_fold_into_lifetime_averages(tmp_path):
    """Same all-time averages as every other engine: the Models-tab average
    cell fills from these totals (Spec 2026-12-16: show the speed)."""
    from glaiss_app import model_state as MS
    stats = tmp_path / "token-stats.json"
    out1, st1 = C.parse_ninfer_metrics(
        _ninfer(processed=8000, reused=30000, predicted=0, decode_s=0.0,
                prompt_s=2.0, requests=1, processing=1, uptime=100.0), {}, 100.0)
    out2, st2 = C.parse_ninfer_metrics(
        _ninfer(processed=8000, reused=30000, predicted=20, decode_s=4.0,
                prompt_s=2.0, requests=1, processing=1, uptime=104.0), st1, 104.0)
    MS.fold_engine_totals("Qwen 4.0 35B A3B", out2["totals"],
                          {"decode_tps": out2["decode_tps"],
                           "prefill_tps": out2["prefill_tps"]}, path=stats)
    row = MS.read_token_stats(path=stats)["Qwen 4.0 35B A3B"]
    assert row["avg_decode_tps"] == 5.0        # 20 tokens / 4.0 s
    assert row["avg_prefill_tps"] == 4000.0    # 8000 recomputed / 2.0 s
    assert row["requests"] == 1


def _ninfer_slots(busy=False, total=0, cache=0):
    """The /slots shape NInfer serves (probe-verified 2026-12-16): while busy,
    n_prompt_tokens is the in-flight request's TOTAL prompt length and
    n_prompt_tokens_cache its cached share."""
    return [{"id": 0, "is_processing": busy, "n_ctx": 262144,
             "n_prompt_tokens": total, "n_prompt_tokens_cache": cache,
             "retained": not busy, "speculative": True}]


def test_ninfer_live_fields_track_the_in_flight_request():
    """The card's gen count and prefill % need per-request truth, and NInfer
    exposes none directly: /slots names the in-flight prompt's TOTAL while
    busy, and the /metrics counters delta exactly per request. The parser
    tracks the boundary itself (Spec 2026-12-16: the cards showed neither)."""
    # idle: nothing tracked, nothing live
    t_idle = _ninfer(processed=1000, reused=500, predicted=100, decode_s=10.0,
                     prompt_s=5.0, requests=7, processing=0, uptime=100.0)
    out0, st0 = C.parse_ninfer_metrics(t_idle, {}, 100.0, slots=_ninfer_slots(False))
    assert out0["phase"] == "idle" and out0["live_generated"] is None
    # the request starts: /slots names its total (33,027); nothing moved yet
    t_start = _ninfer(processed=1000, reused=500, predicted=100, decode_s=10.0,
                      prompt_s=5.0, requests=7, processing=1, uptime=101.0)
    out1, st1 = C.parse_ninfer_metrics(t_start, st0, 101.0,
                                       slots=_ninfer_slots(True, 33027, 33021))
    assert out1["phase"] == "reading"
    assert out1["live_prompt_total"] == 33027
    assert out1["live_prompt_read"] == 0 and out1["live_generated"] == 0
    # mid-generation: 3,000 recomputed and 120 generated since it started
    t_gen = _ninfer(processed=4000, reused=500, predicted=220, decode_s=10.6,
                    prompt_s=5.4, requests=7, processing=1, uptime=101.6)
    out2, st2 = C.parse_ninfer_metrics(t_gen, st1, 101.6,
                                       slots=_ninfer_slots(True, 33027, 33021))
    assert out2["phase"] == "generating", "decode window (0.6 s) outruns prefill (0.4 s)"
    assert out2["live_generated"] == 120
    assert out2["live_prompt_read"] == 3000
    assert out2["live_tok_s"] == 200.0, "120 tokens / 0.6 s — the card's rateGen anchor"
    # it completes: the per-request numbers become the card's last-measured ones
    t_done = _ninfer(processed=4000, reused=500, predicted=220, decode_s=10.6,
                     prompt_s=5.4, requests=8, processing=0, uptime=102.0)
    out3, st3 = C.parse_ninfer_metrics(t_done, st2, 102.0, slots=_ninfer_slots(False))
    assert out3["phase"] == "idle" and out3["live_generated"] is None
    assert out3["prompt_total"] == 3000 and out3["prompt_read"] == 3000
    assert out3["generated"] == 120 and out3["cache_hit_rate"] == 0.0
    assert out3["reused_tokens"] == 0


def test_ninfer_warm_request_reads_honest_low_percent():
    """A fully cached prompt recomputes almost nothing: rd stays ~0 against a
    large total — the card's prefill % tells the truth instead of inflating."""
    t0 = _ninfer(processed=0, reused=0, predicted=0, decode_s=0.0, prompt_s=0.0,
                 requests=1, processing=1, uptime=50.0)
    _, st0 = C.parse_ninfer_metrics(t0, {}, 50.0, slots=_ninfer_slots(True, 33027, 33021))
    t1 = _ninfer(processed=6, reused=33021, predicted=20, decode_s=0.1, prompt_s=0.0,
                 requests=1, processing=1, uptime=50.2)
    out, _ = C.parse_ninfer_metrics(t1, st0, 50.2, slots=_ninfer_slots(True, 33027, 33021))
    assert out["live_prompt_read"] == 6 and out["live_prompt_total"] == 33027
    assert out["live_generated"] == 20


def test_engine_metrics_dispatches_ninfer_to_the_text_parser():
    import asyncio
    calls = {"json": 0, "text": 0}

    async def fake_text(url, *, headers=None, timeout=5.0):
        calls["text"] += 1
        return {"ok": True, "status": 200,
                "data": _ninfer(processed=10, reused=5, predicted=2, decode_s=1.0,
                                prompt_s=0.5, requests=1, processing=1, uptime=50.0)}

    async def fake_json(url, *, headers=None, timeout=5.0, method="GET", data=None):
        calls["json"] += 1
        return {"ok": True, "status": 200, "data": {}}

    orig_t, orig_j = C.http_text, C.http_json
    C.http_text, C.http_json = fake_text, fake_json
    try:
        out = asyncio.run(C.engine_metrics(8086, None, unit="ninfer-qwen4"))
        assert out["ok"] is True and out["totals"]["requests"] == 1
        assert calls["text"] == 1, "NInfer metrics are served as Prometheus TEXT"
        assert calls["json"] == 1, "…and /slots rides along for the in-flight prompt total"
        asyncio.run(C.engine_metrics(8085, None, unit="strata-swift"))
        assert calls["json"] == 2, "other units keep the JSON /metrics path"
    finally:
        C.http_text, C.http_json = orig_t, orig_j


# ---------------------------------------------------------------------------
# Electricity cost per million tokens (smart-plug kWh x $/kWh). Spec
# 2026-12-20: the Mac Pro's HA smart plug is the ONLY energy source — plug
# counter deltas attributed to a model only while its engine worked, split
# input / cached-input / output like a real AI API bills.
# ---------------------------------------------------------------------------


def _ct(since, req, prompt, reused, out, pms, dms):
    return {"since": since, "requests": req, "prompt_tokens": prompt,
            "reused": reused, "output_tokens": out,
            "prompt_ms": pms, "decode_ms": dms}


def _dollars_per_m(j_per_token, price=0.13):
    return j_per_token * 1e6 / 3.6e6 * price


def test_cost_scales_plug_wh_by_measured_phases_and_tokens(tmp_path):
    """Exact synthetic history: 2.0 ms/token fresh, 0.1 ms/token cached,
    10 ms/token decode; plug delivered 6 + 3 Wh across two worked windows.
    Every rate must follow from those measured numbers alone."""
    from glaiss_app import model_state as MS
    stats = tmp_path / "stats.json"
    since = 1000.0
    # Baseline (first sight of the run): 1 req, 1000 prompt, 100 out,
    # 2000/1000 ms. Energy is NEVER attributed to a period we didn't observe.
    MS.fold_engine_totals("M", _ct(since, 1, 1000, 0, 100, 2000, 1000), path=stats,
                          energy_wh=99.0)
    r0 = MS.read_token_stats(path=stats)["M"]
    assert r0["cost_wh"] is None, "baseline fold charges nothing, even if told Wh"
    # Poll 1: +1000 FRESH prompt tokens over +2000 ms, +100 out over +1000 ms.
    MS.fold_engine_totals("M", _ct(since, 2, 2000, 0, 200, 4000, 2000), path=stats,
                          energy_wh=6.0)
    # Poll 2: +1000 CACHED prompt tokens over +100 ms, +100 out over +1000 ms.
    MS.fold_engine_totals("M", _ct(since, 3, 3000, 1000, 300, 4100, 3000), path=stats,
                          energy_wh=3.0)
    r = MS.read_token_stats(path=stats)["M"]
    assert abs(r["cost_wh"] - 9.0) < 1e-9
    # The regression split must recover the injected per-token phase times
    # exactly, and the energy split must ride the OBSERVED windows only:
    # pms 2000+100, dms 1000+1000, out 100+100 — the baseline hour stays out.
    jms = 9.0 * (2100.0 / 4100.0) * 3600.0 / 2100.0   # prompt-window J/ms
    # _cost_rates rounds dollars to 4 decimals; assert on that grid.
    assert abs(r["cost_input_per_m"] - round(_dollars_per_m(2.0 * jms), 4)) < 1e-9
    assert abs(r["cost_cached_per_m"] - round(_dollars_per_m(0.1 * jms), 4)) < 1e-9
    assert abs(r["cost_output_per_m"]
               - round(_dollars_per_m(9.0 * (2000.0 / 4100.0) * 3600.0 / 200), 4)) < 1e-9
    assert r["cost_price_kwh"] == 0.13


def test_cost_ignores_idle_windows_and_counts_live_door_requests(tmp_path):
    """Idle-but-loaded time costs nothing; a window with no counter delta but
    a live door request DOES (its energy is inside the plug delta)."""
    from glaiss_app import model_state as MS
    stats = tmp_path / "stats.json"
    since = 1000.0
    t = _ct(since, 1, 1000, 0, 100, 2000, 1000)
    MS.fold_engine_totals("M", t, path=stats)
    MS.fold_engine_totals("M", dict(t), path=stats, energy_wh=5.0)
    assert MS.read_token_stats(path=stats)["M"]["cost_wh"] is None, \
        "nothing worked in that window (and no recent work) — the Wh must not be charged"
    MS.fold_engine_totals("M", dict(t), path=stats, energy_wh=4.0, live_busy=True)
    assert abs(MS.read_token_stats(path=stats)["M"]["cost_wh"] - 4.0) < 1e-9


def test_plug_report_lag_energy_lands_on_the_recent_worker(tmp_path):
    """The plug steps kWh ~once a minute, so a burst's energy usually reports
    just AFTER the work window closed. That energy is real and caused by this
    model — it must be credited to it, not dropped. Past the lag window
    (deep idle), the same delta is dropped."""
    import json as _json
    from glaiss_app import model_state as MS
    stats = tmp_path / "stats.json"
    since = 1000.0
    t1 = _ct(since, 1, 1000, 0, 100, 2000, 1000)
    t2 = _ct(since, 2, 2000, 0, 200, 4000, 2000)
    MS.fold_engine_totals("M", t1, path=stats)
    MS.fold_engine_totals("M", t2, path=stats)                 # worked, plug step 0
    MS.fold_engine_totals("M", dict(t2), path=stats, energy_wh=7.0)  # step arrives late
    assert abs(MS.read_token_stats(path=stats)["M"]["cost_wh"] - 7.0) < 1e-9, \
        "the late step of a just-finished burst must be credited, not dropped"
    # Age the last-work stamp past the lag window: deeper idle is free again.
    data = _json.loads(stats.read_text())
    data["models"]["M"]["cost"]["last_work_ts"] -= (MS.PLUG_LAG_S + 500)
    stats.write_text(_json.dumps(data))
    MS.fold_engine_totals("M", dict(t2), path=stats, energy_wh=8.0)
    assert abs(MS.read_token_stats(path=stats)["M"]["cost_wh"] - 7.0) < 1e-9, \
        "idle energy beyond the report lag belongs to no model — dropped"


def test_monitor_reseed_after_console_restart_cannot_double_charge(tmp_path):
    """Fresh process, persisted row: the engine snapshot rebaselines and the
    monitor's first plug sample only RESEEDS the counter (energy_wh=0), so no
    energy can be charged twice for the same stretch."""
    from glaiss_app import model_state as MS
    stats = tmp_path / "stats.json"
    since = 1000.0
    t1 = _ct(since, 1, 1000, 0, 100, 2000, 1000)
    t2 = _ct(since, 2, 2000, 0, 200, 4000, 2000)
    MS.fold_engine_totals("M", t1, path=stats)
    MS.fold_engine_totals("M", t2, path=stats, energy_wh=6.0)
    before = MS.read_token_stats(path=stats)["M"]["cost_wh"]
    MS.fold_engine_totals("M", t2, path=stats, energy_wh=0.0)  # restart's first poll
    after = MS.read_token_stats(path=stats)["M"]["cost_wh"]
    assert after == before, "a reseeded plug counter must not grow the cost"


def test_cost_follows_the_price_env_and_reset_clears_it(tmp_path, monkeypatch):
    from glaiss_app import model_state as MS
    stats = tmp_path / "stats.json"
    since = 1000.0
    MS.fold_engine_totals("M", _ct(since, 1, 1000, 0, 100, 2000, 1000), path=stats)
    MS.fold_engine_totals("M", _ct(since, 2, 2000, 0, 200, 4000, 2000), path=stats,
                          energy_wh=6.0)
    base = MS.read_token_stats(path=stats)["M"]
    monkeypatch.setenv("GLAISS_PRICE_KWH", "0.26")
    doubled = MS.read_token_stats(path=stats)["M"]
    assert doubled["cost_price_kwh"] == 0.26
    assert abs(doubled["cost_output_per_m"] - 2 * base["cost_output_per_m"]) < 1e-9
    monkeypatch.delenv("GLAISS_PRICE_KWH")
    MS.reset_model_stats("M", path=stats)
    r = MS.read_token_stats(path=stats).get("M")
    assert r is None or r.get("cost_wh") is None, \
        "reset forgets cost along with speed"
