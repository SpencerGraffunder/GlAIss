"""LLPC/llama-swap/system collectors for the GlAIss dashboard."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.error import HTTPError
# `quote` is re-exported on purpose: monitor.py, slot-watchdog.py and waitroom.py
# call it as C.quote(), so it looks unused inside this module.
from urllib.parse import quote
import urllib.request

import httpx

from .model_state import (
    DEFAULT_INTENT_FILE,
    DEFAULT_LASTMODEL_FILE,
    DEFAULT_LASTSWAP_FILE,
    DEFAULT_MANUAL_FILE,
    DEFAULT_SWAP_DESIRED_FILE,
    read_lock,
    read_manual,
)

MPU_HOME = Path(os.environ.get("MPU_HOME", "/home/graffunder"))
MPU_SWAP_DIR = Path(os.environ.get("MPU_SWAP_DIR", str(MPU_HOME / "llama-swap")))
MPU_STATE_DIR = Path(os.environ.get("MPU_STATE_DIR", str(MPU_HOME / ".llama-swap")))
MPU_MODELS_PY = Path(os.environ.get("MPU_MODELS_PY", str(MPU_SWAP_DIR / "mpu_models.py")))
MPU_CONFIG_YAML = Path(os.environ.get("MPU_CONFIG_YAML", str(MPU_SWAP_DIR / "config.yaml")))
MPU_SWAP_TO = Path(os.environ.get("MPU_SWAP_TO", str(MPU_SWAP_DIR / "swap-to.sh")))
WAITROOM_URL = os.environ.get("WAITROOM_URL", "http://127.0.0.1:8080").rstrip("/")
LLAMA_SWAP_URL = os.environ.get("LLAMA_SWAP_URL", "http://127.0.0.1:8090").rstrip("/")
RAPL_SAMPLE_SCRIPT = Path(__file__).resolve().parent / "rapl_sample.py"
CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
PAGE_SIZE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096

SERVICE_ROWS: List[Tuple[str, str, Optional[str]]] = [
    ("strata31", "strata31", "Strata 3.1 · Qwen Flash Next Q4"),
    ("ninfer-qwen4", "ninfer-qwen4", "NInfer Qwen4 35B A3B"),
    ("comfy-ui", "comfyui", "ComfyUI media engine"),
    ("llama-swap", "llama-swap", "llama-swap gatekeeper"),
    ("whisper-server", "whisper-server", "Whisper.cpp GPU STT"),
    ("whisper-shim", "whisper-shim", "OpenAI STT shim"),
    ("model-waitroom", "model-waitroom", "mpu model waitroom"),
    ("xolotl-dsv41.service", "xolotl-dsv41", "Xolotl DeepSeek V4.1"),
    ("maya-glm53", "maya-glm53", "Project Maya GLM-5.3 Flash Maya-M"),
    ("llama-server", None, "llama-server process under llama-qwen"),
]

MODEL_PORTS = {
    "strata31": 8085,
    "ninfer-qwen4": 8086,
    "xolotl-dsv41": 8087,
    "maya-glm53": 8089,
    "comfyui": 8188,
}


async def run_cmd(cmd: List[str], timeout: float = 5.0, text: bool = True) -> Tuple[int, str, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        if text:
            return proc.returncode or 0, stdout.decode(errors="replace"), stderr.decode(errors="replace")
        return proc.returncode or 0, stdout, stderr  # type: ignore[return-value]
    except asyncio.TimeoutError:
        try:
            proc.kill()  # type: ignore[name-defined]
        except Exception:
            pass
        return 124, "", f"timeout after {timeout}s"
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    except Exception as exc:
        return 1, "", str(exc)


async def http_json(url: str, *, headers: Optional[Dict[str, str]] = None, timeout: float = 5.0, method: str = "GET", data: Any = None):
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.request(method, url, headers=headers or {}, json=data if method != "GET" else None)
            if resp.status_code >= 400:
                try:
                    body = resp.json()
                except Exception:
                    body = {"detail": resp.text[:500]}
                return {"ok": False, "status": resp.status_code, "error": body}
            try:
                return {"ok": True, "status": resp.status_code, "data": resp.json()}
            except Exception:
                return {"ok": True, "status": resp.status_code, "data": resp.text[:5000]}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "url": url}


def http_json_sync(url: str, *, headers: Optional[Dict[str, str]] = None, timeout: float = 5.0, method: str = "GET", data: Any = None):
    try:
        body = json.dumps(data).encode() if (method != "GET" and data is not None) else None
        req = urllib.request.Request(url, method=method, headers=headers or {}, data=body)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                return {"ok": True, "status": resp.status, "data": json.loads(raw)}
            except Exception:
                return {"ok": True, "status": resp.status, "data": raw[:5000]}
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"detail": raw[:500]}
        return {"ok": False, "status": exc.code, "error": parsed}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "url": url}


async def http_text(url: str, *, headers: Optional[Dict[str, str]] = None, timeout: float = 5.0):
    """Full-body TEXT fetch. http_json's non-JSON fallback caps the body at
    5000 chars, which truncates NInfer's Prometheus /metrics mid-file and
    would silently drop the llamacpp: series at the bottom."""
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(url, headers=headers or {})
            if resp.status_code >= 400:
                return {"ok": False, "status": resp.status_code, "error": resp.text[:500]}
            return {"ok": True, "status": resp.status_code, "data": resp.text[:262144]}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "url": url}


ENGINE_METRICS_TIMEOUT = float(os.environ.get("GLAISS_ENGINE_METRICS_TIMEOUT", "4"))


def parse_engine_metrics(payload: Any) -> Dict[str, Any]:
    """Normalize an engine ``/metrics`` payload into console token-speed numbers.

    Strata reports per-request ``decode_tok_s`` plus ``prompt_read``/``prompt_ms``
    for the prefill phase. ``prompt_total`` includes KV-cache-reused tokens, so the
    recompute rate uses ``prompt_read`` — otherwise a warm prompt would read as an
    impossibly fast prefill.
    """
    out: Dict[str, Any] = {
        "ok": False, "error": "no metrics payload", "decode_tps": None, "prefill_tps": None,
        "phase": None, "prompt_tokens": None, "prompt_read": None, "generated": None,
        "cache_hit_rate": None, "requests": 0, "lifetime_requests": None, "source": None,
        "gpu_cards": [], "pcie_rx_mb": None, "pcie_tx_mb": None,
    }
    if not isinstance(payload, dict) or not payload:
        out["error"] = "no metrics payload"
        return out
    live_raw = payload.get("live")
    live: Dict[str, Any] = live_raw if isinstance(live_raw, dict) else {}
    # GLM (glm-fast) publishes the same slot/reuse truth under different names:
    # `active` for the serving-slot count (strata: `running`), `prompt_tokens` +
    # `prompt_reused` for the prompt it is working through (strata:
    # `prompt_total` + `prompt_read`). Folding them here gives every model's
    # queue card the same measured `length x/y` info (Spec 2026-12-04: the
    # cards carry identical info regardless of engine). The reuse split only
    # appears once the engine has looked the prompt up, so during reading the
    # card honestly shows just the total until `prompt_reused` populates.
    if live:
        if live.get("running") is None and live.get("active") is not None:
            live["running"] = live["active"]
        if live.get("prompt_total") is None and live.get("prompt_tokens") is not None:
            live["prompt_total"] = live["prompt_tokens"]
        if (live.get("prompt_read") is None and live.get("prompt_total") is not None
                and live.get("prompt_reused") is not None):
            live["prompt_read"] = max(0.0, float(live["prompt_total"]) - float(live["prompt_reused"]))
    reqs = [r for r in (payload.get("requests") or []) if isinstance(r, dict)]
    last: Dict[str, Any] = reqs[-1] if reqs else {}
    if not live and not reqs and not payload.get("history"):
        out["error"] = "engine returned a metrics payload with no data"
        return out

    # Live progress beats the last finished request: while the engine is actively
    # generating it reports tok_s, and a stale completed-request rate otherwise
    # makes the decode tile look frozen.
    decode = live.get("tok_s")
    if not decode:
        decode = last.get("decode_tok_s")
    if not decode:
        tail = [v for v in ((payload.get("history") or {}).get("tok_s") or [])
                if isinstance(v, (int, float)) and v > 0]
        decode = tail[-1] if tail else None

    # Prefill rate: strata engines report prompt_read (tokens actually recomputed,
    # excluding KV reuse); DS4 engines report only prompt_total + reused. Both mean
    # the same thing — tokens re-read / prompt_ms — so derive it either way instead
    # of showing a blank tile for the DS4 schema.
    prompt_ms_s = float(last["prompt_ms"]) / 1000.0 if last.get("prompt_ms") else None
    prompt_total = last.get("prompt_total")
    if prompt_total is None and last.get("prompt_tokens") is not None:
        # GLM's per-request rows carry `prompt_tokens` + `reused` where strata
        # carries `prompt_total` + `prompt_read` — same recompute truth.
        prompt_total = last["prompt_tokens"]
    reused = last.get("reused")
    newly_read = None
    if last.get("prompt_read") is not None:
        newly_read = float(last["prompt_read"])
    elif prompt_total is not None and reused is not None:
        newly_read = float(prompt_total) - float(reused)
    prefill = None
    if newly_read is not None and newly_read > 0 and prompt_ms_s:
        prefill = newly_read / prompt_ms_s
    if not prefill and live.get("prefill_tok_s"):
        prefill = live.get("prefill_tok_s")
    if not prefill and live.get("prefill_tok_s_mean"):
        # GLM publishes no instantaneous prefill rate; its windowed mean is the
        # only honest number until a finished request row exists.
        prefill = live.get("prefill_tok_s_mean")

    # KV reuse: strata sends hit_rate; DS4 sends reused/prompt_total. Show the same
    # operator-facing percentage for both.
    hit_rate = last.get("hit_rate")
    if hit_rate is None and prompt_total and reused:
        hit_rate = float(reused) / float(prompt_total)

    out.update({
        "ok": True, "error": None,
        "decode_tps": round(float(decode), 0) if decode else None,
        "prefill_tps": round(float(prefill), 0) if prefill else None,
        "phase": live.get("phase") or live.get("state"),
        "live_state": live.get("state"),
        # Prompt-progress heartbeat: while state == "reading" the engine reports
        # (read, total) for the prompt it is working through; while generating it
        # reports how many tokens it has produced. The top bar shows these live.
        "live_prompt_read": live.get("prompt_read"),
        "live_prompt_total": live.get("prompt_total"),
        "live_generated": live.get("generated"),
        "live_max_tokens": live.get("max_tokens"),
        # Instantaneous decode rate — the page extrapolates between samples with
        # it so the token counter can tick at 10 Hz (Spec 2026-11-26).
        "live_tok_s": live.get("tok_s"),
        # Engine concurrency truth: `running` = requests in a serving slot (the
        # ones actually prompt-processing or generating right now), `queued` =
        # requests the engine holds back from that. The console splits the queue
        # cards with these (Spec 2026-11-25: with serving=1 exactly ONE card
        # wears the active border; if the engine is set to 2-parallel, two do).
        "live_running": live.get("running"),
        "live_queued": live.get("queued"),
        # Lifetime counters of this engine process — the monitor folds deltas of
        # these into the console's per-model all-time averages.
        "totals": payload.get("totals") if isinstance(payload.get("totals"), dict) else None,
        "prompt_tokens": live.get("prompt_tokens"),
        "prompt_read": newly_read,
        "prompt_total": prompt_total,
        "reused_tokens": reused,
        "generated": live.get("generated"),
        "cache_hit_rate": round(float(hit_rate), 4) if hit_rate is not None else None,
        "requests": len(reqs),
        "lifetime_requests": (payload.get("totals") or {}).get("requests") if isinstance(payload.get("totals"), dict) else None,
        "source": "engine/metrics",
        **gpu_cards_from_engine(payload),
    })
    return out


def gpu_cards_from_engine(payload: Any) -> Dict[str, Any]:
    """Pull the per-card hardware block out of an engine /metrics payload.

    Strata and the DS4 engine both publish ``hardware.gpus`` with index, name,
    util, mem_used (bytes), mem_total, temp and power.  PCIe rx/tx are aggregate
    in the engine, so they are returned as totals rather than per card.
    """
    hw = payload.get("hardware") if isinstance(payload, dict) else None
    if not isinstance(hw, dict):
        return {"gpu_cards": [], "pcie_rx_mb": None, "pcie_tx_mb": None}
    cards = []
    for g in hw.get("gpus") or []:
        if not isinstance(g, dict):
            continue
        def num(key):
            v = g.get(key)
            try:
                return float(v) if v is not None else None
            except Exception:
                return None
        used = num("mem_used")
        total = num("mem_total")
        p = num("power")
        cards.append({
            "index": int(g.get("index") or 0),
            "name": g.get("name"),
            "util_percent": num("util"),
            "temp_c": num("temp"),
            "power_w": round(p, 1) if p is not None else None,
            "mem_used_mib": round(used / 1048576.0, 1) if used is not None else None,
            "mem_total_mib": round(total / 1048576.0, 1) if total is not None else None,
        })
    def agg(key):
        v = hw.get(key)
        try:
            return round(float(v), 1) if v is not None else None
        except Exception:
            return None
    return {"gpu_cards": cards, "pcie_rx_mb": agg("gpu_pcie_rx_mb"), "pcie_tx_mb": agg("gpu_pcie_tx_mb")}


# Engines whose /metrics is Prometheus-only (mainline llama.cpp): their live
# truth is normalized from GET /slots instead (see engine_metrics).
SLOTS_UNITS = {"llama-q4"}
# {slot_id: (ts, prompt_processed, decoded_tokens)} between polls — the source
# of the delta rates mainline llama.cpp does not publish itself.
SLOTS_RATE_PREV: Dict[Any, tuple] = {}
# Per-unit lifetime accumulator {unit: state} for the synthesized totals below.
# In-memory: a console restart re-baselines the run's `since` (accepted loss —
# at most the seconds between the last fold and the restart, same class as an
# engine death, which fold_engine_totals already tolerates by design).
SLOTS_CUM: Dict[str, Dict[str, Any]] = {}

# NInfer (ninfer-all — the Qwen 4 engine) serves Prometheus TEXT at /metrics,
# mixing its own `ninfer:` family with the llama.cpp `llamacpp:` family. The
# llamacpp: counters carry the same truths strata's JSON /metrics carries;
# each mapping was verified against the engine's own rate gauges on 2026-12-16
# (mpu, exact to the decimal):
#   llamacpp:prompt_tokens_total           prefill-evaluated tokens, REUSED EXCLUDED
#   llamacpp:prompt_seconds_total          prefill seconds (ratio = prompt_tokens_seconds gauge)
#   llamacpp:tokens_predicted_total        generated tokens, MTP acceptances included
#   llamacpp:tokens_predicted_seconds_total decode seconds (ratio = predicted_tokens_seconds gauge)
#   llamacpp:requests_processing           requests in flight (any phase)
#   ninfer:reused_prompt_tokens_total      cache-hit share the fold subtracts back out
NINFER_UNITS = {"ninfer-qwen4"}
# Per-unit run state {unit: {"start": int, "uptime": float, "prev": {series: float}}}.
# In-memory like SLOTS_CUM: `start` is the floored wall-clock process start
# derived from uptime_seconds, so a console restart re-derives the SAME
# physical instant (matching the stored `since` unless the floor happens to
# straddle a second boundary — a benign single re-baseline); an engine restart
# shows up as uptime going backwards or a counter regressing, and rebaselines.
NINFER_STATE: Dict[str, Dict[str, Any]] = {}

_SLOTS_BASE = {
    "ok": False, "error": None, "decode_tps": None, "prefill_tps": None,
    "phase": None, "prompt_tokens": None, "prompt_read": None, "generated": None,
    "cache_hit_rate": None, "requests": 0, "lifetime_requests": None, "source": None,
    "gpu_cards": [], "pcie_rx_mb": None, "pcie_tx_mb": None,
    "live_state": None, "live_prompt_read": None, "live_prompt_total": None,
    "live_generated": None, "live_max_tokens": None, "live_tok_s": None,
    "live_running": None, "live_queued": None, "totals": None,
    "prompt_total": None, "reused_tokens": None,
}
SLOTS_IDLE = dict(_SLOTS_BASE, ok=False, error="no slot data")


def _slots_cum_init(now: float) -> Dict[str, Any]:
    """Fresh per-unit accumulator: finalized sums + one in-flight task slot."""
    return {"since": now, "requests": 0, "prompt_tokens": 0, "reused": 0,
            "output_tokens": 0, "prompt_ms": 0.0, "decode_ms": 0.0,
            "task": None, "task_ts": 0.0, "task_total": 0, "task_cached": 0,
            "task_processed": 0, "task_decoded": 0, "task_read_s": 0.0,
            "task_gen_s": 0.0}


def _slots_task_finalize(c: Dict[str, Any]) -> None:
    """Move the observed in-flight task into the finalized sums (idempotent).

    The task's FULL totals enter here, so prompt_read lands on the strata
    truth: prompt_tokens - reused == the tokens actually recomputed. Time is
    whatever the busy polls attributed to it (never padded with idle seconds).
    """
    if c.get("task") is None:
        return
    c["requests"] = int(c.get("requests") or 0) + 1
    c["prompt_tokens"] += int(c.get("task_total") or 0)
    c["reused"] += int(c.get("task_cached") or 0)
    c["output_tokens"] += int(c.get("task_decoded") or 0)
    c["prompt_ms"] += float(c.get("task_read_s") or 0.0) * 1000.0
    c["decode_ms"] += float(c.get("task_gen_s") or 0.0) * 1000.0
    c.update({"task": None, "task_ts": 0.0, "task_total": 0, "task_cached": 0,
              "task_processed": 0, "task_decoded": 0, "task_read_s": 0.0,
              "task_gen_s": 0.0})


def _slots_totals(c: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Strata-schema lifetime totals: finalized sums + the in-flight partial.

    The partial's prompt tokens are capped at the task total so every counter
    stays monotonic across the partial→finalized transition (fold_engine_totals
    rejects a run whose counters go backwards). None until something real was
    observed, so a freshly loaded idle engine creates no phantom zero row.
    """
    busy = c.get("task") is not None
    if not busy and not c.get("requests") and not any(
            c.get(k) for k in ("prompt_tokens", "output_tokens", "prompt_ms", "decode_ms")):
        return None
    p_tok = (min(int(c.get("task_processed") or 0) + int(c.get("task_cached") or 0),
                 int(c.get("task_total") or 0)) if busy else 0)
    return {
        "requests": int(c.get("requests") or 0),
        "prompt_tokens": int(c.get("prompt_tokens") or 0) + p_tok,
        "reused": int(c.get("reused") or 0) + (int(c.get("task_cached") or 0) if busy else 0),
        "output_tokens": int(c.get("output_tokens") or 0) + (int(c.get("task_decoded") or 0) if busy else 0),
        "prompt_ms": float(c.get("prompt_ms") or 0.0) + (float(c.get("task_read_s") or 0.0) * 1000.0 if busy else 0.0),
        "decode_ms": float(c.get("decode_ms") or 0.0) + (float(c.get("task_gen_s") or 0.0) * 1000.0 if busy else 0.0),
        "since": c.get("since"),
    }


