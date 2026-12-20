"""FastAPI monitor/control endpoints for the GlAIss console.

Mounted onto ``glaiss_app.console.app`` by :func:`install`. Nothing here forwards
client traffic: reads come from the collectors, writes go to the model-state files
and ``swap-to.sh``.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
import statistics
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from . import collectors as C
from . import journal as J
from . import model_state as state

DEFAULT_POLL_S = float(os.environ.get("GLAISS_MONITOR_POLL_S", "2"))


@dataclass
class ControlJob:
    id: str
    action: str
    model: Optional[str] = None
    status: str = "queued"
    created_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    exit_code: Optional[int] = None
    error: Optional[str] = None
    detail: Dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "action": self.action,
            "model": self.model,
            "status": self.status,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "exit_code": self.exit_code,
            "error": self.error,
            "detail": self.detail,
        }


# Wall power is MEASURED, not estimated: the Zigbee smart plug "Mac Pro" in
# Home Assistant is the ONLY wall source for this box (Spec 2026-12-20:
# "Only use that — no estimates, no compensation, no other readings"). The
# retired sensor-based estimate (internal x1.10 + 125 W, calibrated against a
# wall meter 2026-11-25) has been deleted with its constants — a real meter
# replaced it. In-box sensor sums stay in history as internals only; they
# must never surface as "wall".
WALL_STALE_S = 120.0


class History:
    def __init__(self, maxlen: int = 1800):
        self.samples: deque[Dict[str, Any]] = deque(maxlen=maxlen)

    def add(self, snapshot: Dict[str, Any]) -> None:
        system = snapshot.get("system", {}) or {}
        model = snapshot.get("model", {}) or {}
        self.samples.append({
            "ts": snapshot.get("time", time.time()),
            "cpu_power_w": system.get("cpu_power_w"),
            "gpu_power_w": system.get("gpu_power_w"),
            "system_power_w": system.get("system_power_w"),
            "wall_w": system.get("wall_w"),
            "cpu_util_percent": system.get("cpu_util_percent"),
            "ram_used_bytes": system.get("ram_used_bytes"),
            "ram_total_bytes": system.get("ram_total_bytes"),
            "vram_used_mib": system.get("vram_used_mib"),
            "gpu_util_percent": system.get("gpu_util_percent"),
            "loaded_model": model.get("current_loaded_model"),
            "queue_active_model": model.get("active_model"),
            "hold_remaining_s": model.get("hold_remaining_s"),
            "inflight": model.get("inflight"),
            "waiting": len(model.get("waiting") or []),
            # Engine-reported only: the console is not in the request path.
            "decode_tps": system.get("decode_tps"),
            "prefill_tps": system.get("prefill_tps"),
            "token_speed_source": system.get("token_speed_source"),
        })

    def tail(self, seconds: float = 900) -> List[Dict[str, Any]]:
        cutoff = time.time() - seconds
        return [s for s in self.samples if s.get("ts", 0) >= cutoff]

    def last_non_null(self, key: str, model: Any = None) -> Any:
        """Most recent value for a key, optionally limited to one loaded model.
        Keeps a token-speed tile populated when the engine metrics fetch fails."""
        for s in reversed(self.samples):
            if model is not None and s.get("loaded_model") != model:
                continue
            value = s.get(key)
            if value is not None:
                return value
        return None


class Traffic:
    """Door event counters. The console never carries traffic, but the waitroom
    posts its queue events to /internal/waitroom/events, so admissions, cancels,
    timeouts and per-model use are observable here."""

    def __init__(self, maxlen: int = 2000):
        self.events: deque[Dict[str, Any]] = deque(maxlen=maxlen)

    def add(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        model = payload.get("model") or payload.get("requested")
        self.events.append({
            "ts": float(payload.get("ts") or time.time()),
            "type": str(payload.get("type") or "unknown"),
            "model": model,
            "req_id": payload.get("req_id"),
        })

    def summary(self, window: float = 3600.0) -> Dict[str, Any]:
        now = time.time()
        cutoff = now - window
        evs = [e for e in self.events if e["ts"] >= cutoff]
        counts = Counter(e["type"] for e in evs)
        models = Counter(e["model"] for e in evs
                         if e["type"] == "queue_admit" and e["model"])
        arrivals = {e["req_id"]: e["ts"] for e in evs
                    if e["type"] == "queue_arrive" and e["req_id"] is not None}
        waits: List[float] = []
        for e in evs:
            if e["type"] == "queue_admit" and e["req_id"] in arrivals:
                w = e["ts"] - arrivals[e["req_id"]]
                if w >= 0:
                    waits.append(w)
        return {
            "window_s": int(window),
            "events": len(evs),
            "admissions": counts.get("queue_admit", 0),
            "handoffs": counts.get("arbiter_handoff", 0),
            "cancellations": counts.get("request_cancel", 0),
            "timeouts": counts.get("queue_timeout", 0),
            "parked": counts.get("slot_claim_wait", 0),
            "holds": counts.get("hysteresis_hold", 0),
            "lock_rejections": counts.get("lock_rejection", 0),
            "median_queue_wait_s": round(statistics.median(waits), 2) if waits else None,
            "models": dict(models),
            "last_event": round(now - max((e["ts"] for e in evs), default=now), 1),
        }


class ControlManager:
    def __init__(self, monitor: "Monitor"):
        self.monitor = monitor
        self.jobs: Dict[str, ControlJob] = {}
        self._tasks: "set[asyncio.Task]" = set()  # strong refs for fire-and-forget

    async def broadcast(self, msg: Dict[str, Any]) -> None:
        hub = self.monitor.hub()
        if hub:
            try:
                await hub.emit(msg)
            except Exception:
                pass

    # A queued job that never started (lost task) or a running job past its
    # action deadline must NEVER linger: `active()` gates every control call,
    # so one zombie job disables the whole Models tab forever. Deadlines cover
    # the longest legit action: load runs swap-to.sh with a 2400s subprocess
    # timeout (+900s media health probe), unload is http 30s + 30x1s polling.
    QUEUED_DEADLINE_S = 60.0
    # unload worst case (issue #4): API 30s + direct systemctl stop 120s +
    # 45x1s settle poll + margin. A deadline UNDER the real work reaps an
    # honest job as 'failed' while it is still correctly waiting for systemd.
    RUNNING_DEADLINE_S = {"load": 3480.0, "unload": 330.0}
    DEFAULT_RUNNING_DEADLINE_S = 600.0

    def reap_stale(self) -> List[ControlJob]:
        """Mark zombie jobs failed; returns the ones it flipped (for broadcast)."""
        now = time.time()
        reaped: List[ControlJob] = []
        for j in self.jobs.values():
            if j.status == "queued" and now - j.created_at > self.QUEUED_DEADLINE_S:
                j.status, j.finished_at = "failed", now
                j.error = "job never started within its deadline — reaped as stale"
                reaped.append(j)
            elif j.status == "running" and j.started_at:
                limit = self.RUNNING_DEADLINE_S.get(j.action, self.DEFAULT_RUNNING_DEADLINE_S)
                if now - j.started_at > limit:
                    j.status, j.finished_at = "failed", now
                    j.error = f"job exceeded its {limit:.0f}s deadline — reaped as stale"
                    reaped.append(j)
        if reaped:
            for j in reaped:
                self._broadcast_soon({"type": "control_job", "job": j.as_dict()})
        return reaped

    def _broadcast_soon(self, msg: Dict[str, Any]) -> None:
        # Fire-and-forget but REFERENCED: an unreferenced create_task can be
        # garbage-collected before its first step (that is exactly how two
        # unload jobs got stranded 'queued' on 2026-11-30 and locked the
        # Models tab). The set holds it alive; done-callback releases it.
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # no running loop (sync/test context): status flip is enough
            return
        task = loop.create_task(self.broadcast(msg))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def active(self) -> List[ControlJob]:
        self.reap_stale()
        return [j for j in self.jobs.values() if j.status in {"queued", "running"}]

    def get_catalog_model(self, value: str) -> Optional[Dict[str, Any]]:
        return C.resolve_registry_model(self.monitor.registry_models or [], value)

    async def current_loaded_model(self) -> Optional[str]:
        snap = await C.waitroom_snapshot()
        loaded = snap.get("current_loaded_model") or snap.get("loaded_model") or snap.get("active")
        if loaded:
            return loaded
        running, _ = await C.llama_swap_running()
        for item in (running or {}).get("running", []):
            if item.get("state") == "ready":
                return item.get("model")
        return None

    def new_job(self, action: str, model: Optional[str], detail: Optional[Dict[str, Any]] = None) -> ControlJob:
        job = ControlJob(id=f"ctrl_{int(time.time())}_{uuid.uuid4().hex[:6]}", action=action, model=model, detail=detail or {})
        self.jobs[job.id] = job
        return job

    async def start(self, action: str, model: Optional[str], detail: Optional[Dict[str, Any]], coro_factory) -> Dict[str, Any]:
        # Busy-check BEFORE creating the job: creating first and rejecting after
        # left an orphan 'queued' job that kept `active()` non-empty forever.
        if self.active():
            return {"error": {"code": "control_busy", "message": "another manual model-control job is already running"}}
        job = self.new_job(action, model, detail)

        async def _run() -> None:
            job.status = "running"
            job.started_at = time.time()
            await self.broadcast({"type": "control_job", "job": job.as_dict()})
            try:
                result = await coro_factory(job)
                if job.status not in {"failed", "cancelled"}:
                    job.status = "succeeded"
                    job.detail.update(result or {})
            except Exception as exc:
                job.status = "failed"
                job.error = str(exc)
            finally:
                job.finished_at = time.time()
                await self.broadcast({"type": "control_job", "job": job.as_dict()})
                await self.monitor.refresh_now(force=True)

        task = asyncio.create_task(_run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return {"job": job.as_dict()}

    async def load(self, model: str, lock_after_load: bool = False, force_kill_generation: bool = False) -> Dict[str, Any]:
        model_entry = self.get_catalog_model(model)
        if self.monitor.registry_models and not model_entry:
            return {"error": {"code": "unknown_model", "message": f"model not found in llpc registry: {model}"}}
        catalog_name = (model_entry or {}).get("name") or model
        kind = "media" if (model_entry or {}).get("text") is False else "text"
        unit = (model_entry or {}).get("unit")
        if state.lock_conflict(catalog_name):
            status, payload = state.lock_error_payload()
            return {**payload, "status": status}
        state.write_manual(mode="manual", lock_model=catalog_name if lock_after_load else None, updated_by="glaiss:load")

        async def _do(job: ControlJob) -> Dict[str, Any]:
            if kind == "media":
                key = C.read_llama_swap_key()
                headers = {"Authorization": f"Bearer {key}"} if key else {}
                url = f"{C.LLAMA_SWAP_URL}/upstream/{C.quote(catalog_name, safe='')}/system_stats"
                result = await C.http_json(url, headers=headers, timeout=900)
                if not result.get("ok"):
                    raise RuntimeError(str(result))
                job.detail["media_health"] = result
            else:
                cmd = [str(C.MPU_SWAP_TO), catalog_name]
                if force_kill_generation:
                    cmd.append("--force")
                rc, out, err = await C.run_cmd(cmd, timeout=3000)
                job.detail["swap_to_rc"] = rc
                job.detail["swap_to_tail"] = (out or "")[-1000:]
                if rc != 0:
                    job.exit_code = rc
                    raise RuntimeError((err or out or f"swap-to rc={rc}")[-1000:])
            if lock_after_load:
                state.write_lock(catalog_name, unit=unit or "", kind=kind, reason="manual load and lock", by="glaiss")
            return {"catalog_model": catalog_name, "unit": unit, "kind": kind}

        return await self.start("load", catalog_name, {"force_kill_generation": force_kill_generation}, _do)

    async def unload(self, model: str, force: bool = False, break_lock: bool = False) -> Dict[str, Any]:
        model_entry = self.get_catalog_model(model)
        if self.monitor.registry_models and not model_entry:
            return {"error": {"code": "unknown_model", "message": f"model not found in llpc registry: {model}"}}
        catalog_name = (model_entry or {}).get("name") or model
        lock = state.read_lock()
        if lock and not break_lock and state.lock_conflict(catalog_name, lock=lock):
            status, payload = state.lock_error_payload(lock)
            return {**payload, "status": status}
        if lock and not break_lock:
            return {
                "error": {
                    "code": "lock_active",
                    "message": "The target model is currently locked. Use break_lock=true to unlock and unload.",
                }
            }
        snap = await C.waitroom_snapshot()
        # Per-target guard (Spec 2026-12-05: "the unload button must work"):
        # only requests FOR THIS MODEL block the unload — a stream on another
        # model must not make the button refuse (the old global inflight count
        # did exactly that). force=true still overrides; waiters for the
        # target are reported in the job detail, not treated as a block on
        # their own (a stale harness waiter must not pin the slot forever).
        target_streams = []
        for r in (snap.get("inflight_requests") or []):
            rm = r.get("model") or ""
            m = (C.resolve_registry_model(self.monitor.registry_models, rm) or {}).get("name") or rm
            if m == catalog_name:
                target_streams.append(r)
        if target_streams and not force:
            return {"error": {"code": "request_inflight", "message": f"{len(target_streams)} request(s) for {catalog_name} are inflight; use force=true only in an emergency", "inflight": len(target_streams)}}

        async def _do(job: ControlJob) -> Dict[str, Any]:
            # A manual unload must HOLD: 24 h of backstop suppression (the
            # console's Resume auto, a later Load or a lock resets it), so
            # neither keep-default-warm nor the slot-watchdog resurrects the
            # model the operator explicitly unloaded (Spec 2026-12-05).
            state.write_manual(mode="manual", lock_model=None, updated_by="glaiss:unload", suppress_s=86400.0)
            job.detail["target_waiters"] = len([
                w for w in (snap.get("waiting") or [])
                if ((C.resolve_registry_model(self.monitor.registry_models, w.get("model") or "") or {}).get("name")
                    or w.get("model")) == catalog_name
            ])
            if lock and break_lock:
                state.clear_lock()
            key = C.read_llama_swap_key()
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            url = f"{C.LLAMA_SWAP_URL}/api/models/unload/{C.quote(catalog_name, safe='')}"
            # Issue #4 (2026-12-18): the API is the POLITE path (drain gate,
            # engine-owned teardown) but it is not trustworthy alone —
            # llama-swap's own stop died with `stop signal failed: exit status
            # 1` on strata-swift (2026-12-15 13:07), and the operator was left
            # with a WARN and a live engine. The button means "this model is
            # unloaded": try the API, then PROVE it via the unit, and when the
            # unit is still up stop it directly (mpu sudoers: NOPASSWD ALL)
            # before the job may call itself done.
            unit = (model_entry or {}).get("unit") or ""

            async def _unit_state(u: str) -> str:
                rc, out, _ = await C.run_cmd(
                    ["systemctl", "show", u, "-p", "ActiveState", "--value"], timeout=5)
                return (out or "").strip().lower() if rc == 0 else ""

            unit_down = {"inactive", "failed"}
            api = await C.http_json(url, headers=headers, timeout=30, method="POST")
            job.detail["unload_api"] = api
            if unit:
                if await _unit_state(unit) not in unit_down:
                    rc, out, err = await C.run_cmd(["sudo", "systemctl", "stop", unit], timeout=120)
                    job.detail["direct_stop_rc"] = rc
                    if rc != 0:
                        job.detail["direct_stop_error"] = (err or out or "").strip()[-400:]
                st = ""
                for _ in range(45):
                    st = await _unit_state(unit)
                    if st in unit_down:
                        break
                    await asyncio.sleep(1)
                job.detail["unit_state"] = st
                if st not in unit_down:
                    how = " + direct systemctl stop" if "direct_stop_rc" in job.detail else ""
                    raise RuntimeError(
                        f"{unit} is still {st or 'unknown'} after the unload API{how}"
                        f" (api: {api}) — the engine did not come down")
            elif not api.get("ok"):
                raise RuntimeError(str(api))
            return {"unload_api": api, "catalog_model": catalog_name, "unit": unit}

        return await self.start("unload", catalog_name, {"force": force, "break_lock": break_lock}, _do)

    async def lock(self, model: str, load_if_needed: bool = True) -> Dict[str, Any]:
        model_entry = self.get_catalog_model(model)
        if self.monitor.registry_models and not model_entry:
            return {"error": {"code": "unknown_model", "message": f"model not found in llpc registry: {model}"}}
        catalog_name = (model_entry or {}).get("name") or model
        kind = "media" if (model_entry or {}).get("text") is False else "text"
        unit = (model_entry or {}).get("unit")
        current = await self.current_loaded_model()
        if current and state.lock_conflict(current, locked_model=catalog_name):
            if load_if_needed:
                return await self.load(catalog_name, lock_after_load=True)
            return {
                "error": {
                    "code": "other_model_loaded",
                    "message": f"{current} is loaded. Load {catalog_name} first or use load_if_needed=true.",
                }
            }
        state.write_lock(catalog_name, unit=unit or "", kind=kind, reason="manual lock", by="glaiss")
        state.write_manual(mode="manual", lock_model=catalog_name, updated_by="glaiss:lock")
        await self.monitor.refresh_now(force=True)
        return {"lock": state.read_lock()}

    async def unlock(self) -> Dict[str, Any]:
        state.clear_lock()
        state.write_manual(mode="manual", lock_model=None, updated_by="glaiss:unlock")
        await self.refresh_monitor()
        return {"ok": True}

    async def resume_auto(self) -> Dict[str, Any]:
        state.resume_auto()
        await self.refresh_monitor()
        return {"ok": True}

    async def refresh_monitor(self) -> None:
        await self.monitor.refresh_now(force=True)


def crash_autoload_decision(models: List[Dict[str, Any]], candidates: List[Optional[str]],
                            manual: Optional[Dict[str, Any]], now: float,
                            tried: Optional[Dict[str, Any]],
                            active_job_models: set,
                            cooldown_s: float = 180.0) -> Optional[str]:
    """Issue #8: a crashed engine recovers by reloading the most recently
    loaded model. Returns the catalog NAME to auto-reload, or None (badge
    only). `candidates` is preference order: the model the box believed it
    was serving, the locked model, then the door's last-model file.

    Operator intent wins over recovery: an explicit Unload (the 24 h hold
    the Unload button writes, `updated_by == glaiss:unload`) suppresses the
    auto-load; so does that model's own on-demand/schedule gating, an active
    control job, or a recent attempt (cooldown — a crash loop must not
    hammer the engine)."""
    hold_until = (manual or {}).get("suppress_backstops_until")
    unload_hold = bool(
        manual and manual.get("mode") == "manual"
        and (manual.get("updated_by") or "") == "glaiss:unload"
        and (hold_until is None or float(hold_until or 0) > now))
    if unload_hold:
        return None
    rows = {state._normalize_model(m.get("name") or ""): m for m in models}
    for name in candidates:
        if not name:
            continue
        row = rows.get(state._normalize_model(name))
        if row is None:
            continue                      # that signal names nothing in the catalog
        if not row.get("crashed"):
            # The most recent intent is HEALTHY (or merely unloaded) — there
            # is nothing to recover. Another model's crashed badge (a parked
            # engine that died while booting) must NOT pull the slot.
            return None
        if row.get("on_demand") is False or row.get("allowed_now") is False:
            return None
        if name in active_job_models or row.get("name") in active_job_models:
            return None
        unit = row.get("unit")
        if tried and tried.get("unit") == unit and (now - float(tried.get("at") or 0)) < cooldown_s:
            return None
        return row.get("name")
    return None


class Monitor:
    def proxy_endpoint(self) -> Optional[str]:
        """LAN ip:port of the door, for the top-bar chip (Spec 2026-12-05:
        'a small thing that shows the IP address/port of the glaiss proxy,
        for adding to other harnesses'). The console never proxies — the
        chip ALWAYS points at the door (:8080), the single proxy."""
        host = C.lan_ip()
        if not host:
            return None
        try:
            from urllib.parse import urlparse
            port = urlparse(C.WAITROOM_URL).port or 8080
        except Exception:
            port = 8080
        return f"{host}:{port}"


    def __init__(self, app_module):
        self.app_module = app_module
        self.cache = C.CollectorCache()
        self.journal = J.JournalRing()
        self.history = History(maxlen=int(os.environ.get("GLAISS_HISTORY_SAMPLES", "1800")))
        self.traffic = Traffic()
        self.control = ControlManager(self)
        self.last_snapshot: Optional[Dict[str, Any]] = None
        self.registry_models: List[Dict[str, Any]] = []
        self.registry_error: Optional[str] = None
        self.last_refresh = 0.0
        self.last_refresh_error: Optional[str] = None
        self.load_phases: Dict[str, Dict[str, Any]] = {}
        # Issue #8: {"unit","at"} of the last crash auto-reload attempt (one
        # attempt per crash episode; a NEW crash of the same unit after the
        # cooldown may try again), plus the last decision for the debug view.
        self._crash_autoload: Optional[Dict[str, Any]] = None
        self.crash_autoload_last: Optional[Dict[str, Any]] = None
        # Smart-plug kWh counter from the previous poll: {"kwh","at"}; the
        # plug's own counter is already integrated, so cost folds are exact
        # deltas (Spec 2026-12-20: plug-only energy, no W×t samples).
        self._plug_prev: Optional[Dict[str, Any]] = None
        self._plug_energy_wh: float = 0.0
        self.running = False

    def hub(self):
        """Console websocket fan-out (None in tests that mount no console app)."""
        return getattr(self.app_module, "hub", None)

    async def snapshot(self) -> Dict[str, Any]:
        now = time.time()
        registry, registry_error = await C.registry_models()
        if registry is not None:
            self.registry_models = registry
        if registry_error:
            self.registry_error = registry_error
        waitroom = await C.waitroom_snapshot()
        running, running_error = await C.llama_swap_running()
        gpus, gpu_apps, gpu_error = await C.nvidia_query()
        rapl_w, rapl_error, rapl_domains = await C.rapl_power_w(self.cache)
        cpu = self.cache.cpu_percent()
        mem = C.parse_meminfo()
        load = C.loadavg()
        counts = self.journal.counts()

        services = []
        for display, canonical, label in C.SERVICE_ROWS:
            log_unit = "comfy-ui" if display == "comfy-ui" else display
            logs = {
                "counts": counts.get(log_unit, {}),
                "last": self.journal.last_line(log_unit),
            }
            services.append(await C.service_row(display, canonical, label, self.cache, gpu_apps, logs))

        # Observed load time per model unit: the systemctl start call to the
        # engine's FIRST PROMPT (Spec issues #1/#5 — count from the load
        # click to when prompt processing starts; the unit alone flips
        # ``active`` in seconds while the weights are still loading, and a
        # READY engine with no traffic yet is still not what Spec asked to
        # measure). This observer opens/advances the clock; the completion
        # below closes it when the engine is first seen working on a prompt.
        # Persisted so the number survives console restarts; the 2 s poll
        # quantum is noise against minute-scale loads.
        load_now = time.time()
        ready_units = set()
        for item in ((running or {}).get("running") or []) if isinstance(running, dict) else []:
            if (item or {}).get("state") != "ready":
                continue
            row = C.resolve_registry_model(self.registry_models, (item or {}).get("model") or "")
            if row and row.get("unit"):
                ready_units.add(row["unit"])
        for r in services:
            unit = r.get("unit")
            if unit in C.MODEL_PORTS:
                dur = C.note_unit_load_phase(
                    self.load_phases, unit, r.get("state") or "",
                    r.get("sub_state") or "", load_now,
                    ready_now=(unit in ready_units))
                if dur is not None:
                    try:
                        state.record_load_time(unit, dur, load_now)
                    except Exception:
                        pass

        comfy_active = any(r.get("unit") == "comfyui" and r.get("state") == "active" for r in services) \
            or bool(waitroom.get("comfy_claimed")) or waitroom.get("desired_unit") == "comfyui"
        comfy = await C.comfy_workload() if comfy_active else {
            "ok": False, "error": "comfy not loaded", "running": 0, "pending": 0,
            "running_prompt_id": None, "devices": [], "ram_free_mib": None,
        }

        def _stt(row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
            if not row:
                return {"state": "unknown", "cpu_percent": None, "rss_mib": None,
                        "vram_mib": None, "main_pid": None}
            return {
                "state": row.get("state"),
                "cpu_percent": row.get("cpu_percent"),
                "rss_mib": row.get("rss_mib"),
                "vram_mib": row.get("vram_mib"),
                "main_pid": row.get("main_pid"),
            }

        stt = {
            "server": _stt(next((r for r in services if r.get("display") == "whisper-server"), None)),
            "shim": _stt(next((r for r in services if r.get("display") == "whisper-shim"), None)),
            "model": "ggml-base.en.bin · GPU 1",
            "note": "whisper.cpp exposes no request counter; CPU and VRAM are the activity signals.",
        }

        gpu_power_values = [float(g["power_draw_w"]) for g in gpus if g.get("power_draw_w") is not None]
        vram_used_values = [float(g["memory_used_mib"]) for g in gpus if g.get("memory_used_mib") is not None]
        vram_total_values = [float(g["memory_total_mib"]) for g in gpus if g.get("memory_total_mib") is not None]
        gpu_power = round(sum(gpu_power_values), 2) if gpu_power_values else None
        vram_used = round(sum(vram_used_values), 2) if vram_used_values else None
        vram_total = round(sum(vram_total_values), 2) if vram_total_values else None
        gpu_utils = [g.get("util_gpu_percent") for g in gpus if g.get("util_gpu_percent") is not None]
        gpu_util = sum(gpu_utils) / len(gpu_utils) if gpu_utils else None
        system_power = None
        if rapl_w is not None and gpu_power is not None:
            system_power = round(rapl_w + gpu_power, 2)
        elif rapl_w is not None:
            system_power = rapl_w
        elif gpu_power is not None:
            system_power = gpu_power
        # THE wall reading: smart plug "Mac Pro" via Home Assistant. No
        # estimate, no sensor math — stale reads show as None, never a guess.
        plug = await C.ha_plug()
        _plug_age = plug.get("power_age_s")
        wall_w = plug.get("power_w")
        if wall_w is not None and (_plug_age is None or _plug_age > WALL_STALE_S):
            wall_w = None
        # Sample the kWh counter on EVERY poll, whether or not an engine is
        # up: if sampling waited for the fold path, an engine gap would let
        # one window's delta survive into a much later fold and charge energy
        # the loaded model never spent. The delta is taken right here —
        # previous poll's sample -> this poll's sample — and stashed for the
        # fold below, which runs in the same snapshot.
        self._plug_energy_wh = 0.0
        if plug.get("ok") and plug.get("energy_kwh") is not None:
            kwh_now = float(plug["energy_kwh"])
            prev = self._plug_prev
            self._plug_prev = {"kwh": kwh_now, "at": time.time()}
            if prev is not None and kwh_now >= prev["kwh"]:
                self._plug_energy_wh = (kwh_now - prev["kwh"]) * 1000.0

        lock = state.read_lock()
        manual = state.read_manual()
        on_demand_disabled = state.read_on_demand()["disabled"]
        schedule_windows = state.read_schedule()
        token_cache = state.read_token_stats()
        load_times = state.read_load_times()
        current_loaded_model = waitroom.get("loaded_model") or waitroom.get("active")
        loaded_state = None
        loaded_unit = None
        for item in (running or {}).get("running", []) if isinstance(running, dict) else []:
            if current_loaded_model and item.get("model") == current_loaded_model:
                loaded_state = item.get("state")
                loaded_unit = (C.resolve_registry_model(self.registry_models, item.get("model") or "") or {}).get("unit")
                break

        # Issue #9 (2026-12-18): the GPU slot holds exactly ONE engine. When
        # B starts loading, llama-swap has already stopped A's engine — but
        # the door's last-served still names A for the whole boot, so A's row
        # claimed `loaded` for minutes over a dead engine (Spec: "it's not
        # possible that A is still loaded"). A row may only claim loaded
        # while its engine is actually up, and the engine's own /running view
        # is the arbiter. An unreachable view (None) or a still-empty one
        # (fresh boot / manual systemd start — collectors' own documented
        # case) is NOT proof of absence, so the door's word survives there.
        _run_entries = (running or {}).get("running") if isinstance(running, dict) else None
        _engine_truth = _run_entries if isinstance(_run_entries, list) and _run_entries else None
        _ready = {" ".join(str(e.get("model") or "").split()).lower()
                  for e in _engine_truth if isinstance(e, dict) and e.get("state") == "ready"} \
            if _engine_truth is not None else None
        _name_key = lambda s: " ".join(str(s or "").split()).lower()
        # Issue #4 (2026-12-18): the unit's own systemd state is the second
        # arbiter — a finished Unload empties /running entirely, where the
        # engine-view rule above stays silent; `inactive`/`failed` still
        # proves the row must say unloaded. (Only consulted for the one row
        # the door calls loaded, and only when no service row covers it.)
        _svc_state = {str(r.get("unit") or ""): str(r.get("state") or "").lower()
                      for r in services if r.get("unit")}

        async def _unit_is_down(u: str) -> Optional[bool]:
            st = _svc_state.get(u)
            if st is None:
                rc, out, _ = await C.run_cmd(
                    ["systemctl", "show", u, "-p", "ActiveState", "--value"], timeout=4)
                st = (out or "").strip().lower() if rc == 0 else ""
            if not st or st == "unknown":
                return None  # no trustworthy word (missing unit != engine down)
            return st in {"inactive", "failed"}

        models = []
        for m in self.registry_models:
            name = m.get("name")
            manual_on = not state.on_demand_blocked(name, on_demand_disabled)
            loaded = bool(current_loaded_model and current_loaded_model == name)
            if loaded and _ready is not None and _name_key(name) not in _ready:
                loaded = False
            if loaded and m.get("unit"):
                if await _unit_is_down(str(m["unit"])) is True:
                    loaded = False
            models.append({
                **m,
                "loaded": loaded,
                "locked": bool(lock and state._normalize_model(lock.get("model")) == state._normalize_model(name)),
                "on_demand": manual_on,
                "allowed_now": manual_on and state.schedule_allows(name, schedule_windows),
                "schedule": schedule_windows.get(name),
                "visible_in_picker": not bool(m.get("unlisted")),
            })

        # Issue #8: an engine unit that died on its own (systemd 'failed') is
        # a CRASH, not an unload — the row must say so, and the box recovers
        # by reloading the most recently loaded model unless the operator
        # said otherwise (Unload hold, on-demand/schedule gating).
        crash_states = await C.unit_active_states([str(r.get("unit") or "") for r in models])
        for row in models:
            row["crashed"] = crash_states.get(row.get("unit") or "") == "failed"
        _candidates = [current_loaded_model,
                       (lock or {}).get("model") if lock else None,
                       (waitroom.get("last_model")
                        or C.read_text_file(C.DEFAULT_LASTMODEL_FILE) or "").strip() or None]
        _busy = {j.model for j in self.control.jobs.values()
                 if j.status in ("queued", "running") and j.action in ("load", "unload")}
        _target = crash_autoload_decision(models, [c for c in _candidates if c],
                                          manual, time.time(), self._crash_autoload, _busy)
        if _target:
            _unit = next((r.get("unit") for r in models if r.get("name") == _target), _target)
            self._crash_autoload = {"unit": _unit, "at": time.time()}
            res = await self.control.load(_target)
            err = (res or {}).get("error") if isinstance(res, dict) else None
            self.crash_autoload_last = {
                "model": _target, "at": time.time(),
                "result": "error" if err else "load_started",
                "detail": (err or {}).get("message") if isinstance(err, dict) else (err or None)}

        # Token speed comes from the engine itself. The console is not in the
        # request path (the waitroom door is the only proxy), so this is the only
        # place a real t/s number can come from.
        loaded_row = C.resolve_registry_model(self.registry_models, current_loaded_model or "") or {}
        engine = await C.engine_metrics(loaded_row.get("port"), C.read_llama_swap_key(),
                                        unit=loaded_row.get("unit"))
        # Issues #1/#5: the load clock CLOSES here — on the first prompt the
        # engine is seen working on (live_state reading/generating), for the
        # unit whose load is in flight. A READY engine with no traffic keeps
        # the clock open; a load that never receives a request records
        # nothing until its first request arrives.
        _prompt_now = (engine.get("live_state") or "") in ("reading", "generating")
        if _prompt_now and loaded_unit:
            _load_dur = C.complete_load_on_prompt(self.load_phases, loaded_unit,
                                                  True, load_now)
            if _load_dur is not None:
                try:
                    state.record_load_time(loaded_unit, _load_dur, load_now)
                except Exception:
                    pass
        # Prompt accounting for the queue boxes: prompt_total is the engine's last
        # measured prefill, prompt_read the tokens it actually recomputed; the
        # cached share is the difference (DS4 names it directly, strata only
        # gives hit_rate, so derive it when the engine does not name it).
        eng_total = engine.get("prompt_total")
        eng_read = engine.get("prompt_read")
        eng_reused = engine.get("reused_tokens")
        if eng_reused is None and eng_total is not None and eng_read is not None:
            eng_reused = max(0.0, float(eng_total) - float(eng_read))
        decode_tps = engine.get("decode_tps")
        prefill_tps = engine.get("prefill_tps")
        if decode_tps is None:
            decode_tps = self.history.last_non_null("decode_tps", current_loaded_model)
        if prefill_tps is None:
            prefill_tps = self.history.last_non_null("prefill_tps", current_loaded_model)
        tps_source = engine.get("source") if engine.get("ok") and (
            decode_tps or prefill_tps) else (
            "history-last" if decode_tps is not None or prefill_tps is not None else None)
        # Per-model token speeds: the loaded model's live numbers plus the last
        # numbers seen for every other model, so a fresh load shows the previous
        # run's speeds instead of blanks. The top bar always shows only the
        # loaded model; catalog rows show each model's own pair.
        # All-time per-model speeds: fold the loaded engine's lifetime counters
        # into the console's persisted per-model sums, once per token per poll.
        if current_loaded_model and engine.get("ok"):
            try:
                # Energy for THIS poll window comes from the plug's own kWh
                # counter (differenced at sample time above). Attributed only
                # if the engine worked this window — or within the plug's
                # report lag (fold enforces), so deep idle costs nothing.
                state.fold_engine_totals(
                    current_loaded_model, engine.get("totals"),
                    {"decode_tps": engine.get("decode_tps"), "prefill_tps": engine.get("prefill_tps")},
                    energy_wh=self._plug_energy_wh,
                    live_busy=bool(waitroom.get("inflight_requests")))
            except Exception:
                pass
            # The cache above was read BEFORE this fold — reload so the loaded
            # row's averages reflect this poll, not the previous one.
            token_cache = state.read_token_stats()
        for row in models:
            name = row.get("name") or ""
            cached = token_cache.get(name) or {}
            row["avg_decode_tps"] = cached.get("avg_decode_tps")
            row["avg_prefill_tps"] = cached.get("avg_prefill_tps")
            row["stats_requests"] = cached.get("requests")
            row["cost_wh"] = cached.get("cost_wh")
            row["cost_input_per_m"] = cached.get("cost_input_per_m")
            row["cost_cached_per_m"] = cached.get("cost_cached_per_m")
            row["cost_output_per_m"] = cached.get("cost_output_per_m")
            row["cost_price_kwh"] = cached.get("cost_price_kwh")
            lt = load_times.get(row.get("unit") or "") or {}
            row["last_load_seconds"] = lt.get("seconds")
            row["last_load_at"] = lt.get("at")
            # Live boot timer (Spec 2026-12-17): seconds since this unit's
            # first `activating` sighting, non-null ONLY while the observer
            # says it is still starting — the card's 'loading model' head
            # wears it so a minutes-long QFN-class boot reads as work in
            # progress, never as a hang to be killed.
            ph = self.load_phases.get(row.get("unit") or "") or {}
            row["boot_elapsed_seconds"] = (
                round(load_now - float(ph["t0"]), 1)
                if ph.get("phase") == "starting" and ph.get("t0") is not None
                else None)
            if name == current_loaded_model:
                row["decode_tps"] = decode_tps if decode_tps is not None else cached.get("decode_tps")
                row["prefill_tps"] = prefill_tps if prefill_tps is not None else cached.get("prefill_tps")
                row["token_speed_source"] = tps_source
            else:
                row_decode = self.history.last_non_null("decode_tps", name)
                row_prefill = self.history.last_non_null("prefill_tps", name)
                row["decode_tps"] = row_decode if row_decode is not None else cached.get("decode_tps")
                row["prefill_tps"] = row_prefill if row_prefill is not None else cached.get("prefill_tps")
        gpu_cards = engine.get("gpu_cards") or C.nvidia_gpu_cards(gpus)
        pcie_rx_mb = engine.get("pcie_rx_mb")
        pcie_tx_mb = engine.get("pcie_tx_mb")

        # Reap on every snapshot too: a zombie control job must clear from the
        # page on the next refresh even if nobody clicks anything.
        self.control.reap_stale()

        snap = {
            "time": now,
            "collectors": {
                "waitroom": {"ok": "error" not in waitroom, "error": waitroom.get("error"), "source": waitroom.get("source")},
                "llama_swap": {"ok": running is not None, "error": running_error},
                "registry": {"ok": self.registry_error is None, "error": self.registry_error, "models": len(self.registry_models)},
                "gpu": {"ok": bool(gpus), "error": gpu_error},
                "cpu_power": {"ok": rapl_w is not None, "error": rapl_error},
                "ha_plug": {"ok": bool(plug.get("ok")), "error": plug.get("error"),
                            "partial_error": plug.get("partial_error")},
                "engine": {"ok": bool(engine.get("ok")), "error": engine.get("error"),
                           "port": loaded_row.get("port")},
                "journal": self.journal.status,
            },
            "model": {
                **waitroom,
                "current_loaded_model": current_loaded_model,
                "loaded_state": loaded_state,
                "loaded_unit": loaded_unit,
                "llama_swap_running": running,
                "proxy_endpoint": self.proxy_endpoint(),
                "lock": lock,
                "manual_control": manual,
                "on_demand_disabled": on_demand_disabled,
                "schedule_windows": schedule_windows,
                "model_control_state_files": {
                    "lock": str(state.DEFAULT_LOCK_FILE),
                    "manual": str(state.DEFAULT_MANUAL_FILE),
                    "last_swap": str(state.DEFAULT_LASTSWAP_FILE),
                    "on_demand": str(state.DEFAULT_ONDEMAND_FILE),
                    "schedule": str(state.DEFAULT_SCHEDULE_FILE),
                    "token_stats": str(state.DEFAULT_TOKEN_STATS_FILE),
                },
            },
            "models": models,
            "system": {
                "cpu_power_w": rapl_w,
                "cpu_power_domains": rapl_domains,
                "gpu_power_w": round(gpu_power, 2) if gpu_power is not None else None,
                "system_power_w": system_power,
                "system_power_label": "CPU package + GPU board draw (sensors only, internals — NOT wall)",
                "wall_w": wall_w,
                "wall_age_s": plug.get("power_age_s"),
                "wall_error": plug.get("error"),
                "wall_source": ("measured at the smart plug 'Mac Pro' (Home Assistant, "
                                "sensor.mac_pro_power)"),
                "cpu_util_percent": cpu,
                "load_1": load[0] if len(load) > 0 else None,
                "load_5": load[1] if len(load) > 1 else None,
                "load_15": load[2] if len(load) > 2 else None,
                "ram_total_bytes": mem.get("total_bytes"),
                "ram_used_bytes": mem.get("used_bytes"),
                "ram_available_bytes": mem.get("available_bytes"),
                "swap_total_bytes": mem.get("swap_total_bytes"),
                "swap_used_bytes": mem.get("swap_used_bytes"),
                "vram_used_mib": vram_used,
                "vram_total_mib": vram_total,
                "gpu_util_percent": gpu_util,
                "decode_tps": decode_tps,
                "prefill_tps": prefill_tps,
                "token_speed_source": tps_source,
                "engine_phase": engine.get("phase"),
                "engine_prompt_tokens": engine.get("prompt_tokens"),
                "engine_prompt_total": eng_total,
                "engine_prompt_read": eng_read,
                "engine_reused_tokens": eng_reused,
                # Live prefill progress for the top bar: while state ==
                # "reading", prompt_read/prompt_total tick toward 100%; while
                # "generating", generated counts the tokens streamed out.
                "engine_live_state": engine.get("live_state"),
                "engine_live_prompt_read": engine.get("live_prompt_read"),
                "engine_live_prompt_total": engine.get("live_prompt_total"),
                "engine_live_generated": engine.get("live_generated"),
                "engine_live_max_tokens": engine.get("live_max_tokens"),
                "engine_live_tok_s": engine.get("live_tok_s"),
                "engine_live_running": engine.get("live_running"),
                "engine_live_queued": engine.get("live_queued"),
                "engine_cache_hit_rate": engine.get("cache_hit_rate"),
                "engine_requests": engine.get("lifetime_requests"),
                "gpu_cards": gpu_cards,
                "pcie_rx_mb": pcie_rx_mb,
                "pcie_tx_mb": pcie_tx_mb,
                "gpus": gpus,
            },
            "services": services,
            "engine": engine,
            "comfy": comfy,
            "stt": stt,
            "door_traffic": self.traffic.summary(),
            "control": {"jobs": [j.as_dict() for j in sorted(self.control.jobs.values(), key=lambda x: x.created_at, reverse=True)[:30]],
                        "crash_autoload": self.crash_autoload_last},
            "config": {
                "waitroom_url": C.WAITROOM_URL,
                "llama_swap_url": C.LLAMA_SWAP_URL,
                "registry": str(C.MPU_MODELS_PY),
                "service_rows": [d for d, _, _ in C.SERVICE_ROWS],
            },
        }
        self.last_snapshot = snap
        self.last_refresh = now
        return snap

    async def refresh_now(self, force: bool = False) -> Dict[str, Any]:
        if not force and self.last_snapshot and time.time() - self.last_refresh < 1:
            return self.last_snapshot
        try:
            return await self.snapshot()
        except Exception as exc:
            self.last_refresh_error = str(exc)
            return self.last_snapshot or {"time": time.time(), "error": str(exc)}

    async def loop(self, interval: float = DEFAULT_POLL_S) -> None:
        self.running = True
        while self.running:
            try:
                snap = await self.snapshot()
                self.history.add(snap)
                hub = self.hub()
                if hub and hub.clients:
                    lightweight = {
                        "type": "monitor",
                        "time": snap.get("time"),
                        "model": snap.get("model"),
                        "system": snap.get("system"),
                        "services": snap.get("services"),
                        "collectors": snap.get("collectors"),
                        "comfy": snap.get("comfy"),
                        "stt": snap.get("stt"),
                        "door_traffic": snap.get("door_traffic"),
                    }
                    await hub.broadcast(lightweight)
            except Exception as exc:
                self.last_refresh_error = str(exc)
            await asyncio.sleep(interval)

    def start(self) -> None:
        self.journal.start()
        self._task = asyncio.create_task(self.loop())

    def stop(self) -> None:
        self.running = False


def install(app_module) -> None:
    """Mount the monitor/control routes on the console app.

    There is no catch-all route to order these around any more: the console
    answers its own ``/api/*``, ``/ws`` and ``/`` and 404s everything else.
    """
    app = app_module.app
    monitor = Monitor(app_module)
    setattr(app.state, "glaiss_monitor", monitor)
    control = monitor.control

    router = APIRouter()

    @router.get("/api/health")
    async def api_health():
        return {
            "ok": True,
            "time": time.time(),
            "monitor": {
                "last_refresh": monitor.last_refresh,
                "last_error": monitor.last_refresh_error,
                "journal": monitor.journal.status,
                "history_samples": len(monitor.history.samples),
            },
        }

    @router.get("/api/state")
    async def api_state():
        return JSONResponse(await monitor.refresh_now(force=True))

    @router.get("/api/history")
    async def api_history(seconds: float = 900):
        return {"samples": monitor.history.tail(seconds)}

    @router.get("/api/logs")
    async def api_logs(limit: int = 300, unit: Optional[str] = None, level: Optional[str] = None):
        return {
            "logs": monitor.journal.tail(limit=limit, unit=unit, level=level),
            "counts": monitor.journal.counts(),
            "status": monitor.journal.status,
        }

    @router.post("/internal/waitroom/events")
    async def waitroom_event(request: Request):
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        monitor.traffic.add(payload)
        monitor.journal.add(json.dumps({
            "__REALTIME_TIMESTAMP": str(int(time.time() * 1_000_000)),
            "UNIT": "model-waitroom",
            "PRIORITY": "6",
            "COMM": "waitroom-event",
            "MESSAGE": f"event {payload.get('type', 'unknown')} model={payload.get('model', '')} id={payload.get('req_id', '')}",
        }))
        hub = monitor.hub()
        if hub:
            await hub.emit({"type": "waitroom_event", "event": payload, "ts": time.time()})
        return {"ok": True}

    @router.post("/api/control/load")
    async def control_load(request: Request):
        data = await request.json()
        model = data.get("model")
        if not model:
            return JSONResponse({"error": {"message": "model is required"}}, status_code=400)
        result = await control.load(
            model,
            lock_after_load=bool(data.get("lock_after_load", data.get("lock", False))),
            force_kill_generation=bool(data.get("force_kill_generation", False)),
        )
        return JSONResponse(result, status_code=result.get("status") or (409 if "error" in result else 202))

    @router.post("/api/control/unload")
    async def control_unload(request: Request):
        data = await request.json()
        model = data.get("model")
        if not model:
            return JSONResponse({"error": {"message": "model is required"}}, status_code=400)
        result = await control.unload(
            model,
            force=bool(data.get("force", False)),
            break_lock=bool(data.get("break_lock", False)),
        )
        return JSONResponse(result, status_code=result.get("status") or (409 if "error" in result else 202))

    @router.post("/api/control/lock")
    async def control_lock(request: Request):
        data = await request.json()
        model = data.get("model")
        if not model:
            return JSONResponse({"error": {"message": "model is required"}}, status_code=400)
        result = await control.lock(model, load_if_needed=bool(data.get("load_if_needed", True)))
        return JSONResponse(result, status_code=result.get("status") or (409 if "error" in result else 202))

    @router.post("/api/control/unlock")
    async def control_unlock():
        result = await control.unlock()
        return JSONResponse(result)

    @router.post("/api/control/resume_auto")
    async def control_resume_auto():
        result = await control.resume_auto()
        return JSONResponse(result)

    @router.post("/api/control/on_demand")
    async def control_on_demand(request: Request):
        """Switch a model in or out of the on-demand path (no unit is touched).

        Off means: the waitroom will not load this model for a chat request, so
        a request naming it parks in the queue until it is switched back on or
        someone loads the model by hand through /api/control/load.
        """
        data = await request.json()
        model = data.get("model")
        if not model:
            return JSONResponse({"error": {"message": "model is required"}}, status_code=400)
        target = C.resolve_registry_model(monitor.registry_models, model) or {}
        name = target.get("name") or model
        enabled = bool(data.get("enabled", True))
        payload = state.set_model_on_demand(name, enabled, by="glaiss")
        hub = monitor.hub()
        if hub:
            await hub.emit({"type": "on_demand", "model": name, "enabled": enabled,
                            "disabled": payload["disabled"], "ts": time.time()})
        return JSONResponse({"ok": True, "model": name, "enabled": enabled,
                             "on_demand_disabled": payload["disabled"]})

    @router.post("/api/control/reset_stats")
    async def control_reset_stats(request: Request):
        """Forget a model's persisted all-time speed averages (Models-tab reset)."""
        data = await request.json()
        model = data.get("model")
        if not model:
            return JSONResponse({"error": {"message": "model is required"}}, status_code=400)
        target = C.resolve_registry_model(monitor.registry_models, model) or {}
        name = target.get("name") or model
        removed = state.reset_model_stats(name)
        hub = monitor.hub()
        if hub:
            await hub.emit({"type": "model_stats_reset", "model": name, "ts": time.time()})
        return JSONResponse({"ok": True, "model": name, "reset": removed})

    @router.post("/api/control/schedule")
    async def control_schedule(request: Request):
        """Set or clear a model's daily enabled window (HH:MM, local time).

        Outside the window the model behaves exactly like an off-demand model:
        a request naming it parks in the queue, and the door's 2s re-pump admits
        it the moment the window opens. No window = always enabled (subject to
        the manual on-demand switch)."""
        data = await request.json()
        model = data.get("model")
        if not model:
            return JSONResponse({"error": {"message": "model is required"}}, status_code=400)
        target = C.resolve_registry_model(monitor.registry_models, model) or {}
        name = target.get("name") or model
        start = (data.get("start") or "").strip() or None
        end = (data.get("end") or "").strip() or None
        try:
            payload = state.set_model_schedule(name, start, end, by="glaiss")
        except ValueError as exc:
            return JSONResponse({"error": {"message": str(exc)}}, status_code=400)
        window = payload["windows"].get(name)
        hub = monitor.hub()
        if hub:
            await hub.emit({"type": "model_schedule", "model": name, "window": window,
                            "windows": payload["windows"], "ts": time.time()})
        return JSONResponse({"ok": True, "model": name, "window": window,
                             "schedule_windows": payload["windows"]})

    before = list(app.router.routes)
    app.include_router(router)
    # Console routes first: they must win over anything the console app itself adds.
    new_routes = list(app.router.routes)[len(before):]
    app.router.routes = new_routes + before

    enabled_tasks = os.environ.get("GLAISS_DISABLE_MONITOR_TASKS", "").lower() not in {"1", "true", "yes"}

    @app.on_event("startup")
    async def monitor_startup():
        if enabled_tasks:
            monitor.start()

    @app.on_event("shutdown")
    async def monitor_shutdown():
        monitor.stop()
        await monitor.journal.stop()
