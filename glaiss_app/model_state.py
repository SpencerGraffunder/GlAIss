"""Shared manual model-control state for GlAIss and llpc's model-waitroom.

This module is intentionally dependency-free so it can be imported by both the
GlAIss dashboard and the llpc-side ``~/llama-swap/model_control.py`` install
target.

Production semantics:

- ``model-lock.json`` means only the named catalog model may hold the GPU slot.
- ``manual-control.json`` means operator control is active and automatic model
  backstops should stand down until the suppression deadline passes.
- ``model-ondemand.json`` lists models that are OFF the on-demand path: the
  waitroom never loads them for a chat request, so a request naming one simply
  waits while requests for enabled models are admitted ahead of it. A manual
  load (console/CLI → ``swap-to.sh``) still works. Absent file = everything is
  on-demand, which is the default state of a fresh box.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

DEFAULT_HOME = Path("/home/graffunder")
DEFAULT_SWAP_DIR = Path(os.environ.get("MPU_SWAP_DIR", DEFAULT_HOME / "llama-swap"))
DEFAULT_STATE_DIR = Path(os.environ.get("MPU_STATE_DIR", DEFAULT_HOME / ".llama-swap"))

DEFAULT_LOCK_FILE = Path(
    os.environ.get("MODEL_LOCK_FILE", str(DEFAULT_STATE_DIR / "model-lock.json"))
)
DEFAULT_MANUAL_FILE = Path(
    os.environ.get("MANUAL_CONTROL_FILE", str(DEFAULT_STATE_DIR / "manual-control.json"))
)
DEFAULT_LASTSWAP_FILE = Path(
    os.environ.get("WAITROOM_LASTSWAP_FILE", str(DEFAULT_SWAP_DIR / "waitroom-last-swap"))
)
DEFAULT_INTENT_FILE = Path(
    os.environ.get("WAITROOM_INTENT_FILE", str(DEFAULT_SWAP_DIR / "waitroom-intent"))
)
DEFAULT_LASTMODEL_FILE = Path(
    os.environ.get("WAITROOM_LASTMODEL_FILE", str(DEFAULT_SWAP_DIR / "last-model"))
)
DEFAULT_SWAP_DESIRED_FILE = Path(
    os.environ.get("SWAP_DESIRED_FILE", str(DEFAULT_STATE_DIR / "swap-desired"))
)
DEFAULT_ONDEMAND_FILE = Path(
    os.environ.get("MODEL_ONDEMAND_FILE", str(DEFAULT_STATE_DIR / "model-ondemand.json"))
)
DEFAULT_SCHEDULE_FILE = Path(
    os.environ.get("MODEL_SCHEDULE_FILE", str(DEFAULT_STATE_DIR / "model-schedule.json"))
)
DEFAULT_TOKEN_STATS_FILE = Path(
    os.environ.get("MODEL_TOKEN_STATS_FILE", str(DEFAULT_STATE_DIR / "model-token-stats.json"))
)
DEFAULT_LOAD_TIMES_FILE = Path(
    os.environ.get("MODEL_LOAD_TIMES_FILE", str(DEFAULT_STATE_DIR / "model-load-times.json"))
)

DEFAULT_MANUAL_SUPPRESS_S = float(os.environ.get("MANUAL_CONTROL_SUPPRESS_S", "900"))


def _normalize_model(value: Optional[str]) -> str:
    return (value or "").strip().casefold()


def _now() -> float:
    return time.time()


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        with path.open() as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except FileNotFoundError:
        return None
    except Exception:
        return None


def _write_json_atomic(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(payload, f, indent=2, sort_keys=True)
            f.write("\n")
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _delete_if_exists(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        return


def read_lock(path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    return _read_json(path or DEFAULT_LOCK_FILE)


def read_manual(path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    data = _read_json(path or DEFAULT_MANUAL_FILE)
    if not data:
        return None
    suppress_until = data.get("suppress_backstops_until")
    if suppress_until is not None:
        try:
            if float(suppress_until) <= _now():
                data["suppress_backstops_until"] = None
                data["suppress_expired"] = True
        except Exception:
            data["suppress_backstops_until"] = None
    return data


def lock_conflict(
    requested_model: Optional[str],
    locked_model: Optional[str] = None,
    lock: Optional[Dict[str, Any]] = None,
) -> bool:
    lock = lock if lock is not None else read_lock()
    if not lock:
        return False
    locked_model = locked_model or lock.get("model")
    if not requested_model or not locked_model:
        return False
    return _normalize_model(requested_model) != _normalize_model(locked_model)


def lock_error_payload(lock: Optional[Dict[str, Any]] = None) -> Tuple[int, Dict[str, Any]]:
    lock = lock if lock is not None else read_lock()
    locked_model = (lock or {}).get("model") or "a manually locked model"
    return (
        409,
        {
            "error": {
                "type": "model_locked",
                "code": "model_locked",
                "message": (
                    f"{locked_model} is manually locked as loaded. "
                    "Unlock it before loading another model."
                ),
                "locked_model": locked_model,
            }
        },
    )


def read_on_demand(path: Optional[Path] = None) -> Dict[str, Any]:
    """The on-demand opt-out list: models the waitroom must not load on its own.

    Missing file / unreadable file = nobody is opted out. Only ``disabled`` is
    authoritative; the rest is provenance for the dashboard.
    """
    data = _read_json(path or DEFAULT_ONDEMAND_FILE) or {}
    disabled = [str(x).strip() for x in (data.get("disabled") or []) if str(x).strip()]
    return {
        "version": 1,
        "disabled": disabled,
        "updated_at": data.get("updated_at"),
        "updated_by": data.get("updated_by"),
    }


def on_demand_blocked(
    model: Optional[str],
    disabled: Optional[Any] = None,
    path: Optional[Path] = None,
) -> bool:
    """True when `model` (name or alias spelling) is off the on-demand path."""
    if not model:
        return False
    if disabled is None:
        disabled = read_on_demand(path)["disabled"]
    target = _normalize_model(model)
    return any(_normalize_model(d) == target for d in (disabled or []))


def set_model_on_demand(
    model: str,
    enabled: bool,
    *,
    path: Optional[Path] = None,
    by: str = "glaiss",
) -> Dict[str, Any]:
    """Opt a model in to (or out of) automatic on-demand loading."""
    if not (model or "").strip():
        raise ValueError("model required")
    current = read_on_demand(path)["disabled"]
    disabled = [d for d in current if _normalize_model(d) != _normalize_model(model)]
    if not enabled:
        disabled.append(model.strip())
    payload = {
        "version": 1,
        "disabled": sorted(disabled, key=str.casefold),
        "updated_at": _now(),
        "updated_by": by,
    }
    _write_json_atomic(path or DEFAULT_ONDEMAND_FILE, payload)
    return payload


def _parse_hhmm(value: Any) -> Optional[int]:
    """Parse a 24-hour HH:MM string into minutes after midnight."""
    try:
        hour, minute = str(value).strip().split(":")
        hour, minute = int(hour), int(minute)
    except Exception:
        return None
    if not (0 <= hour < 24 and 0 <= minute < 60):
        return None
    return hour * 60 + minute


def _clock_minutes(now: Optional[Any] = None) -> int:
    if now is None:
        dt = datetime.now()
    elif isinstance(now, datetime):
        dt = now
    else:
        dt = datetime.fromtimestamp(float(now))
    return dt.hour * 60 + dt.minute


def read_schedule(path: Optional[Path] = None) -> Dict[str, Dict[str, str]]:
    """Daily enabled windows per model, keyed by model name: {start, end} HH:MM."""
    data = _read_json(path or DEFAULT_SCHEDULE_FILE) or {}
    windows: Dict[str, Dict[str, str]] = {}
    for model, window in (data.get("windows") or {}).items():
        if not isinstance(window, dict):
            continue
        start = window.get("start")
        end = window.get("end")
        if _parse_hhmm(start) is None or _parse_hhmm(end) is None:
            continue
        windows[str(model).strip()] = {"start": str(start).strip(), "end": str(end).strip()}
    return windows


def schedule_allows(
    model: Optional[str],
    windows: Optional[Dict[str, Dict[str, str]]] = None,
    now: Optional[Any] = None,
) -> bool:
    """True when `model` is inside its daily enabled window (or has no window)."""
    if not model:
        return True
    windows = windows if windows is not None else read_schedule()
    target = _normalize_model(model)
    for key, window in windows.items():
        if _normalize_model(key) != target:
            continue
        start = _parse_hhmm(window.get("start"))
        end = _parse_hhmm(window.get("end"))
        if start is None or end is None:
            return True
        minute = _clock_minutes(now)
        if start <= end:
            return start <= minute < end
        # Overnight window such as 20:00-06:00.
        return minute >= start or minute < end
    return True


def set_model_schedule(
    model: str,
    start: Optional[str] = None,
    end: Optional[str] = None,
    *,
    path: Optional[Path] = None,
    by: str = "glaiss",
) -> Dict[str, Any]:
    """Set or clear a model's daily enabled window. Empty start/end clears it."""
    if not (model or "").strip():
        raise ValueError("model required")
    windows = read_schedule(path)
    key = next(
        (k for k in windows if _normalize_model(k) == _normalize_model(model)),
        model.strip(),
    )
    if not start and not end:
        windows.pop(key, None)
    else:
        if _parse_hhmm(start) is None or _parse_hhmm(end) is None:
            raise ValueError("start and end must be HH:MM")
        if _parse_hhmm(start) == _parse_hhmm(end):
            raise ValueError("start and end must differ")
        windows[key] = {"start": str(start).strip(), "end": str(end).strip()}
    payload = {
        "version": 1,
        "windows": dict(sorted(windows.items(), key=lambda item: item[0].casefold())),
        "updated_at": _now(),
        "updated_by": by,
    }
    _write_json_atomic(path or DEFAULT_SCHEDULE_FILE, payload)
    return payload