def parse_slots_metrics(payload: Any, prev: Dict[Any, tuple], now: float,
                        cum: Optional[Dict[str, Any]] = None) -> tuple:
    """Normalize mainline llama.cpp ``GET /slots`` into the engine-metrics shape.

    A busy slot reports ``n_prompt_tokens`` (total), ``n_prompt_tokens_processed``
    (recomputed — KV-cached tokens never count here, so this IS the strata
    ``prompt_read`` truth) and ``next_token[0].n_decoded``. Rates are deltas
    between successive console polls; the returned prev-map carries the sample
    forward. Returns ``(out, new_prev, new_cum)`` so the function stays
    pure/testable.

    ``cum`` is the per-unit lifetime accumulator; strata-schema ``totals`` are
    synthesized onto ``out`` from it so the monitor's existing
    ``fold_engine_totals`` call gives mainline engines the same all-time
    averages as strata (Spec 2026-12-04: q4 had no avg dec/pp because the
    folder only understood the JSON /metrics totals mainline does not publish).
    A task finalizes when its ``id_task`` changes or the slot goes idle;
    time is attributed at poll granularity (~2 s) — honest for the minute-scale
    work these units serve, coarse for sub-poll requests. Multi-slot mainline
    engines account for the selected slot only (llama-q4 runs --parallel 1, so
    that is the whole truth).
    """
    out = dict(_SLOTS_BASE)
    if not isinstance(cum, dict):
        cum = _slots_cum_init(now)
    if not isinstance(payload, list) or not payload:
        out["error"] = "engine returned no slots data"
        return out, {}, cum
    busy = [s for s in payload if isinstance(s, dict) and s.get("is_processing")]
    new_prev: Dict[Any, tuple] = {}
    out.update({"ok": True, "error": None, "source": "engine/slots",
                "live_running": len(busy), "live_queued": 0})
    if not busy:
        # The slot went idle: the in-flight task finished between polls.
        # Finalize it with the counters we last observed.
        _slots_task_finalize(cum)
        out["phase"] = "idle"
        out["totals"] = _slots_totals(cum)
        return out, new_prev, cum

    # One serving slot is the engine's whole story for this single-conversation
    # unit (--parallel 1); prefer the slot still reading its prompt.
    def _processed(s):
        return int(s.get("n_prompt_tokens_processed") or 0)

    def _total(s):
        return int(s.get("n_prompt_tokens") or 0)

    slot = min(busy, key=lambda s: 0 if _processed(s) < _total(s) else 1)
    total, processed = _total(slot), _processed(slot)
    nt = (slot.get("next_token") or [{}])[0]
    decoded = int(nt.get("n_decoded") or 0)
    cached = int(slot.get("n_prompt_tokens_cache") or 0)
    # Phase truth: generating as soon as a token exists. n_prompt_processed
    # counts ONLY recomputed tokens, so on a KV-cached prompt it never reaches
    # n_prompt_tokens — a `processed < total` reading test would pin the phase
    # to "reading" through the whole generation (q4's first live task: 189261
    # of 189922 cached, decode time misattributed to reading). The
    # processed>=total edge still covers uncached prompts whose first token is
    # not out yet.
    phase = "generating" if decoded > 0 else "reading"
    if processed >= total and total > 0 and decoded == 0:
        phase = "generating"  # prompt fully read, first token not out yet

    decode = prefill = None
    p = prev.get(slot.get("id"))
    if p:
        p_ts, p_proc, p_dec = p
        dt = now - p_ts
        if dt > 0:
            if phase == "reading" and processed >= p_proc:
                prefill = (processed - p_proc) / dt
            elif phase == "generating" and decoded >= p_dec:
                decode = (decoded - p_dec) / dt
    new_prev[slot.get("id")] = (now, processed, decoded)

    # Lifetime accounting: track the in-flight task, attribute poll intervals
    # to reading/generating, and carry the partials onto the synthesized totals.
    task_id = slot.get("id_task")
    if task_id is not None:
        if cum.get("task") != task_id:
            _slots_task_finalize(cum)
            cum.update({"task": task_id, "task_ts": now, "task_total": total,
                        "task_cached": cached, "task_processed": processed,
                        "task_decoded": decoded, "task_read_s": 0.0,
                        "task_gen_s": 0.0})
        else:
            dt = max(0.0, now - float(cum.get("task_ts") or now))
            cum["task_ts"] = now
            cum["task_total"] = max(int(cum.get("task_total") or 0), total)
            cum["task_cached"] = max(int(cum.get("task_cached") or 0), cached)
            cum["task_processed"] = max(int(cum.get("task_processed") or 0), processed)
            cum["task_decoded"] = max(int(cum.get("task_decoded") or 0), decoded)
            if phase == "reading":
                cum["task_read_s"] = float(cum.get("task_read_s") or 0.0) + dt
            else:
                cum["task_gen_s"] = float(cum.get("task_gen_s") or 0.0) + dt

    out.update({
        "phase": phase, "live_state": phase,
        "live_prompt_total": total or None, "live_prompt_read": processed,
        "live_generated": decoded if decoded else None,
        "live_tok_s": round(decode, 2) if decode else None,
        "decode_tps": round(decode, 0) if decode else None,
        "prefill_tps": round(prefill, 0) if prefill else None,
        "prompt_tokens": total or None, "prompt_read": processed,
        "generated": decoded or None,
        "cache_hit_rate": (cached / total) if total and cached else None,
        "requests": len(busy),
        "totals": _slots_totals(cum),
    })
    return out, new_prev, cum


