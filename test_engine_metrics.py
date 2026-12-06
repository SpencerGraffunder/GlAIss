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


def test_note_unit_load_phase_waits_for_engine_ready():
    """2026-12-05 (Spec: 'start counting from the systemctl start to the time
    it starts prefill'): unit 'active' flips in seconds while the weights are
    still streaming in — with ready_now=False the monitor keeps the clock
    running (None) until the engine shows READY, so the card reports the real
    ~1 min, not 'a few seconds'. Legacy callers (ready_now=None) keep the old
    behaviour."""
    assert C.note_unit_load_phase({}, "u", "activating", "start", 10) is None
    ph = {}
    assert C.note_unit_load_phase(ph, "u", "activating", "start", 10, ready_now=False) is None
    assert C.note_unit_load_phase(ph, "u", "active", "running", 60, ready_now=False) is None, \
        "unit active but the engine is not READY yet: keep waiting"
    dur = C.note_unit_load_phase(ph, "u", "active", "running", 65, ready_now=True)
    assert dur == 55.0, "the clock runs from the FIRST activating sighting to READY"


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