def read_load_times(path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    """Last observed load (activating -> active) per model unit."""
    data = _read_json(path or DEFAULT_LOAD_TIMES_FILE) or {}
    out: Dict[str, Dict[str, Any]] = {}
    for unit, row in (data.get("units") or {}).items():
        if isinstance(row, dict) and isinstance(row.get("seconds"), (int, float)):
            out[unit] = {"seconds": float(row["seconds"]), "at": row.get("at")}
    return out


def record_load_time(unit: str, seconds: float, at: float,
                     path: Optional[Path] = None) -> None:
    """Persist one observed load duration for a model unit."""
    p = path or DEFAULT_LOAD_TIMES_FILE
    data = _read_json(p) or {}
    raw_units = data.get("units")
    units = raw_units if isinstance(raw_units, dict) else {}
    units[unit] = {"seconds": round(float(seconds), 1), "at": at}
    _write_json_atomic(p, {"units": units})


def read_token_stats(path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    """All-time average speeds per model, accumulated by fold_engine_totals.

    avg_* are computed from lifetime token/time sums (survive engine restarts
    and console restarts); decode_tps/prefill_tps are the last observed live
    pair, kept for charts and tooltips.
    """
    data = _read_json(path or DEFAULT_TOKEN_STATS_FILE) or {}
    out: Dict[str, Dict[str, Any]] = {}
    for model, row in (data.get("models") or {}).items():
        if not isinstance(row, dict):
            continue
        cum = row.get("cum")
        if not isinstance(cum, dict):
            cum = {}
        last = row.get("last")
        if not isinstance(last, dict):
            last = {}
        # v1 rows stored only the last-observed pair; surface them as `last`
        # until the next fold upgrades the row in place.
        if not last and (row.get("decode_tps") is not None or row.get("prefill_tps") is not None):
            last = {"decode_tps": row.get("decode_tps"), "prefill_tps": row.get("prefill_tps")}
        entry = {
            "decode_tps": last.get("decode_tps"),
            "prefill_tps": last.get("prefill_tps"),
            "requests": cum.get("requests"),
            "updated_at": row.get("updated_at"),
        }
        entry.update(_averages(cum))
        entry.update(_cost_rates(row.get("cost")))
        out[str(model).strip()] = entry
    return out


# Electricity price for the cost tracker (Spec 2026-12-20: "$.13 per kWh").
PRICE_KWH_DEFAULT = 0.13


def price_kwh() -> float:
    try:
        return float(os.environ.get("GLAISS_PRICE_KWH", PRICE_KWH_DEFAULT))
    except ValueError:
        return PRICE_KWH_DEFAULT


def _cost_rates(cost_raw: Any) -> Dict[str, Optional[float]]:
    """API-style cost per MILLION tokens from measured energy only.

    Inputs are all measurements: the plug's Wh attributed to this model while
    its engine worked (`cost.wh`), the OBSERVED-window phase durations and
    token counts the fold keeps beside it (`cost.pms/dms/out` — deliberately
    NOT `cum`, which is seeded from the engine's whole run including time we
    never watched; dividing window energy by lifetime tokens would dilute the
    rates toward zero), plus the regression sums that split prompt-window
    time into fresh-compute vs cache-load per token. Prompt-window energy
    splits by the engine's measured phase durations; inside the prompt
    window, per-token time a/b (ms/token) comes from least squares over
    (fresh, cached) pairs — mixed windows are unavoidable, and this is the
    unbiased split of measured pairs. No idle baseline is subtracted, so
    these are upper bounds including the box's share of overhead while
    serving. $/M = J/token x 1e6 / 3.6e6 x price.
    """
    out: Dict[str, Optional[float]] = {
        "cost_wh": None, "cost_input_per_m": None,
        "cost_cached_per_m": None, "cost_output_per_m": None,
        "cost_price_kwh": price_kwh(),
    }
    if not isinstance(cost_raw, dict):
        return out

    def num(v: Any) -> float:
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0

    wh = num(cost_raw.get("wh"))
    pms = num(cost_raw.get("pms"))
    dms = num(cost_raw.get("dms"))
    out_tokens = num(cost_raw.get("out"))
    if wh <= 0:
        return out
    out["cost_wh"] = round(wh, 3)
    if (pms + dms) <= 0:
        # Energy banked but no phase time observed yet (live-busy-only
        # windows): show the Wh, but a rate would be a guess — show none.
        return out
    price = price_kwh()

    def dollars_per_m(j_per_token: float) -> float:
        return j_per_token * 1e6 / 3.6e6 * price

    if dms > 0 and out_tokens > 0:
        wh_decode = wh * dms / (pms + dms)
        out["cost_output_per_m"] = round(dollars_per_m(wh_decode * 3600.0 / out_tokens), 4)
    if pms > 0:
        wh_prompt = wh * pms / (pms + dms)
        j_per_ms = wh_prompt * 3600.0 / pms          # Wh->J over measured ms
        nn, nr, rr = num(cost_raw.get("nn")), num(cost_raw.get("nr")), num(cost_raw.get("rr"))
        np_, rp = num(cost_raw.get("np")), num(cost_raw.get("rp"))
        det = nn * rr - nr * nr
        if det > 1e-9 and rr > 0:
            a = (np_ * rr - rp * nr) / det           # ms per fresh token
            b = (rp * nn - np_ * nr) / det           # ms per cached token
        elif nn > 0:
            a, b = np_ / nn, 0.0                     # only fresh windows seen
        elif rr > 0:
            a = b = rp / rr                          # only cached windows seen
        else:
            a = b = 0.0
        a, b = max(a, 0.0), max(b, 0.0)
        if a > 0:
            out["cost_input_per_m"] = round(dollars_per_m(a * j_per_ms), 4)
        if b > 0:
            out["cost_cached_per_m"] = round(dollars_per_m(b * j_per_ms), 4)
    return out


def _averages(cum: Dict[str, Any]) -> Dict[str, Optional[float]]:
    """All-time means from cumulative sums: tokens per second over all measured
    time. prefill counts only the tokens actually read (cache-reused tokens
    never enter prompt_ms, so this is the recompute rate the engine itself
    reports); decode counts generated tokens over decode time."""
    def mean(tokens: Any, ms: Any) -> Optional[float]:
        try:
            t, m = float(tokens), float(ms)
        except (TypeError, ValueError):
            return None
        return t / (m / 1000.0) if m > 0 and t >= 0 else None
    return {
        "avg_decode_tps": mean(cum.get("out_tokens"), cum.get("decode_ms")),
        "avg_prefill_tps": mean(cum.get("prompt_read"), cum.get("prompt_ms")),
    }


# Totals the engine counts for its whole process (both engine kinds use these
# names; "since" is the process start and identifies the run).
_TOTAL_COUNTERS = ("requests", "prompt_tokens", "reused", "output_tokens", "prompt_ms", "decode_ms")

# Zigbee plug report period (~60 s) plus slack: energy a poll window reports
# may cover work that finished up to this long ago (see fold_engine_totals).
PLUG_LAG_S = 90.0


def fold_engine_totals(
    model: Optional[str],
    totals: Optional[Dict[str, Any]],
    live_pair: Optional[Dict[str, Any]] = None,
    *,
    energy_wh: float = 0.0,
    live_busy: bool = False,
    path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Fold the engine's lifetime counters into the model's all-time sums.

    Called every poll with the loaded engine's /metrics `totals`. We store the
    last raw snapshot per engine run (`engine`, keyed by its `since` stamp) and
    add only the delta since the previous poll, so the sums grow once per token
    no matter how often we poll. A different `since`, a counter that went
    backwards, or no stored snapshot means this engine run has never been
    folded: the whole run counts as the baseline (this is how a model already
    serving for days gets a meaningful average the first time we look). The
    few seconds of a crashed engine's output between the last fold and its
    death are lost by design; the reset button zeroes a model's sums.

    ENERGY (Spec 2026-12-20): `energy_wh` is the smart plug's own kWh-counter
    delta for this poll window — already integrated, no W×t guesswork. It is
    attributed to this model ONLY when the engine actually worked this window
    (counter delta or a live request through the door), so idle-but-loaded
    time costs nothing and NO baseline is subtracted: measured plug energy,
    served tokens, no compensation. The baseline fold (first sight of a run)
    takes NO energy — its "delta" is the whole past lifetime, not this window.
    While at it, the fold accumulates least-squares sums regressing the
    engine-reported prompt_ms on (fresh tokens, cached tokens) — pure
    arithmetic over measured pairs — which lets the reader split the measured
    prompt-window energy into API-style fresh-input vs cached-input rates.
    """
    if not model or not isinstance(totals, dict) or totals.get("requests") is None:
        return {}

    def num(v: Any) -> float:
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0

    t = {k: num(totals.get(k)) for k in _TOTAL_COUNTERS}
    since = totals.get("since")
    data = _read_json(path or DEFAULT_TOKEN_STATS_FILE) or {}
    raw_models = data.get("models")
    models = raw_models if isinstance(raw_models, dict) else {}
    row = models.get(model)
    if not isinstance(row, dict):
        row = {}
    prev = row.get("engine")
    if not isinstance(prev, dict):
        prev = None
    same_run = bool(prev) and prev.get("since") == since and not any(t[k] < num(prev.get(k)) for k in _TOTAL_COUNTERS)
    if same_run and prev is not None:
        delta = {k: t[k] - num(prev.get(k)) for k in _TOTAL_COUNTERS}
    else:
        delta = dict(t)  # first sight of this engine run: take its whole lifetime
    cum = row.get("cum")
    if not isinstance(cum, dict):
        cum = {}
    cum["requests"] = num(cum.get("requests")) + delta["requests"]
    cum["prompt_read"] = num(cum.get("prompt_read")) + max(0.0, delta["prompt_tokens"] - delta["reused"])
    cum["prompt_ms"] = num(cum.get("prompt_ms")) + max(0.0, delta["prompt_ms"])
    cum["out_tokens"] = num(cum.get("out_tokens")) + max(0.0, delta["output_tokens"])
    cum["decode_ms"] = num(cum.get("decode_ms")) + max(0.0, delta["decode_ms"])
    row["cum"] = cum
    row["engine"] = {"since": since, **t}
    if live_pair:
        last = row.get("last")
        if not isinstance(last, dict):
            last = {}
        for key in ("decode_tps", "prefill_tps"):
            if live_pair.get(key) is not None:
                last[key] = float(live_pair[key])
        row["last"] = last
    # --- cost fold: plug energy + time-vs-tokens regression sums ------------
    if same_run:
        cost = row.get("cost")
        if isinstance(cost, dict) and "pms" not in cost:
            # LEGACY (2026-12-20 first cut): wh banked before the observed-
            # window sums existed — energy with no paired phase times would
            # inflate every rate. Drop it and start the cost fresh; speed
            # history (cum) is untouched.
            cost = None
        if not isinstance(cost, dict):
            cost = {k: 0.0 for k in ("wh", "nn", "nr", "rr", "np", "rp",
                                     "pms", "dms", "out")}
        worked = (delta["requests"] > 0 or delta["prompt_ms"] > 0
                  or delta["decode_ms"] > 0 or delta["output_tokens"] > 0
                  or delta["prompt_tokens"] > 0 or delta["reused"] > 0 or live_busy)
        if worked:
            cost["last_work_ts"] = _now()
        # The zigbee plug reports energy ~once a minute in 5-10 Wh steps, so
        # the kWh delta of a worked burst usually APPEARS slightly after the
        # work. Charge a window's plug energy when this model worked in it OR
        # within the last PLUG_LAG_S (one report period + slack): still the
        # plug's own real energy, just attributed to the model that actually
        # caused it instead of dropped on the floor. Deeper idle stays free.
        recent_work = (_now() - num(cost.get("last_work_ts"))) <= PLUG_LAG_S
        if (worked or recent_work) and isinstance(energy_wh, (int, float)) and energy_wh > 0:
            cost["wh"] += float(energy_wh)
        d_read = max(0.0, delta["prompt_tokens"] - delta["reused"])
        d_reused = max(0.0, delta["reused"])
        d_pms = max(0.0, delta["prompt_ms"])
        d_dms = max(0.0, delta["decode_ms"])
        d_out = max(0.0, delta["output_tokens"])
        # OBSERVED-window sums, deliberately separate from `cum`: cum is
        # seeded from the engine's whole run (including time before we were
        # watching), while cost.wh covers only what we measured. Rates divide
        # the two, so both sides must cover the SAME period — the cost-local
        # sums are that period.
        cost["pms"] = num(cost.get("pms")) + d_pms
        cost["dms"] = num(cost.get("dms")) + d_dms
        cost["out"] = num(cost.get("out")) + d_out
        if d_pms > 0 and (d_read > 0 or d_reused > 0):
            # Δp = a·fresh + b·cached  (a,b are ms/token) — normal equations
            cost["nn"] += d_read * d_read
            cost["nr"] += d_read * d_reused
            cost["rr"] += d_reused * d_reused
            cost["np"] += d_read * d_pms
            cost["rp"] += d_reused * d_pms
        row["cost"] = cost
    row["updated_at"] = _now()
    models[model] = row
    payload = {"version": 2, "models": models, "updated_at": _now()}
    _write_json_atomic(path or DEFAULT_TOKEN_STATS_FILE, payload)
    return payload


def reset_model_stats(model: Optional[str], *, path: Optional[Path] = None) -> bool:
    """Zero a model's all-time sums and last speeds (the Models-tab reset button).

    A reset means RESET (Spec 2026-12-13): averages must restart from requests
    AFTER the reset. The raw per-run engine snapshot is deliberately KEPT —
    the live engine has already counted everything since its `since` stamp, and
    a fold that finds no snapshot takes the engine's WHOLE lifetime as its
    baseline, which would fold every pre-reset request straight back in (that
    was the old bug: the delete-everything reset "kept some recent results").
    A genuinely new engine run after the reset still baselines its own
    lifetime, by the fold's documented rule."""
    if not model:
        return False
    data = _read_json(path or DEFAULT_TOKEN_STATS_FILE) or {}
    raw_models = data.get("models")
    models = raw_models if isinstance(raw_models, dict) else {}
    row = models.get(model)
    if not isinstance(row, dict):
        return False
    cleared = (bool(row.get("cum")) or bool(row.get("last"))
               or row.get("decode_tps") is not None
               or row.get("prefill_tps") is not None)
    if not cleared:
        return False                       # nothing to forget
    engine = row.get("engine")
    models[model] = {"engine": engine} if isinstance(engine, dict) else {}
    _write_json_atomic(path or DEFAULT_TOKEN_STATS_FILE, {"version": 2, "models": models, "updated_at": _now()})
    return True


def is_backstop_suppressed(
    lock: Optional[Dict[str, Any]] = None,
    manual: Optional[Dict[str, Any]] = None,
    now: Optional[float] = None,
) -> bool:
    now = now if now is not None else _now()
    if lock is None:
        lock = read_lock()
    if manual is None:
        manual = read_manual()
    if lock:
        return True
    if not manual:
        return False
    if manual.get("mode") == "manual":
        suppress_until = manual.get("suppress_backstops_until")
        try:
            if suppress_until is None or float(suppress_until) > now:
                return True
        except Exception:
            return True
    return False


def control_snapshot() -> Dict[str, Any]:
    return {"lock": read_lock(), "manual_control": read_manual()}


def write_lock(
    model: str,
    *,
    unit: str = "",
    kind: str = "text",
    reason: str = "",
    path: Optional[Path] = None,
    by: str = "glaiss",
) -> Dict[str, Any]:
    payload = {
        "version": 1,
        "model": model,
        "unit": unit,
        "kind": kind,
        "locked_at": _now(),
        "locked_by": by,
        "reason": reason,
    }
    _write_json_atomic(path or DEFAULT_LOCK_FILE, payload)
    return payload


def clear_lock(path: Optional[Path] = None) -> None:
    _delete_if_exists(path or DEFAULT_LOCK_FILE)


def write_manual(
    *,
    mode: str = "manual",
    suppress_s: Optional[float] = DEFAULT_MANUAL_SUPPRESS_S,
    lock_model: Optional[str] = None,
    updated_by: str = "glaiss",
    path: Optional[Path] = None,
) -> Dict[str, Any]:
    now = _now()
    suppress_until = now + suppress_s if suppress_s and suppress_s > 0 else None
    payload = {
        "version": 1,
        "mode": mode,
        "suppress_backstops_until": suppress_until,
        "lock_model": lock_model,
        "updated_at": now,
        "updated_by": updated_by,
    }
    _write_json_atomic(path or DEFAULT_MANUAL_FILE, payload)
    return payload


def clear_manual(path: Optional[Path] = None) -> None:
    _delete_if_exists(path or DEFAULT_MANUAL_FILE)


def resume_auto(
    *,
    lock_path: Optional[Path] = None,
    manual_path: Optional[Path] = None,
) -> Dict[str, Any]:
    clear_lock(lock_path)
    write_manual(
        mode="auto",
        suppress_s=0,
        lock_model=None,
        updated_by="glaiss:auto",
        path=manual_path,
    )
    return {"lock": None, "manual_control": read_manual(manual_path)}


def read_lastswap(path: Optional[Path] = None) -> float:
    try:
        return float((path or DEFAULT_LASTSWAP_FILE).read_text().strip())
    except Exception:
        return 0.0


def read_text(path: Path) -> Optional[str]:
    try:
        value = path.read_text().strip()
        return value or None
    except Exception:
        return None