def note_unit_load_phase(phases: Dict[str, Dict[str, Any]], unit: str,
                         state: str, sub_state: str, now: float,
                         ready_now: Optional[bool] = None) -> Optional[float]:
    """One step of the load-time observer; returns seconds on completion.

    Observed load time = the unit's first ``activating`` sighting to the
    moment the engine starts processing its FIRST PROMPT (Spec, issues #1
    and #5: "from load button clicked to starting prompt processing").
    The engine being READY in llama-swap's /running view is no longer the
    end of the clock — it only ends the ``starting`` (boot) phase; the
    clock keeps running until ``complete_load_on_prompt`` sees the engine
    reading a prompt.
    ``ready_now``: None = legacy completion on ``active`` (pure-unit
    callers and the old tests); True = weights are up (phase ``ready``,
    clock still open); False = still booting. ``phases`` is the persistent
    per-unit observer state (kept by the monitor). The 2 s poll quantum is
    far below minute-scale model loads, so the measurement is honest to
    within a poll.
    """
    cur = phases.get(unit) or {}
    if state == "active":
        if cur.get("phase") in ("starting", "ready"):
            if ready_now is False:
                return None             # unit up; engine weights still loading
            if ready_now is None:
                # Legacy pure-unit callers: old activating->active semantics.
                phases[unit] = {"phase": "loaded", "t0": now}
                return max(0.0, now - float(cur.get("t0") or now))
            # Weights up; keep t0 so the clock can close on first prompt.
            if cur.get("phase") == "starting":
                phases[unit] = {"phase": "ready", "t0": cur.get("t0", now)}
            return None
        phases.setdefault(unit, {"phase": "loaded", "t0": now})
        return None
    if state == "activating":
        if cur.get("phase") != "starting":
            phases[unit] = {"phase": "starting", "t0": now}
        return None
    phases[unit] = {"phase": "off", "t0": now}
    return None


def complete_load_on_prompt(phases: Dict[str, Dict[str, Any]], unit: str,
                            prompt_now: bool, now: float) -> Optional[float]:
    """Close the load clock when the engine starts processing a prompt.

    While the observer says the load is in flight (``starting`` = weights
    still up-loading, or ``ready`` = engine up but no prompt seen yet),
    the FIRST sighting of the engine working on a prompt is the end of
    the measured load (issues #1/#5). Returns seconds (start->first
    prompt) exactly once per load; a load that never gets traffic records
    nothing until its first request arrives.
    """
    if not prompt_now:
        return None
    cur = phases.get(unit) or {}
    if cur.get("phase") not in ("starting", "ready"):
        return None
    phases[unit] = {"phase": "loaded", "t0": now}
    return max(0.0, now - float(cur.get("t0") or now))


_LAN_IP: Optional[str] = None


def lan_ip() -> Optional[str]:
    """LAN-side IPv4 of this host, for the console's proxy chip.

    The UDP connect trick: an UNCONNECTED datagram socket's connect() picks
    the default route's source address without sending a packet — the same
    address a client on the LAN would reach us on. Cached (it is stable per
    boot); None when the box has no route at all.
    """
    global _LAN_IP
    if _LAN_IP is not None:
        return _LAN_IP
    s = None
    try:
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        _LAN_IP = s.getsockname()[0]
    except Exception:
        _LAN_IP = None
    finally:
        try:
            if s is not None:
                s.close()
        except Exception:
            pass
    return _LAN_IP


_NINFER_CORE = (
    "ninfer:requests_total", "ninfer:reused_prompt_tokens_total",
    "ninfer:uptime_seconds", "llamacpp:requests_processing",
    "llamacpp:prompt_tokens_total", "llamacpp:prompt_seconds_total",
    "llamacpp:tokens_predicted_total", "llamacpp:tokens_predicted_seconds_total",
)
# Regression detector: ONLY monotonically-increasing counters. Gauges
# (requests_processing, requests_deferred) legitimately fall — a request
# completing drops processing to 0 — and counting a gauge fall as a restart
# would wipe the in-flight tracking exactly at finalization (test caught it
# 2026-12-16). uptime_seconds is its own restart signal, checked separately.
_NINFER_REGRESS = (
    "ninfer:requests_total", "ninfer:reused_prompt_tokens_total",
    "llamacpp:prompt_tokens_total", "llamacpp:prompt_seconds_total",
    "llamacpp:tokens_predicted_total", "llamacpp:tokens_predicted_seconds_total",
)


def _parse_prom_text(text: Any) -> Dict[str, float]:
    """Flat Prometheus-text -> {series: value}. A labelled series
    (`name{label="v"} value`) keys with its label set and simply never matches
    a bare name — NInfer publishes none today, and a future labelled series
    degrades to 'missing series', never to a wrong number."""
    vals: Dict[str, float] = {}
    for ln in (text if isinstance(text, str) else "").splitlines():
        if not ln or ln.startswith("#"):
            continue
        name, _, val = ln.rpartition(" ")
        try:
            vals[name] = float(val)
        except ValueError:
            continue
    return vals


def parse_ninfer_metrics(text: Any, state: Optional[Dict[str, Any]],
                         now: float, slots: Any = None) -> tuple:
    """Normalize NInfer's Prometheus-text /metrics into the engine-metrics shape.

    Returns ``(out, new_state)`` so the function stays pure and testable. The
    engine's own gauges are LIFETIME averages — honest as a fallback,
    misleading as "now" — so the live rates are window deltas between polls;
    `totals` are the lifetime counters mapped onto the fold's schema, with
    `since` the floored process-start stamp that identifies the run.

    The card's per-request fields (prefill %, gen count) come from tracking
    the in-flight request across polls: `requests_processing` / `is_processing`
    mark the boundary, the counter deltas since the boundary are this
    request's recomputed/generated share, and `/slots` names the in-flight
    prompt's TOTAL length (probe-verified 2026-12-16: while busy,
    `n_prompt_tokens` == the request's usage.prompt_tokens exactly). A
    completed request's numbers land in the engine-level prompt_total /
    prompt_read fields (the card's `length x/y` span); a boundary missed
    between polls degrades to no live fields, never to wrong ones.
    """
    out: Dict[str, Any] = dict(_SLOTS_BASE)
    vals = _parse_prom_text(text)
    missing = [s for s in _NINFER_CORE if s not in vals]
    if missing:
        out["error"] = "metrics missing series: " + ", ".join(missing[:3])
        return out, state if isinstance(state, dict) else {}
    st: Dict[str, Any] = state if isinstance(state, dict) else {}
    raw_prev = st.get("prev")
    prev: Dict[str, Any] = raw_prev if isinstance(raw_prev, dict) else {}
    uptime = float(vals.get("ninfer:uptime_seconds") or 0.0)
    start = st.get("start")
    new_run = (not isinstance(start, (int, float))
               or uptime < float(st.get("uptime") or 0.0) - 0.001
               or any(float(vals.get(k) or 0.0) < float(prev.get(k) or 0.0)
                      for k in _NINFER_REGRESS))
    if new_run:
        # Stable across polls of the same run; identifies the engine process.
        start = int(now - uptime)
        prev = {}

    def _v(series: str) -> float:
        return float(vals.get(series) or 0.0)

    def _d(series: str) -> float:
        return _v(series) - float(prev.get(series) or 0.0)

    # ---- busy + the in-flight slot (NInfer serves one slot) ----------------
    processing = _v("llamacpp:requests_processing")
    busy_slots = [s for s in (slots if isinstance(slots, list) else [])
                  if isinstance(s, dict) and s.get("is_processing")]
    busy = processing > 0 or bool(busy_slots)
    slot = busy_slots[0] if busy_slots else None
    reqs_now = _v("ninfer:requests_total")

    # ---- request-boundary tracking: per-request truth for the card ---------
    raw_base = st.get("req_base")
    req_base: Optional[Dict[str, Any]] = raw_base if isinstance(raw_base, dict) else None
    raw_last = st.get("last")
    last: Optional[Dict[str, Any]] = raw_last if isinstance(raw_last, dict) else None
    if new_run:
        req_base = last = None
    if req_base is not None and (reqs_now > float(req_base.get("reqs") or 0.0)
                                 or not busy):
        # The request that started at the base finished (or was dropped):
        # its deltas are this request's per-request numbers. prompt_tokens_total
        # excludes reuse, so the request's true total is the pair.
        d_proc = _v("llamacpp:prompt_tokens_total") - float(req_base.get("processed") or 0.0)
        d_reused = _v("ninfer:reused_prompt_tokens_total") - float(req_base.get("reused") or 0.0)
        total = max(0.0, d_proc) + max(0.0, d_reused)
        last = {
            "prompt_total": total,
            "prompt_read": max(0.0, d_proc),
            "reused": max(0.0, d_reused),
            "generated": max(0.0, _v("llamacpp:tokens_predicted_total")
                             - float(req_base.get("predicted") or 0.0)),
            "cache_hit_rate": (max(0.0, d_reused) / total) if total > 0 else None,
        }
        req_base = None
    if busy and req_base is None:
        req_base = {"processed": _v("llamacpp:prompt_tokens_total"),
                    "reused": _v("ninfer:reused_prompt_tokens_total"),
                    "predicted": _v("llamacpp:tokens_predicted_total"),
                    "reqs": reqs_now}

    # ---- live rates (window deltas; decode falls back to the engine gauge) --
    decode = None
    live_tok_s = None
    if prev:
        ds = _d("llamacpp:tokens_predicted_seconds_total")
        dp = _d("llamacpp:tokens_predicted_total")
        if ds > 0.05 and dp > 0:
            decode = live_tok_s = dp / ds
    if decode is None:
        gauge = float(vals.get("llamacpp:predicted_tokens_seconds") or 0.0)
        decode = gauge if gauge > 0 else None
    # Live prefill rate: window delta only — there is no honest idle fallback
    # (the prompt_tokens_seconds gauge would show a lifetime average as "now").
    prefill = None
    if prev:
        ps = _d("llamacpp:prompt_seconds_total")
        pp = _d("llamacpp:prompt_tokens_total")
        if ps > 0.05 and pp > 0:
            prefill = pp / ps

    # ---- live per-request fields for the card ------------------------------
    live_rd = live_gen = live_tot = None
    if busy and req_base is not None:
        live_rd = max(0.0, _v("llamacpp:prompt_tokens_total")
                      - float(req_base.get("processed") or 0.0))
        live_gen = max(0.0, _v("llamacpp:tokens_predicted_total")
                       - float(req_base.get("predicted") or 0.0))
        if slot is not None:
            tot = float(slot.get("n_prompt_tokens") or 0.0)
            live_tot = tot if tot > 0 else None

    # ---- phase: what the engine is doing THIS window -----------------------
    phase = "idle"
    if busy:
        d_dec_s = _d("llamacpp:tokens_predicted_seconds_total") if prev else 0.0
        d_pr_s = _d("llamacpp:prompt_seconds_total") if prev else 0.0
        if d_dec_s > 0.05 or d_pr_s > 0.05:
            phase = "generating" if d_dec_s >= d_pr_s else "reading"
        elif live_gen and live_gen > 0:
            phase = "generating"
        else:
            phase = "reading"   # a request that just became busy reads first
    out.update({
        "ok": True, "error": None, "source": "engine/metrics",
        "decode_tps": round(float(decode), 0) if decode else None,
        "prefill_tps": round(float(prefill), 0) if prefill else None,
        "phase": phase, "live_state": phase,
        "live_running": int(processing) if processing > 0 else (1 if busy else 0),
        "live_queued": int(_v("llamacpp:requests_deferred")),
        "requests": int(reqs_now),
        "lifetime_requests": int(reqs_now),
        # The card's `length x/y` span + queue-box accounting read the LAST
        # completed request's measured prefill (same semantics as strata's).
        "prompt_tokens": last["prompt_total"] if last else None,
        "prompt_total": last["prompt_total"] if last else None,
        "prompt_read": last["prompt_read"] if last else None,
        "reused_tokens": last["reused"] if last else None,
        "cache_hit_rate": last["cache_hit_rate"] if last else None,
        "generated": last["generated"] if last else None,
        "live_prompt_read": live_rd,
        "live_prompt_total": live_tot,
        "live_generated": live_gen,
        "live_max_tokens": None,
        "live_tok_s": round(live_tok_s, 1) if live_tok_s else None,
        "totals": {
            "requests": int(reqs_now),
            # prompt_tokens_total EXCLUDES reused tokens; the fold subtracts
            # `reused` back out, so hand it the true total — prompt_read then
            # stays the recomputed count, exactly like the other engines.
            "prompt_tokens": _v("llamacpp:prompt_tokens_total")
                             + _v("ninfer:reused_prompt_tokens_total"),
            "reused": _v("ninfer:reused_prompt_tokens_total"),
            "output_tokens": _v("llamacpp:tokens_predicted_total"),
            "prompt_ms": _v("llamacpp:prompt_seconds_total") * 1000.0,
            "decode_ms": _v("llamacpp:tokens_predicted_seconds_total") * 1000.0,
            "since": start,
        },
    })
    new_state = {"start": start, "uptime": uptime,
                 "prev": {k: _v(k) for k in _NINFER_CORE},
                 "req_base": req_base, "last": last}
    return out, new_state


HA_URL = os.environ.get("GLAISS_HA_URL", "http://192.168.4.201:8123").rstrip("/")
HA_TOKEN_FILE = Path(os.environ.get(
    "GLAISS_HA_TOKEN_FILE",
    # The console unit runs as the same user that holds the Hermes HA token,
    # so read it in place (0600, never world-copied) instead of duplicating a
    # secret into /etc. Override with GLAISS_HA_TOKEN_FILE for other setups.
    str(Path.home() / ".hermes/secrets/hass_token")))
HA_PLUG_POWER_ENTITY = os.environ.get("GLAISS_HA_PLUG_POWER", "sensor.mac_pro_power")
HA_PLUG_ENERGY_ENTITY = os.environ.get("GLAISS_HA_PLUG_ENERGY",
                                       "sensor.mac_pro_summation_delivered")
HA_TIMEOUT = 4.0


def read_ha_token() -> Optional[str]:
    try:
        tok = HA_TOKEN_FILE.read_text(encoding="utf-8").strip()
        return tok or None
    except OSError:
        return None


def _ha_state_value(resp: Dict[str, Any]) -> tuple:
    """(float|None, last_updated_iso|None) from a GET /api/states/<id> body."""
    if not resp.get("ok") or not isinstance(resp.get("data"), dict):
        return None, None
    data = resp["data"]
    try:
        val = float(data.get("state"))
    except (TypeError, ValueError):
        val = None
    return val, data.get("last_updated")


async def ha_plug() -> Dict[str, Any]:
    """THE wall power for this box: the Zigbee smart plug "Mac Pro" in Home
    Assistant. Spec 2026-12-20: the plug reading is the ONLY power source —
    no estimates, no compensation, no in-box sensor math. `power_w` renders
    the tile; `energy_kwh` is the plug's own cumulative counter (already
    integrated), so cost folds take exact deltas, never W×Δt samples."""
    out: Dict[str, Any] = {"ok": False, "error": None, "power_w": None,
                           "energy_kwh": None, "power_age_s": None, "energy_age_s": None}
    token = read_ha_token()
    if not token:
        out["error"] = f"no HA token at {HA_TOKEN_FILE}"
        return out
    headers = {"Authorization": f"Bearer {token}"}
    pw, en = await asyncio.gather(
        http_json(f"{HA_URL}/api/states/{HA_PLUG_POWER_ENTITY}", headers=headers, timeout=HA_TIMEOUT),
        http_json(f"{HA_URL}/api/states/{HA_PLUG_ENERGY_ENTITY}", headers=headers, timeout=HA_TIMEOUT))
    w, w_iso = _ha_state_value(pw)
    kwh, k_iso = _ha_state_value(en)
    now = datetime.now(timezone.utc)
    for iso, key in ((w_iso, "power_age_s"), (k_iso, "energy_age_s")):
        if iso:
            try:
                out[key] = round((now - datetime.fromisoformat(iso.replace("Z", "+00:00"))).total_seconds(), 1)
            except ValueError:
                pass
    out["power_w"] = w
    out["energy_kwh"] = kwh
    errs = [e.get("error") for e in (pw, en) if not e.get("ok")]
    if w is None and kwh is None:
        out["error"] = errs[0] if errs else "plug entities unreadable"
        return out
    out["ok"] = True
    if errs:
        out["partial_error"] = errs[0]
    return out


async def engine_metrics(port: Optional[int], api_key: Optional[str] = None,
                         unit: Optional[str] = None) -> Dict[str, Any]:
    """Token speed straight from the loaded engine.

    This is the ONLY token-speed source: the console never sits in the request
    path (the waitroom door at :8080 is the single proxy), so it cannot observe
    traffic itself.

    Mainline llama.cpp (llama-q4) has no JSON /metrics — its endpoint is
    Prometheus text AND needs a `--metrics` flag the unit deliberately does
    not set. Its GET /slots is always on and carries the same live truth
    (per-slot prompt processed/total, decoded tokens), so those units are
    normalized from /slots instead (Spec 2026-12-01: every model's card shows
    the same info).
    """
    if not port:
        return {"ok": False, "error": "no engine port for the loaded model", "decode_tps": None, "prefill_tps": None}
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else None
    if unit in SLOTS_UNITS:
        global SLOTS_RATE_PREV, SLOTS_CUM
        resp = await http_json(f"http://127.0.0.1:{port}/slots", headers=headers, timeout=ENGINE_METRICS_TIMEOUT)
        if not resp.get("ok"):
            err = resp.get("error")
            out = dict(SLOTS_IDLE)
            out["error"] = err if isinstance(err, str) else json.dumps(err)[:200]
            return out
        key = str(unit)
        parsed, SLOTS_RATE_PREV, cum = parse_slots_metrics(
            resp.get("data"), SLOTS_RATE_PREV, time.time(), SLOTS_CUM.get(key))
        SLOTS_CUM[key] = cum
        return parsed
    if unit in NINFER_UNITS:
        # NInfer serves Prometheus TEXT, not JSON — full-body fetch; /slots
        # rides along for the in-flight request's prompt TOTAL (the only
        # per-request field the engine exposes while busy).
        mresp, sresp = await asyncio.gather(
            http_text(f"http://127.0.0.1:{port}/metrics", headers=headers,
                      timeout=ENGINE_METRICS_TIMEOUT),
            http_json(f"http://127.0.0.1:{port}/slots", headers=headers,
                      timeout=ENGINE_METRICS_TIMEOUT))
        if not mresp.get("ok"):
            out: Dict[str, Any] = dict(_SLOTS_BASE)
            err = mresp.get("error")
            out["error"] = err if isinstance(err, str) else json.dumps(err)[:200]
            return out
        key = str(unit)
        parsed, new_state = parse_ninfer_metrics(
            mresp.get("data"), NINFER_STATE.get(key), time.time(),
            slots=sresp.get("data") if sresp.get("ok") else None)
        NINFER_STATE[key] = new_state
        return parsed
    resp = await http_json(f"http://127.0.0.1:{port}/metrics", headers=headers, timeout=ENGINE_METRICS_TIMEOUT)
    parsed = parse_engine_metrics(resp.get("data") if resp.get("ok") else None)
    if not resp.get("ok"):
        err = resp.get("error")
        parsed["error"] = err if isinstance(err, str) else json.dumps(err)[:200]
    return parsed


def read_llama_swap_key() -> Optional[str]:
    """Return first llama-swap api key from the existing llpc config."""
    try:
        in_keys = False
        for line in MPU_CONFIG_YAML.read_text().splitlines():
            if line.strip().startswith("apiKeys:"):
                in_keys = True
                continue
            if in_keys and re.match(r"^\s{2,}", line):
                if not line.strip().startswith("-"):
                    break
                m = re.match(r"^\s*-\s*[\"']?([^\"'#]+)", line)
                if m:
                    return m.group(1).strip()
            elif in_keys and line and not line.startswith(" "):
                break
    except Exception:
        return None
    return None


def read_last_swap() -> Optional[float]:
    try:
        value = float(DEFAULT_LASTSWAP_FILE.read_text().strip())
        return value or None
    except Exception:
        return None


def read_text_file(path: Path) -> Optional[str]:
    try:
        return path.read_text().strip() or None
    except Exception:
        return None


def read_json_file(path: Path) -> Optional[Any]:
    try:
        return json.loads(path.read_text())
    except Exception:
        return None


async def registry_models() -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
    if not MPU_MODELS_PY.exists():
        return None, f"registry missing: {MPU_MODELS_PY}"
    rc, out, err = await run_cmd([sys.executable, str(MPU_MODELS_PY)], timeout=5)
    if rc != 0:
        return None, err or out
    try:
        data = json.loads(out)
        return data.get("models", []), None
    except Exception as exc:
        return None, f"registry JSON parse failed: {exc}"


def registry_models_sync() -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
    if not MPU_MODELS_PY.exists():
        return None, f"registry missing: {MPU_MODELS_PY}"
    try:
        proc = subprocess.run([sys.executable, str(MPU_MODELS_PY)], capture_output=True, text=True, timeout=5)
    except Exception as exc:
        return None, str(exc)
    if proc.returncode != 0:
        return None, proc.stderr or proc.stdout
    try:
        data = json.loads(proc.stdout)
        return data.get("models", []), None
    except Exception as exc:
        return None, f"registry JSON parse failed: {exc}"


def resolve_registry_model(models: Iterable[Dict[str, Any]], value: str) -> Optional[Dict[str, Any]]:
    needle = (value or "").casefold()
    for m in models:
        if (m.get("name") or "").casefold() == needle:
            return m
        aliases = [str(x).casefold() for x in (m.get("aliases") or [])]
        if needle in aliases or (m.get("unit") or "").casefold() == needle:
            return m
    return None


async def systemctl_show(unit: str) -> Dict[str, str]:
    rc, out, _ = await run_cmd(
        [
            "systemctl",
            "show",
            unit,
            "-p", "Id",
            "-p", "LoadState",
            "-p", "ActiveState",
            "-p", "SubState",
            "-p", "UnitFileState",
            "-p", "MainPID",
            "-p", "ControlGroup",
            "-p", "ExecMainStartTimestamp",
            "-p", "ExecMainExitTimestamp",
            "-p", "ExecMainCode",
            "-p", "ExecMainStatus",
            "-p", "Result",
            "-p", "NRestarts",
        ],
        timeout=5,
    )
    if rc != 0:
        return {"Error": out or f"systemctl rc={rc}"}
    parsed: Dict[str, str] = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            parsed[k] = v
    return parsed


def unit_cgroup_pids(control_group: Optional[str]) -> List[int]:
    if not control_group:
        return []
    p = Path("/sys/fs/cgroup") / control_group.lstrip("/") / "cgroup.procs"
    try:
        return [int(x) for x in p.read_text().split()]
    except Exception:
        return []


async def unit_active_states(units: List[str]) -> Dict[str, str]:
    """ActiveState per unit, one parallel systemctl pass.

    'failed' is the crash signal (issue #8): the engine unit died on its own
    — an exit the operator did not ask for. 'inactive' just means unloaded,
    'activating' is booting; neither is a crash.
    """
    uniq = [u for u in dict.fromkeys(units or []) if u]
    shows = await asyncio.gather(*(systemctl_show(u) for u in uniq))
    return {u: (s.get("ActiveState") or "unknown") for u, s in zip(uniq, shows)}


def find_process_pids_by_comm(comm: str, parent_unit: Optional[str] = None) -> List[int]:
    pids = []
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            if (proc / "comm").read_text().strip() == comm:
                pid = int(proc.name)
                if parent_unit:
                    try:
                        cgroup = (proc / "cgroup").read_text()
                        if parent_unit not in cgroup:
                            continue
                    except Exception:
                        continue
                pids.append(pid)
        except Exception:
            continue
    return pids


def proc_summary(pids: List[int]) -> Dict[str, Any]:
    rss_kib = 0
    cpu_jiffies = 0
    threads = 0
    names: List[str] = []
    for pid in pids:
        try:
            stat = (Path("/proc") / str(pid) / "stat").read_text()
            # comm may contain spaces and parentheses: fields after ')'.
            after = stat.split(") ", 1)[1].split()
            rss_pages = int(after[19]) if len(after) > 19 else 0
            utime = int(after[11]) if len(after) > 11 else 0
            stime = int(after[12]) if len(after) > 12 else 0
            rss_kib += rss_pages * PAGE_SIZE // 1024
            cpu_jiffies += utime + stime
            try:
                names.append((Path("/proc") / str(pid) / "comm").read_text().strip())
            except Exception:
                pass
            try:
                for line in (Path("/proc") / str(pid) / "status").read_text().splitlines():
                    if line.startswith("Threads:"):
                        threads += int(line.split()[1])
                        break
            except Exception:
                pass
        except Exception:
            continue
    return {
        "pid_count": len(pids),
        "rss_mib": round(rss_kib / 1024.0, 1),
        "cpu_jiffies": cpu_jiffies,
        "threads": threads,
        "comm": names[0] if names else None,
    }


async def nvidia_query() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Optional[str]]:
    rc, out, err = await run_cmd(
        [
            "nvidia-smi",
            "--query-gpu=index,name,power.draw,utilization.gpu,memory.used,memory.total,temperature.gpu,fan.speed",
            "--format=csv,noheader,nounits",
        ],
        timeout=3,
    )
    if rc != 0:
        return [], [], err or out
    gpus = []
    for row in csv.DictReader(io.StringIO(out), fieldnames=[
        "index", "name", "power_draw_w", "util_gpu_percent",
        "memory_used_mib", "memory_total_mib", "temperature_c", "fan_percent",
    ]):
        row = {k: v.strip() if v else v for k, v in row.items()}
        try:
            row["power_draw_w"] = float(row.get("power_draw_w", 0) or 0)
        except Exception:
            row["power_draw_w"] = None
        for key in ["util_gpu_percent", "memory_used_mib", "memory_total_mib", "temperature_c", "fan_percent"]:
            try:
                row[key] = float(row.get(key, 0) or 0)
            except Exception:
                row[key] = None
        gpus.append(row)
    rc2, out2, _ = await run_cmd(
        ["nvidia-smi", "--query-compute-apps=pid,process_name,used_memory", "--format=csv,noheader,nounits"],
        timeout=3,
    )
    apps = []
    if rc2 == 0:
        for row in csv.DictReader(io.StringIO(out2), fieldnames=["pid", "process_name", "used_memory_mib"]):
            try:
                apps.append({
                    "pid": int(row["pid"]),
                    "process_name": row.get("process_name"),
                    "used_memory_mib": float(row.get("used_memory_mib") or 0),
                })
            except Exception:
                continue
    return gpus, apps, err if rc != 0 else None


def nvidia_gpu_cards(gpus: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Map nvidia-smi rows into the same shape as the engine's hardware.gpus."""
    cards: List[Dict[str, Any]] = []
    for g in gpus or []:
        try:
            index = int(g.get("index") or 0)
        except Exception:
            index = 0
        cards.append({
            "index": index,
            "name": g.get("name"),
            "util_percent": g.get("util_gpu_percent"),
            "temp_c": g.get("temperature_c"),
            "power_w": round(float(g["power_draw_w"]), 1) if isinstance(g.get("power_draw_w"), (int, float)) else None,
            "mem_used_mib": g.get("memory_used_mib"),
            "mem_total_mib": g.get("memory_total_mib"),
        })
    return cards


def parse_comfy_workload(stats: Any, queue: Any) -> Dict[str, Any]:
    """Normalize ComfyUI's /system_stats + /queue into one workload block."""
    out = {
        "ok": False, "error": "no comfy payload",
        "running": 0, "pending": 0, "running_prompt_id": None,
        "devices": [], "ram_free_mib": None,
    }
    if not isinstance(stats, dict) and not isinstance(queue, dict):
        return out
    if isinstance(queue, dict):
        running = queue.get("queue_running") or []
        pending = queue.get("queue_pending") or []
        out["running"] = len(running) if isinstance(running, list) else 0
        out["pending"] = len(pending) if isinstance(pending, list) else 0
        if running:
            first = running[-1]
            if isinstance(first, (list, tuple)) and len(first) > 1:
                out["running_prompt_id"] = first[1]
            elif isinstance(first, dict):
                out["running_prompt_id"] = first.get("prompt_id") or first.get("id")
    devices: List[Dict[str, Any]] = []
    if isinstance(stats, dict):
        for d in stats.get("devices") or []:
            if not isinstance(d, dict):
                continue
            vt = d.get("vram_total")
            vf = d.get("vram_free")
            devices.append({
                "name": d.get("name"),
                "type": d.get("type"),
                "vram_total_mib": round(float(vt) / 1048576.0, 1) if isinstance(vt, (int, float)) else None,
                "vram_free_mib": round(float(vf) / 1048576.0, 1) if isinstance(vf, (int, float)) else None,
            })
        system = stats.get("system") or {}
        rf = system.get("ram_free")
        if isinstance(rf, (int, float)):
            out["ram_free_mib"] = round(float(rf) / 1048576.0, 1)
    out["devices"] = devices
    out["ok"] = bool(isinstance(queue, dict) or isinstance(stats, dict))
    if out["ok"]:
        out["error"] = None
    return out


async def comfy_workload(port: int = 8188) -> Dict[str, Any]:
    """Query the ComfyUI server only when the media engine holds the slot."""
    base = f"http://127.0.0.1:{port}"
    stats = await http_json(f"{base}/system_stats", timeout=3)
    queue = await http_json(f"{base}/queue", timeout=3)
    if not stats.get("ok") and not queue.get("ok"):
        return {"ok": False, "error": stats.get("error") or queue.get("error"),
                "running": 0, "pending": 0, "running_prompt_id": None,
                "devices": [], "ram_free_mib": None}
    return parse_comfy_workload(stats.get("data"), queue.get("data"))


def parse_meminfo() -> Dict[str, float]:
    mem = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if ":" not in line:
                continue
            key, rest = line.split(":", 1)
            mem[key] = int(rest.strip().split()[0]) * 1024
    except Exception:
        return {}
    total = mem.get("MemTotal", 0)
    available = mem.get("MemAvailable", mem.get("MemFree", 0))
    return {
        "total_bytes": total,
        "available_bytes": available,
        "used_bytes": max(0, total - available),
        "free_bytes": mem.get("MemFree", 0),
        "swap_total_bytes": mem.get("SwapTotal", 0),
        "swap_used_bytes": max(0, mem.get("SwapTotal", 0) - mem.get("SwapFree", 0)),
    }


def proc_stat_cpu() -> Tuple[float, Dict[str, Any]]:
    ts = time.time()
    try:
        first = Path("/proc/stat").read_text().splitlines()[0]
        parts = first.split()[1:]
        vals = [int(x) for x in parts]
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        total = sum(vals)
        return ts, {"idle": idle, "total": total}
    except Exception:
        return ts, {"idle": 0, "total": 0}


def loadavg() -> List[float]:
    try:
        return [float(x) for x in Path("/proc/loadavg").read_text().split()[:3]]
    except Exception:
        return []


async def rapl_energy() -> Tuple[Dict[str, int], Dict[str, int], Optional[str]]:
    cmd = ["sudo", "-n", sys.executable, str(RAPL_SAMPLE_SCRIPT)]
    rc, out, err = await run_cmd(cmd, timeout=3)
    if rc != 0:
        # Fallback direct read; works only where permissions allow it.
        result = {}
        maxes = {}
        import glob
        for path in glob.glob("/sys/class/powercap/intel-rapl:*/energy_uj") + glob.glob("/sys/class/powercap/intel-rapl:*:*/energy_uj"):
            try:
                result[path] = int(Path(path).read_text().strip())
                max_path = Path(path).with_name("max_energy_range_uj")
                maxes[path] = int(max_path.read_text().strip()) if max_path.exists() else 0
            except Exception:
                continue
        if result:
            return result, maxes, None
        return {}, {}, (err or out).strip() or "unavailable"
    try:
        data = json.loads(out)
        return (
            {d["path"]: int(d["energy_uj"]) for d in data if d.get("path")},
            {d["path"]: int(d.get("max_energy_range_uj") or 0) for d in data if d.get("path")},
            None,
        )
    except Exception as exc:
        return {}, {}, f"RAPL parse failed: {exc}"


def read_waitroom_fallback() -> Dict[str, Any]:
    desired = read_text_file(DEFAULT_SWAP_DESIRED_FILE)
    return {
        "loaded_model": read_text_file(DEFAULT_LASTMODEL_FILE),
        "intent": read_json_file(DEFAULT_INTENT_FILE),
        "last_model": read_text_file(DEFAULT_LASTMODEL_FILE),
        "desired_unit": desired,
        "comfy_claimed": desired == "comfyui",
        "last_swap_unix": read_last_swap(),
        "lock": read_lock(),
        "manual_control": read_manual(),
        "source": "files",
    }


@dataclass
class CollectorCache:
    cpu_prev: Tuple[float, Dict[str, Any]] | None = None
    rapl_prev: Tuple[float, Dict[str, int]] | None = None
    service_cpu_prev: Dict[str, Tuple[float, int]] = field(default_factory=dict)

    def cpu_percent(self) -> Optional[float]:
        ts, cur = proc_stat_cpu()
        prev = self.cpu_prev
        self.cpu_prev = (ts, cur)
        if not prev:
            return None
        old_ts, old = prev
        dt = ts - old_ts
        dtotal = cur.get("total", 0) - old.get("total", 0)
        didle = cur.get("idle", 0) - old.get("idle", 0)
        if dt <= 0 or dtotal <= 0:
            return None
        return round(max(0.0, min(100.0, (1.0 - didle / dtotal) * 100.0)), 1)

    def rapl_power_w(self) -> Tuple[Optional[float], Optional[str]]:
        energies, maxes, err = rapl_energy_nowait() if False else ({}, {}, None)  # type: ignore
        return None, err


async def rapl_power_w(cache: CollectorCache) -> Tuple[Optional[float], Optional[str], List[Dict[str, Any]]]:
    energies, maxes, err = await rapl_energy()
    ts = time.time()
    prev = cache.rapl_prev
    cache.rapl_prev = (ts, energies)
    if not energies:
        return None, err or "no RAPL domains", []
    if not prev:
        return None, err or "waiting for second RAPL sample", [{"path": k, "energy_uj": v} for k, v in energies.items()]
    old_ts, old_energies = prev
    dt = max(0.001, ts - old_ts)
    total_uj = 0.0
    domains = []
    for path, value in energies.items():
        old = old_energies.get(path)
        if old is None:
            continue
        delta = value - old
        max_range = maxes.get(path) or 0
        if delta < 0 and max_range:
            delta += max_range
        if delta < 0:
            continue
        total_uj += delta
        domains.append({"path": path, "watts": round(delta / 1_000_000 / dt, 2)})
    watts = total_uj / 1_000_000 / dt if total_uj else None
    return (round(watts, 2) if watts is not None else None), err, domains


def rapl_energy_nowait():
    raise RuntimeError("unused")


async def waitroom_snapshot() -> Dict[str, Any]:
    state = await http_json(f"{WAITROOM_URL}/state", timeout=3)
    if state.get("ok") and isinstance(state.get("data"), dict):
        data = dict(state["data"])
        data["source"] = "waitroom/state"
        return data
    queue = await http_json(f"{WAITROOM_URL}/queue", timeout=3)
    if queue.get("ok") and isinstance(queue["data"], dict):
        data = dict(read_waitroom_fallback())
        data.update(queue["data"])
        data["loaded_model"] = queue["data"].get("loaded") or data.get("loaded_model")
        data["source"] = "waitroom/queue+files"
        return data
    data = read_waitroom_fallback()
    data["error"] = state.get("error") or queue.get("error") or "waitroom unreachable"
    return data


def waitroom_snapshot_sync() -> Dict[str, Any]:
    state = http_json_sync(f"{WAITROOM_URL}/state", timeout=3)
    if state.get("ok") and isinstance(state.get("data"), dict):
        data = dict(state["data"])
        data["source"] = "waitroom/state"
        return data
    queue = http_json_sync(f"{WAITROOM_URL}/queue", timeout=3)
    if queue.get("ok") and isinstance(queue["data"], dict):
        data = dict(read_waitroom_fallback())
        data.update(queue["data"])
        data["loaded_model"] = queue["data"].get("loaded") or data.get("loaded_model")
        data["source"] = "waitroom/queue+files"
        return data
    data = read_waitroom_fallback()
    data["error"] = state.get("error") or queue.get("error") or "waitroom unreachable"
    return data


async def llama_swap_running() -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    key = read_llama_swap_key()
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    result = await http_json(f"{LLAMA_SWAP_URL}/running", headers=headers, timeout=3)
    if result.get("ok"):
        return result.get("data"), None
    return None, result.get("error") or str(result)


def llama_swap_running_sync() -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    key = read_llama_swap_key()
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    result = http_json_sync(f"{LLAMA_SWAP_URL}/running", headers=headers, timeout=3)
    if result.get("ok"):
        return result.get("data"), None
    return None, result.get("error") or str(result)


async def service_row(
    display: str,
    canonical: Optional[str],
    label: Optional[str],
    cache: CollectorCache,
    nvidia_apps: List[Dict[str, Any]],
    logs: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    now = time.time()
    if canonical is None:
        pids = find_process_pids_by_comm("llama-server", parent_unit="llama-q4")
        summary = proc_summary(pids)
        vram = sum(a.get("used_memory_mib", 0) for a in nvidia_apps if a.get("pid") in pids)
        return {
            "display": display,
            "unit": None,
            "display_label": label,
            "kind": "synthetic",
            "state": "process-active" if pids else "inactive",
            "main_pid": pids[0] if pids else 0,
            "pids": pids,
            "rss_mib": summary.get("rss_mib", 0),
            "cpu_percent": None,
            "threads": summary.get("threads", 0),
            "vram_mib": vram,
            "logs": logs or {},
            "updated_at": now,
        }
    show = await systemctl_show(canonical)
    pids = unit_cgroup_pids(show.get("ControlGroup"))
    main_pid = int(show.get("MainPID") or 0)
    if main_pid and main_pid not in pids:
        pids.insert(0, main_pid)
    summary = proc_summary(pids)
    prev = cache.service_cpu_prev.get(canonical)
    cache.service_cpu_prev[canonical] = (now, int(summary.get("cpu_jiffies") or 0))
    cpu_percent = None
    if prev:
        old_ts, old_cpu = prev
        dt = max(0.001, now - old_ts)
        delta = int(summary.get("cpu_jiffies") or 0) - old_cpu
        if delta >= 0:
            cpu_percent = round(max(0.0, (delta / CLK_TCK / dt) * 100.0), 1)
    vram = sum(a.get("used_memory_mib", 0) for a in nvidia_apps if a.get("pid") in pids)
    return {
        "display": display,
        "unit": canonical,
        "display_label": label,
        "kind": "systemd",
        "state": show.get("ActiveState", "unknown"),
        "sub_state": show.get("SubState"),
        "load_state": show.get("LoadState"),
        "unit_file_state": show.get("UnitFileState"),
        "main_pid": main_pid,
        "pids": pids[:20],
        "control_group": show.get("ControlGroup"),
        "exec_main_start": show.get("ExecMainStartTimestamp") or None,
        "exec_main_exit": show.get("ExecMainExitTimestamp") or None,
        "result": show.get("Result"),
        "restarts": int(show.get("NRestarts") or 0),
        "rss_mib": summary.get("rss_mib", 0),
        "cpu_percent": cpu_percent,
        "threads": summary.get("threads", 0),
        "vram_mib": vram,
        "port": MODEL_PORTS.get(canonical),
        "logs": logs or {},
        "updated_at": now,
    }

