#!/usr/bin/env python3
"""Offline test suite for llpc model-waitroom v3 (single-door regime).

Spins fake ENGINE (:8085 stand-in) and fake GATEKEEPER (:8090 stand-in) on
ephemeral ports, points the waitroom at them via env + module reload, and
drives real HTTP through handle(). Nothing touches the live services.

Run:  python3 ~/llama-swap/test_waitroom.py      (exit 0 = all green)
"""
import asyncio
import importlib
import json
import os
import sys
import tempfile
import time

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import waitroom as W  # noqa: E402

CHECKS = 0
FAILS = []


def ck(cond, name):
    global CHECKS
    CHECKS += 1
    if not cond:
        FAILS.append(name)
        print(f"  FAIL: {name}")
    return cond


CATALOG = {"data": [
    {"id": "Qwen 3.8 Flash Next Q4",
     "meta": {"llamaswap": {"aliases": ["qwen3.8-flash-next-unsloth-ud-q4_k_xl", "strata31"]}},
     "architecture": {"output_modalities": ["text"]}},
    {"id": "Qwen 3.8 27B Q6",
     "meta": {"llamaswap": {"aliases": ["qwen3.8-27b", "llama-qwen"]}},
     "architecture": {"output_modalities": ["text"]}},
    {"id": "Comfy Studio",
     "meta": {"llamaswap": {"aliases": ["comfyui"]}},
     "architecture": {"output_modalities": ["image"]}},
    {"id": "DeepSeek V4.1 Flash",
     "meta": {"llamaswap": {"aliases": ["deepseek-v4.1-flash", "strata-dsv41"]}},
     "architecture": {"output_modalities": ["text"]}},
]}

FLASH = "Qwen 3.8 Flash Next Q4"
Q27 = "Qwen 3.8 27B Q6"
FLASH_ALIAS = "qwen3.8-flash-next-unsloth-ud-q4_k_xl"
Q27_ALIAS = "qwen3.8-27b"
COMFY = "Comfy Studio"
DS = "DeepSeek V4.1 Flash"
DS_ALIAS = "deepseek-v4.1-flash"


class FakeState:
    def __init__(self):
        self.healthy = True
        self.running = []       # names in gatekeeper /running
        self.gate_chats = []    # model names the fake gatekeeper received
        self.engine_chats = []  # model names the fake engine received
        self.unloads = []       # model names the fake gatekeeper was asked to unload


def make_engine_app(st):
    app = web.Application()

    async def health(r):
        return web.json_response({"status": "ok"} if st.healthy else {"status": "down"},
                                 status=200 if st.healthy else 503)

    async def chat(r):
        body = await r.json()
        st.engine_chats.append(body.get("model"))
        return web.json_response({"via": "engine", "model": body.get("model")})

    async def models(r):
        return web.json_response({"object": "list",
                                  "data": [{"id": "engine-loaded-model"}]})

    async def other(r):
        return web.Response(text="ENGINE-OTHER")

    app.router.add_get("/health", health)
    app.router.add_post("/v1/chat/completions", chat)
    app.router.add_get("/v1/models", models)
    app.router.add_route("*", "/{tail:.*}", other)
    return app


def make_gate_app(st):
    app = web.Application()

    async def models(r):
        return web.json_response(CATALOG)

    async def running(r):
        return web.json_response({"running": [{"model": m, "state": "ready"}
                                              for m in st.running]})

    async def chat(r):
        body = await r.json()
        st.gate_chats.append(body.get("model"))
        if getattr(st, "gate_sse", False):
            # Card-progress tests: stream three token deltas with a beat
            # between them so /queue can be polled mid-stream.
            resp = web.StreamResponse(
                status=200, headers={"Content-Type": "text/event-stream"})
            await resp.prepare(r)
            for tok in (b"one", b"two", b"three"):
                await resp.write(
                    b'data: {"choices":[{"delta":{"content":"' + tok + b'"}}]}\n\n')
                await asyncio.sleep(0.2)
            await resp.write(b"data: [DONE]\n\n")
            await resp.write_eof()
            return resp
        delay = getattr(st, "gate_delay", 0)
        if delay:
            # interruptible: teardown must not wait out a fake "model load"
            end = asyncio.get_running_loop().time() + delay
            while asyncio.get_running_loop().time() < end:
                await asyncio.sleep(0.05)
        if getattr(st, "gate_chat_status", 200) != 200:
            return web.json_response(
                {"error": {"message": "all inference is paused"}},
                status=st.gate_chat_status)
        if getattr(st, "gate_loads", False):
            st.running = [body.get("model")]   # this load landed
        return web.json_response({"via": "gate", "model": body.get("model"),
                                  "echo": body})

    async def unload(r):
        name = r.match_info["name"]
        st.unloads.append(name)
        st.running = [m for m in st.running if m != name]
        return web.Response(text="OK")

    async def status500(r):
        return web.json_response({"error": "boom"}, status=500)

    app.router.add_get("/v1/models", models)
    app.router.add_get("/running", running)
    app.router.add_post("/v1/chat/completions", chat)
    app.router.add_post("/api/models/unload/{name}", unload)
    return app


class Harness:
    """One scenario: fakes started, waitroom reloaded against them."""

    def __init__(self, running=(), healthy=True, hold=0.0, wait_s=1.0,
                 intent=None, lastswap=None, default_model=FLASH, swap_alive=True,
                 quantum=5.0, quantum_n=8, idle_switch=0.05,
                 lastmodel=None, park_wake=0.2):
        self.st = FakeState()
        self.st.healthy = healthy
        self.st.running = list(running)
        self.quantum, self.quantum_n, self.idle_switch = quantum, quantum_n, idle_switch
        self.park_wake = park_wake
        self.tmp = tempfile.mkdtemp(prefix="waitroom-test-")
        self.cfg_file = os.path.join(self.tmp, "config.yaml")
        self.intent_file = os.path.join(self.tmp, "waitroom-intent")
        self.lastswap_file = os.path.join(self.tmp, "waitroom-last-swap")
        self.default_file = os.path.join(self.tmp, "default-model")
        self.lastmodel_file = os.path.join(self.tmp, "last-model")
        with open(self.default_file, "w") as f:
            f.write(default_model)
        if lastmodel is not None:
            with open(self.lastmodel_file, "w") as f:
                f.write(lastmodel + "\n")
        if intent is not None:
            with open(self.intent_file, "w") as f:
                json.dump(intent, f)
        if lastswap is not None:
            with open(self.lastswap_file, "w") as f:
                f.write(repr(lastswap))
        self.hold, self.wait_s = hold, wait_s
        self._swap_alive = swap_alive
        self.clients = []
        self.client = None

    async def __aenter__(self):
        eng = TestClient(TestServer(make_engine_app(self.st)))
        await eng.start_server()
        self.clients = [eng]
        swap_url = ""
        if self._swap_alive:
            gate = TestClient(TestServer(make_gate_app(self.st)))
            await gate.start_server()
            self.clients.append(gate)
            swap_url = str(gate.make_url("")).rstrip("/")
        else:
            swap_url = "http://127.0.0.1:1"   # connection-refused
        engine_port = eng.make_url("").port
        # Model registry (llama-swap/config.yaml stand-in): same names/aliases
        # as the real catalog, every proxy pointed at this scenario's fake
        # engine so the fail-open port lookup is exercised for real.
        with open(self.cfg_file, "w") as f:
            f.write("models:\n")
            for name, alias, unit in ((FLASH, FLASH_ALIAS, "strata31"),
                                      (Q27, Q27_ALIAS, "llama-qwen"),
                                      (DS, DS_ALIAS, "strata-dsv41"),
                                      (COMFY, "comfyui", "comfyui")):
                f.write(f'  "{name}":\n')
                f.write(f'    aliases: ["{alias}"]\n')
                f.write(f'    cmd: /home/graffunder/llama-swap/unit-keepalive.sh {unit} 5\n')
                f.write(f'    proxy: http://127.0.0.1:{engine_port}\n')
                kind = "image" if name == COMFY else "text"
                f.write(f'    capabilities: {{in: [text], out: [{kind}]}}\n')
        os.environ.update({
            "MPU_MODELS_CONFIG": self.cfg_file,
            "WAITROOM_BACKEND": str(eng.make_url("")).rstrip("/"),
            "WAITROOM_SWAP": swap_url.rstrip("/"),
            "WAITROOM_WAIT_S": str(self.wait_s),
            "WAITROOM_POLL_S": "0.1",
            "WAITROOM_SWAP_HOLD_S": str(self.hold),
            "WAITROOM_INTENT_FILE": self.intent_file,
            "WAITROOM_LASTSWAP_FILE": self.lastswap_file,
            "WAITROOM_DEFAULT_FILE": self.default_file,
            "WAITROOM_LASTMODEL_FILE": self.lastmodel_file,
            "WAITROOM_PARK_WAKE_S": str(self.park_wake),
            # The hold-disarm watchdog runs as a background task with a settle
            # delay; tests must not wait out the production 2s.
            "WAITROOM_DISARM_SETTLE_S": "0.05",
            "WAITROOM_INTENT_TTL_S": "43200",
            "WAITROOM_QUANTUM_S": str(self.quantum),
            "WAITROOM_QUANTUM_N": str(self.quantum_n),
            "WAITROOM_IDLE_SWITCH_S": str(self.idle_switch),
        })
        importlib.reload(W)
        wr = web.Application()

        async def on_startup(app):
            from aiohttp import ClientSession
            app["session"] = ClientSession()
            app["swap"] = W.SwapState(app["session"])
            app["arb"] = W.Arbiter()

        async def on_cleanup(app):
            await app["session"].close()

        wr.on_startup.append(on_startup)
        wr.on_cleanup.append(on_cleanup)
        wr.router.add_route("*", "/{tail:.*}", W.handle)
        self.client = TestClient(TestServer(wr))
        await self.client.start_server()
        return self

    async def __aexit__(self, *a):
        await self.client.close()
        for c in self.clients:
            await c.close()

    async def post_chat(self, model=None, path="/v1/chat/completions"):
        payload = {} if model is None else {"model": model}
        async with self.client.post(path, json=payload) as r:
            return r.status, await r.json()

    async def post_json(self, payload, path="/v1/chat/completions"):
        async with self.client.post(path, json=payload) as r:
            return r.status, await r.json()

    def intent(self):
        try:
            with open(self.intent_file) as f:
                return json.load(f)
        except Exception:
            return None


async def t_loaded_rides():
    async with Harness(running=[FLASH]) as h:
        s, b = await h.post_chat(FLASH_ALIAS)
        ck(s == 200 and b["via"] == "gate", "loaded: rides through gatekeeper")
        ck(b["model"] == FLASH_ALIAS, "loaded: name forwarded as-is (no rewrite)")
        ck(h.intent() is None, "loaded: intent file untouched")


async def t_unknown_rewrites():
    async with Harness(running=[FLASH]) as h:
        s, b = await h.post_chat("gpt-4o-mini")
        ck(s == 200 and b["via"] == "gate", "unknown: routed through gatekeeper")
        ck(b["model"] == FLASH, "unknown: rewritten to the loaded model")


async def t_no_model_rewrites():
    async with Harness(running=[FLASH]) as h:
        s, b = await h.post_chat(None)
        ck(s == 200 and b["via"] == "gate", "no-model: routed through gatekeeper")
        ck(b["model"] == FLASH, "no-model: rewritten to default-model file")


async def t_effort_passthrough():
    # Spec 2026-12-04: the door rewrites reasoning_effort for NO model — the
    # harnesses pick the vocabulary, the engine's template enforces it. What
    # the caller sent is what the engine receives, DeepSeek included.
    async with Harness(running=[FLASH]) as h:
        s, b = await h.post_json({"model": DS, "messages": [],
                                  "chat_template_kwargs": {"reasoning_effort": "xhigh"}})
        ck(s == 200 and b["model"] == DS, "passthrough: DS choice survives loaded Qwen")
        ck(b["echo"]["chat_template_kwargs"]["reasoning_effort"] == "xhigh",
           "passthrough: xhigh reaches the DS engine verbatim")
    async with Harness(running=[DS]) as h:
        s, b = await h.post_json({"model": DS_ALIAS, "messages": [],
                                  "reasoning_effort": "medium"})
        ck(b["echo"]["reasoning_effort"] == "medium",
           "passthrough: no medium->62 rewrite for alias-resolved DS either")
    async with Harness(running=[FLASH]) as h:
        s, b = await h.post_json({"model": FLASH, "messages": [],
                                  "reasoning_effort": "minimal"})
        ck(b["echo"]["reasoning_effort"] == "minimal",
           "passthrough: Qwen ladder words untouched")
    ck(not hasattr(W, "guard_ds_effort") and not hasattr(W, "DS_EFFORT_TARGETS"),
       "passthrough: rewrite machinery fully removed from the door")


async def t_no_door_side_cap():
    # Spec 2026-12-04: the ENGINE limits and manages its queue — the door
    # admits. DeepSeek used to be held to one in-flight request; now it
    # admits like every other model.
    arb = W.Arbiter()
    got = [await arb.acquire(DS, 1.0) for _ in range(3)]
    ck(arb.inflight == 3 and arb.active == DS,
       "cap: door admits three DeepSeek requests at once")
    for e in got:
        arb.release(e)
    ck(arb.inflight == 0,
       "cap: releases return the arbiter to zero in-flight (hold keeps the name)")
    got2 = [await arb.acquire(FLASH, 1.0) for _ in range(2)]
    ck(arb.inflight == 2, "cap: Qwen still batches the same way")
    for e in got2:
        arb.release(e)


async def t_gate_matches_any_spelling():
    # Spec 2026-12-04: opt-out/schedule files hold ONE spelling while the
    # arbiter presents another. The gate canonicalizes BOTH sides through the
    # catalog, so an alias in the file still parks the canonical id; with the
    # catalog down it keeps model_on_demand's fail-open rule.
    import types

    def _norm(s):  # faithful copy of model_state._normalize_model's scope
        return " ".join(str(s).casefold().replace("-", " ").split())

    fake_mctl = types.SimpleNamespace(
        on_demand_blocked=lambda m, dis: any(_norm(m) == _norm(d) for d in dis),
        schedule_allows=lambda m, w, now=None: not any(
            _norm(k) == _norm(m) and not v.get("open", True) for k, v in w.items()),
    )
    st = types.SimpleNamespace(
        resolve=lambda n: {"deepseek v4.1 flash": DS, "strata dsv41": DS,
                           "qwen3.8 27b": Q27}.get(_norm(n), n))
    saved_mctl, saved_dis, saved_win = W.mctl, W.on_demand_disabled, W.schedule_windows
    try:
        W.mctl = fake_mctl
        W.schedule_windows = lambda now=None: {}
        # "strata-dsv41" is the true alias: it does NOT normalize to the
        # canonical id, which is exactly how the old gate failed open.
        W.on_demand_disabled = lambda: ["strata-dsv41"]
        gate = W.on_demand_gate(st)
        ck(gate(DS) is False, "gate: alias in file parks the canonical id")
        ck(gate(DS_ALIAS) is False, "gate: alias file parks alias requests too")
        ck(gate(FLASH) is True, "gate: unrelated model still allowed")
        W.on_demand_disabled = lambda: [DS]
        ck(gate("strata-dsv41") is False, "gate: canonical file parks alias requests")
        W.on_demand_disabled = lambda: []
        W.schedule_windows = lambda now=None: {"strata-dsv41": {"open": False}}
        ck(gate(DS) is False, "gate: alias-keyed window closes the canonical id")
        ck(gate(Q27) is True, "gate: open sky for models without a window")
        W.on_demand_disabled = lambda: ["strata-dsv41"]
        W.schedule_windows = lambda now=None: {}
        ck(W.on_demand_gate(None)(DS) is True,
           "gate: catalog down -> alias mismatch fails OPEN (never strands)")
    finally:
        W.mctl, W.on_demand_disabled, W.schedule_windows = saved_mctl, saved_dis, saved_win


async def t_stale_ride_rewrites():
    intent = {"model": FLASH, "stale_label": Q27_ALIAS, "at": time.time()}
    async with Harness(running=[FLASH], intent=intent) as h:
        s, b = await h.post_chat(Q27_ALIAS)
        ck(s == 200 and b["via"] == "gate", "stale: rides through gatekeeper")
        ck(b["model"] == FLASH, "stale: label rewritten to loaded (no swap-back)")
        ck(h.st.gate_chats == [FLASH], "stale: gate never saw the stale name")


async def t_reaffirm_keeps_stale():
    intent = {"model": Q27, "stale_label": FLASH_ALIAS, "at": time.time()}
    async with Harness(running=[FLASH], intent=intent) as h:
        s, b = await h.post_chat(Q27)
        ck(s == 200 and b["via"] == "gate", "reaffirm: swapped through gatekeeper")
        ck(b["model"] == Q27, "reaffirm: target name forwarded")
        it = h.intent()
        ck(it and it["model"] == Q27 and it["stale_label"] == FLASH_ALIAS,
           "reaffirm: intent rewritten keeping stale label")


async def t_new_choice_swaps():
    async with Harness(running=[FLASH]) as h:
        s, b = await h.post_chat(Q27_ALIAS)
        ck(s == 200 and b["via"] == "gate", "choice: swap through gatekeeper")
        ck(b["model"] == Q27_ALIAS, "choice: chosen name forwarded")
        it = h.intent()
        ck(it and it["model"] == Q27, "choice: intent written (canonical id)")


async def t_loaded_never_touches_intent():
    intent = {"model": Q27, "stale_label": None, "at": time.time()}
    async with Harness(running=[FLASH], intent=intent) as h:
        before = open(h.intent_file).read()
        s, b = await h.post_chat(FLASH_ALIAS)
        ck(s == 200 and b["via"] == "gate", "loaded+intent: still rides")
        ck(open(h.intent_file).read() == before,
           "loaded+intent: matching request does NOT void the intent")


async def t_hold_parks_then_swaps():
    now = time.time()
    async with Harness(running=[FLASH], hold=1.0, lastswap=now) as h:
        t0 = time.monotonic()
        s, b = await h.post_chat(Q27_ALIAS)
        dt = time.monotonic() - t0
        ck(s == 200 and b["model"] == Q27_ALIAS, "hold: parked then swapped")
        ck(dt >= 0.8, "hold: park actually waited for the hold to expire")
        it = h.intent()
        ck(it and it["model"] == Q27, "hold: intent written only at swap time")


async def t_media_hold_down_503():
    async with Harness(running=[COMFY], healthy=False, wait_s=0.4) as h:
        s, b = await h.post_chat(FLASH)
        ck(s == 503 and b.get("error", {}).get("type") == "waitroom_timeout",
           "media: comfy holding + engine down -> capped 503, comfy untouched")
        ck(h.st.gate_chats == [], "media: nothing forwarded to gatekeeper while comfy holds")


async def t_media_hold_recovers():
    h = Harness(running=[COMFY], healthy=False, wait_s=3.0)
    async with h:
        async def flip():
            await asyncio.sleep(0.3)
            h.st.healthy = True
        task = asyncio.ensure_future(flip())
        s, b = await h.post_chat(FLASH)
        await task
        ck(s == 200, "media: recovered engine serves (re-decide after wait)")


async def t_adopt_untracked_unknown():
    async with Harness(running=[], healthy=True) as h:
        s, b = await h.post_chat("gpt-4o-mini")
        ck(s == 200 and b["via"] == "gate", "adopt: engine-up-untracked goes through gate")
        ck(b["model"] == FLASH, "adopt: unknown rewritten to default for adoption")


async def t_adopt_untracked_named():
    async with Harness(running=[], healthy=True) as h:
        s, b = await h.post_chat(Q27)
        ck(s == 200 and b["via"] == "gate" and b["model"] == Q27,
           "adopt: named model forwarded to gate (its keepalive starts/adopts)")


async def t_empty_unknown_waits():
    async with Harness(running=[], healthy=False, wait_s=0.4) as h:
        s, b = await h.post_chat("gpt-4o-mini")
        ck(s == 503, "empty+unknown: waits for a model to appear (never summons a load)")


async def t_empty_body_400():
    async with Harness(running=[FLASH]) as h:
        async with h.client.post("/v1/chat/completions", data=b"") as r:
            ck(r.status == 400, "empty POST -> OpenAI-style 400")
            ck((await r.json()).get("error", {}).get("type") == "invalid_request_error",
               "empty POST: error has JSON body")


async def t_empty_named_loads():
    async with Harness(running=[], healthy=False) as h:
        s, b = await h.post_chat(Q27_ALIAS)
        ck(s == 200 and b["via"] == "gate" and b["model"] == Q27_ALIAS,
           "empty+named: forwarded immediately — llama-swap owns the cold load")


async def t_failopen_gate_dead():
    async with Harness(healthy=True, swap_alive=False) as h:
        s, b = await h.post_chat(FLASH)
        ck(s == 200 and b["via"] == "engine", "fail-open: gate dead -> direct :8085")


async def t_failopen_gate_dead_down():
    async with Harness(healthy=False, swap_alive=False, wait_s=0.4) as h:
        s, b = await h.post_chat(FLASH)
        ck(s == 503, "fail-open: gate dead + engine down -> wait -> 503")


async def t_catalog_passthrough():
    async with Harness(running=[FLASH]) as h:
        async with h.client.get("/v1/models") as r:
            d = await r.json()
        ids = [m["id"] for m in d["data"]]
        ck(r.status == 200 and FLASH in ids and Q27 in ids,
           "catalog: full llama-swap catalog served")
        ck(all(m.get("context_length") == 262144 for m in d["data"]),
           "catalog: context_length filled")


async def t_health_truth():
    async with Harness(running=[FLASH], healthy=True) as h:
        async with h.client.get("/health") as r:
            ck(r.status == 200, "health: up -> 200")
    async with Harness(running=[], healthy=False) as h:
        async with h.client.get("/health") as r:
            ck(r.status == 503, "health: down -> 503 (truth, no hold)")


async def t_nonchat_passthrough():
    async with Harness(running=[FLASH]) as h:
        async with h.client.get("/webui/index.html") as r:
            t = await r.text()
        ck(r.status == 200 and t == "ENGINE-OTHER", "non-chat: transparent to engine (webui)")


async def t_gate_pause_503_propagates():
    async with Harness(running=[FLASH]) as h:
        h.st.gate_chat_status = 503          # paused-gate style rejection
        s, b = await h.post_chat(FLASH)
        ck(s == 503, "pause-style 503 from gate surfaces to the caller")
        ck(h.st.engine_chats == [],
           "pause-style 503 does NOT silently bypass to the engine")


async def t_observed_swap_arms_hold():
    async with Harness(running=[FLASH], hold=60.0) as h:
        s, b = await h.post_chat(FLASH)          # warms the state view
        ck(s == 200, "observed: baseline ride ok")
        st = h.client.server.app["swap"]
        h.st.running = [Q27]                     # an outside swap happens
        await st.refresh(force=True)             # (as a later request would)
        ck(st.loaded_text == Q27, "observed: member-change seen")
        with open(h.lastswap_file) as f:
            ts = float(f.read())
        ck(ts > time.time() - 5, "observed: member-change armed the hold timestamp")
        route, _ = await W.decide(st, json.dumps({"model": FLASH}).encode())
        ck(route == "hold", "observed: a NEW choice against the fresh model parks")


async def t_extract_and_set_model():
    body = json.dumps({"model": 'a"b', "messages": []}).encode()
    ck(W.extract_model(body) == 'a"b', "extract: escaped quote in name")
    body2 = b'{"max_tokens": 100, "model": "\xd8\xad\xd9\x85 hello", "x": 1}'
    ck(W.extract_model(body2) == "﻽﻽ hello" or W.extract_model(body2),
       "extract: unicode escapes decode (no crash)")
    ck(W.extract_model(b'{"messages": []}') is None, "extract: absent -> None")
    big = b'{"pad": "' + b"x" * (W.MODEL_SCAN + 100) + b'", "model": "deep"}'
    ck(W.extract_model(big) == "deep", "extract: full-parse fallback past MODEL_SCAN")
    ck(W.set_model(b'{"model": "old", "m": 1}', "New Name") and
       json.loads(W.set_model(b'{"model": "old", "m": 1}', "New Name"))["model"] == "New Name"
       and json.loads(W.set_model(b'{"model": "old", "m": 1}', "New Name"))["m"] == 1,
       "set_model: rewritten in place, payload intact")
    inj = W.set_model(b'{"m": 1}', "N")
    ck(json.loads(inj) == {"model": "N", "m": 1}, "set_model: injected when field absent")
    ck(json.loads(W.set_model(b"{}", "N")) == {"model": "N"}, "set_model: injected into {}")
    ck(W.set_model(b'not json', "x") == b'not json', "set_model: non-object -> unchanged")


async def t_hold_math():
    async with Harness(running=[FLASH], hold=0.0) as h:
        st = W.SwapState(h.client.session)
        ck(st.hold_remaining() == 0.0, "hold: disabled (0) always 0")
        st2 = W.SwapState(h.client.session)
        st2.last_swap = time.time()
        W.SWAP_HOLD_S = 180.0
        ck(170.0 < st2.hold_remaining() <= 180.0, "hold: fresh swap ~ full hold left")


async def t_queue_serializes_two_models():
    """Two clients, two models: the second waits for the first, then gets the
    slot. This is the 2026-11-16 "war between picking" behaviour."""
    async with Harness(running=[FLASH], quantum=5.0, idle_switch=0.2,
                       wait_s=10.0) as h:
        h.st.gate_delay = 0.5
        arb = h.client.server.app["arb"]
        t1 = asyncio.create_task(h.post_chat(FLASH))
        await asyncio.sleep(0.15)
        t2 = asyncio.create_task(h.post_chat(Q27))
        await asyncio.sleep(0.2)
        snap = arb.snapshot()
        ck(snap["active"] == FLASH, "queue: first model holds the slot")
        ck(any(w["model"] == Q27 for w in snap["waiting"]),
           "queue: the other model is parked, not dropped")
        s1, _ = await t1
        s2, _ = await t2
        ck(s1 == 200 and s2 == 200, "queue: both models eventually served")
        ck(h.st.gate_chats == [FLASH, Q27],
           "queue: arrival order kept, no interleaved model loads")
        ck(arb.inflight == 0, "queue: slot released at the end")


async def t_queue_timeout_is_clear_503():
    async with Harness(running=[FLASH], quantum=30.0, idle_switch=30.0,
                       wait_s=0.3) as h:
        h.st.gate_delay = 1.2
        arb = h.client.server.app["arb"]
        t1 = asyncio.create_task(h.post_chat(FLASH))
        await asyncio.sleep(0.15)
        s2, b2 = await h.post_chat(Q27)
        ck(s2 == 503, "queue: displaced model gets 503, not a stalled 502")
        ck(b2.get("error", {}).get("type") == "queue_timeout",
           "queue: 503 says it was a queue wait")
        ck(b2.get("queue", {}).get("active") == FLASH,
           "queue: 503 names the model holding the slot")
        s1, _ = await t1
        ck(s1 == 200, "queue: the holder is never killed to satisfy the queue")
        ck(arb.inflight == 0, "queue: slot released after timeout path")


async def t_glaiss_rides_loaded():
    # Spec 2026-12-10: naming "GlAIss" rides the LOADED model. The name is
    # rewritten, the client's effort word is CONSUMED and translated to the
    # engine's vocabulary, and the intent file is never touched.
    async with Harness(running=[FLASH]) as h:
        s, b = await h.post_json({"model": "GlAIss", "messages": [],
                                  "reasoning_effort": "xhigh"})
        ck(s == 200 and b["via"] == "gate", "glaiss: rides through the gatekeeper")
        ck(b["model"] == FLASH, "glaiss: name rewritten to the loaded model")
        ck(b["echo"].get("reasoning_effort") is None,
           "glaiss: client effort word consumed, not forwarded raw")
        ck(b["echo"].get("chat_template_kwargs", {}).get("reasoning_effort") == "xhigh",
           "glaiss: xhigh rides Qwen 3.8's top tier via template kwargs")
        ck(h.intent() is None, "glaiss: intent file untouched")
        # Hermes shape: extra_body injects chat_template_kwargs.reasoning_effort
        # on EVERY call — the client's GlAIss word must outrank that default.
        s, b = await h.post_json({"model": "GlAIss", "messages": [],
                                  "reasoning_effort": "high",
                                  "chat_template_kwargs": {"reasoning_effort": "xhigh"}})
        ck(b["echo"].get("chat_template_kwargs", {}).get("reasoning_effort") == "medium",
           "glaiss: the GlAIss word outranks an injected harness default")
        ck(b["echo"].get("reasoning_effort") is None,
           "glaiss: the consumed word never rides in the body twice")


async def t_glaiss_cold_box_waits():
    async with Harness(running=[], healthy=False, wait_s=0.4) as h:
        s, _ = await h.post_chat("GlAIss")
        ck(s == 503, "glaiss: cold box waits — GlAIss never summons a load")


async def t_glaiss_effort_map():
    m = W.GLAISS_EFFORT_BY_FAMILY
    ck(all(m[f]["off"].get("enable_thinking") is False
           for f in ("qwen38", "qwen4", "ds")),
       "glaiss map: off is ALWAYS enable_thinking=false (Qwen/DS families)")
    ck(m["glm"]["off"]["reasoning_effort"] == "none",
       "glaiss map: GLM off rides the template word 'none'")
    ck(m["qwen38"]["high"] == {"reasoning_effort": "medium"},
       "glaiss map: Qwen 3.8 has no native high — rides medium")
    ck(m["qwen4"]["high"]["reasoning_effort"] == "high" and
       m["ds"]["high"]["reasoning_effort"] == "high" and
       m["glm"]["high"]["reasoning_effort"] == "high",
       "glaiss map: high rides the native high tier on the other families")
    ck(m["qwen38"]["xhigh"]["reasoning_effort"] == "xhigh" and
       m["qwen4"]["xhigh"]["reasoning_effort"] == "xhigh" and
       m["ds"]["xhigh"]["reasoning_effort"] == "max" and
       m["glm"]["xhigh"]["reasoning_effort"] == "max",
       "glaiss map: xhigh is ALWAYS the model's highest tier")
    ck(m["ds"]["medium"]["reasoning_effort"] == "62",
       "glaiss map: DeepSeek medium rides the numeric 62")
    ck(all(W.model_effort_family(n) == f
           for n, f in (("Qwen 3.8 Flash Next Q4", "qwen38"),
                        ("Qwen 4.0 35B A3B Q4", "qwen4"),
                        (DS, "ds"),
                        ("GLM-5.3 Flash Maya-M", "glm"))),
       "glaiss map: every catalog model resolves to a family")


async def t_glaiss_arbiter_rides_active():
    # "The request will not hang on to the old model or make it switch back":
    # a GlAIss waiter is re-tagged onto whatever holds the slot, immediately.
    arb = W.Arbiter()
    e_a = await arb.acquire("A", 5.0)
    v = await asyncio.wait_for(arb.acquire("B", 2.0, virtual="GlAIss"), 1.0)
    ck(v["model"] == "A" and arb.active == "A",
       "glaiss arbiter: rode the active model — no switch to the old name")
    arb.release(v)
    arb.release(e_a)


async def t_glaiss_disabled_still_rides():
    # A model the operator parked (on-demand off) that is STILL loaded: GlAIss
    # has no opinion about which model runs, so it keeps riding — it must not
    # stall behind the on-demand gate meant for name-specific traffic.
    off = set()
    arb = W.Arbiter(allowed=lambda m: m not in off)
    e_a = await arb.acquire("A", 5.0)
    off.add("A")
    v = await asyncio.wait_for(arb.acquire("A", 2.0, virtual="GlAIss"), 1.0)
    ck(v["model"] == "A",
       "glaiss arbiter: disabled-but-loaded model still rides for GlAIss")
    arb.release(v)
    arb.release(e_a)


async def t_glaiss_queue_card_shows_virtual():
    # A GlAIss request rides the busy slot (same-model affinity: never waits
    # for its own load, never triggers a switch); the processing card shows
    # the PHYSICAL name. The waiting snapshot still carries the virtual name
    # for cards of queued virtuals (Spec 2026-12-10).
    async with Harness(running=[FLASH], quantum=30.0, wait_s=10.0) as h:
        h.st.gate_delay = 0.4
        arb = h.client.server.app["arb"]
        t1 = asyncio.create_task(h.post_chat(FLASH))
        await asyncio.sleep(0.1)
        t2 = asyncio.create_task(h.post_json({"model": "GlAIss", "messages": []}))
        await asyncio.sleep(0.15)
        infl = arb.snapshot().get("inflight_requests") or []
        ck(any(e.get("model") == FLASH for e in infl),
           "glaiss queue: the processing card shows the physical model name")
        ck(not [e for e in arb.snapshot()["waiting"] if e.get("virtual")],
           "glaiss queue: GlAIss never sits in the queue behind its own model")
        (s1, _), (s2, b2) = await asyncio.gather(t1, t2)
        ck(s1 == 200 and s2 == 200 and b2["model"] == FLASH,
           "glaiss queue: both served; GlAIss ran on the loaded model, no switch")
        arb._q.append({"model": "Qwen 4.0 35B A3B Q4", "at": time.monotonic(),
                       "seq": 9999, "admitted": False, "manual": False,
                       "pchars": None, "ptok": None, "mtok": None,
                       "virtual": "GlAIss"})
        w = [e for e in arb.snapshot()["waiting"]
             if e["model"] == "Qwen 4.0 35B A3B Q4"]
        arb._q.pop()
        ck(len(w) == 1 and w[0]["virtual"] == "GlAIss" and not w[0]["blocked"],
           "glaiss queue: waiting cards name GlAIss; never parked as blocked")


async def t_glaiss_in_catalog():
    # /v1/models must always list GlAIss, first, with the MIN catalog context.
    async with Harness(running=[FLASH]) as h:
        async with h.client.get("/queue") as _r:   # warms the door's state cache
            pass
        async with h.client.get("/v1/models") as r:
            d = await r.json()
        g = next((m for m in d["data"] if m["id"] == "GlAIss"), None)
        ck(g is not None and d["data"][0]["id"] == "GlAIss",
           "glaiss catalog: GlAIss is listed (first)")
        ck(g["context_length"] == 262144,
           "glaiss catalog: advertises the minimum catalog context")
        ck(bool(g["loaded"]), "glaiss catalog: GlAIss reads loaded while a model is up")
    async with Harness(running=[], healthy=False) as h:
        async with h.client.get("/queue") as _r:
            pass
        async with h.client.get("/v1/models") as r:
            d = await r.json()
        g = next((m for m in d["data"] if m["id"] == "GlAIss"), None)
        ck(g is not None and not g["loaded"],
           "glaiss catalog: GlAIss reads unloaded on a cold box (but never summons one)")


async def t_queue_affinity_same_model_runs_together():
    async with Harness(running=[FLASH], quantum=30.0, wait_s=10.0) as h:
        h.st.gate_delay = 0.4
        arb = h.client.server.app["arb"]
        t1 = asyncio.create_task(h.post_chat(FLASH))
        await asyncio.sleep(0.05)
        t2 = asyncio.create_task(h.post_chat(FLASH_ALIAS))
        await asyncio.sleep(0.15)
        ck(arb.inflight == 2,
           "queue: a conversation on the loaded model never waits (affinity)")
        await asyncio.gather(t1, t2)
        ck(arb.inflight == 0, "queue: both released")


async def t_queue_releases_after_upstream_error():
    async with Harness(running=[FLASH]) as h:
        h.st.gate_chat_status = 500
        s, _ = await h.post_chat(FLASH)
        ck(s == 500, "queue: upstream error surfaced unchanged")
        arb = h.client.server.app["arb"]
        ck(arb.inflight == 0, "queue: slot released after an error (no wedge)")


async def t_queue_endpoint_reports_state():
    async with Harness(running=[FLASH]) as h:
        async with h.client.get("/queue") as r:
            d = await r.json()
        ck(r.status == 200 and d.get("loaded") == FLASH,
           "queue: /queue reports the loaded model")
        ck("waiting" in d and "active" in d and "inflight" in d,
           "queue: /queue exposes wait list and in-flight count")


async def t_failopen_uses_model_port():
    """Gatekeeper gone: the request fails open to the model's own port from the
    registry (per-engine ports, 2026-11-16)."""
    async with Harness(running=[FLASH], swap_alive=False) as h:
        s, b = await h.post_chat(FLASH)
        ck(s == 200 and b.get("via") == "engine",
           "failopen: routed to the model's own port from the registry")


# ------------------------------------------------- last-used stickiness tests

async def t_lastmodel_observed_record():
    async with Harness(running=[FLASH]) as h:
        s, _ = await h.post_chat(FLASH)            # warms the state view
        ck(s == 200, "lastmodel: baseline ride ok")
        try:
            got = open(h.lastmodel_file).read().strip()
        except FileNotFoundError:
            got = None
        ck(got == FLASH, "lastmodel: observed load is recorded")
        st = h.client.server.app["swap"]
        h.st.running = [DS]                        # an outside swap happens
        await st.refresh(force=True)
        ck(open(h.lastmodel_file).read().strip() == DS,
           "lastmodel: swap updates the record")
        h.st.running = [COMFY]                     # media takes the slot...
        await st.refresh(force=True)
        ck(open(h.lastmodel_file).read().strip() == DS,
           "lastmodel: media engine is never recorded as last-used")


async def t_default_name_prefers_lastmodel():
    # Empty box, engine up, name-less request: the adoption name comes from
    # the last-served model, NOT the default-model file (Spec 2026-11-18).
    async with Harness(running=[], healthy=True, lastmodel=DS) as h:
        s, b = await h.post_chat(None)
        ck(s == 200 and b["model"] == DS,
           "lastmodel: name-less adopt request names the last-served model")


async def t_current_model_chain():
    """current-model.sh: last-model > fresh intent > default file."""
    import subprocess
    tmp = tempfile.mkdtemp(prefix="cmtest-")
    last = os.path.join(tmp, "last-model")
    intent = os.path.join(tmp, "waitroom-intent")
    dflt = os.path.join(tmp, "default-model")
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "current-model.sh")
    with open(dflt, "w") as f:
        f.write("Default Model M")
    env = dict(os.environ, WAITROOM_LASTMODEL_FILE=last,
               WAITROOM_INTENT_FILE=intent, WAITROOM_DEFAULT_FILE=dflt,
               WAITROOM_INTENT_TTL_S="43200")

    def run():
        r = subprocess.run(["bash", script], capture_output=True, text=True,
                           env=env)
        return r.stdout.strip()

    ck(run() == "Default Model M", "current-model: nothing -> default file")
    with open(intent, "w") as f:
        json.dump({"model": "Intent Model", "at": time.time()}, f)
    ck(run() == "Intent Model", "current-model: fresh intent wins over default")
    with open(intent, "w") as f:
        json.dump({"model": "Intent Model", "at": time.time() - 100000}, f)
    ck(run() == "Default Model M", "current-model: stale intent -> default")
    with open(intent, "w") as f:
        json.dump({"model": "Intent Model", "at": time.time()}, f)
    with open(last, "w") as f:
        f.write("Last Model\n")
    ck(run() == "Last Model", "current-model: last-model wins over fresh intent")


# ------------------------------------------------------- cancel-override tests

async def t_cancel_before_first_byte_overrides():
    """Spec's wrong-model mistake: request names another model, client aborts
    while it is still 'loading'. The forward must die, the hysteresis hold
    must be disarmed, llama-swap must be told to unload the target, and the
    corrected choice must be served without the park."""
    async with Harness(running=[FLASH], hold=180.0, wait_s=30.0) as h:
        h.st.gate_delay = 3.0
        arb = h.client.server.app["arb"]
        t = asyncio.create_task(h.client.post("/v1/chat/completions",
                                              json={"model": Q27_ALIAS}))
        await asyncio.sleep(0.5)
        ck(h.st.gate_chats == [Q27_ALIAS],
           "cancel: wrong-model request reached the gatekeeper")
        ck(float(open(h.lastswap_file).read()) > time.time() - 5,
           "cancel: the swap armed the hysteresis hold")
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
        await asyncio.sleep(2.5)         # watcher poll + background unload
        ck(Q27 in h.st.unloads,
           "cancel: llama-swap asked to unload the cancelled target")
        ck(float(open(h.lastswap_file).read()) == 0.0,
           "cancel: hysteresis disarmed by the cancel")
        ck(arb.inflight == 0 and arb.active is None,
           "cancel: queue slot handed over immediately")
        ck(open(h.lastmodel_file).read().strip() == FLASH,
           "cancel: last-used record stays on the model before it")
        h.st.gate_delay = 0.2
        t0 = time.monotonic()
        s, b = await h.post_chat(DS)
        ck(s == 200 and b["model"] == DS, "cancel: corrected model served")
        ck(time.monotonic() - t0 < 1.5,
           "cancel: corrected model did NOT sit behind the 180s hold")


async def t_failed_swap_disarms_hold():
    """2026-12-18, Spec: "I tried loading qfn a few times, in different ways.
    Nothing worked." The swap armed the hysteresis hold, llama-swap's engine
    never started (systemd killed port-guard's wait inside the default 90s
    TimeoutStartSec), and every retry re-armed 600s — so the box parked behind
    a model that was never loaded, forever."""
    async with Harness(running=[FLASH], hold=180.0, wait_s=30.0) as h:
        h.st.gate_chat_status = 500        # llama-swap: upstream died at once
        s, _ = await h.post_chat(Q27)
        ck(s == 500, "failed-swap: the failure status still reaches the caller")
        ck(h.st.gate_chats == [Q27], "failed-swap: the swap reached the gatekeeper")
        ck(h.st.running == [FLASH], "failed-swap: the target never started")
        await asyncio.sleep(0.4)           # the disarm is a background task
        ck(float(open(h.lastswap_file).read()) == 0.0,
           "failed-swap: the hold the failed swap armed was disarmed")
        st = h.client.server.app["swap"]
        ck(st.last_swap == 0.0, "failed-swap: the door's own hold is cleared")
        route, _ = await W.decide(st, json.dumps({"model": DS}).encode())
        ck(route != "hold", "failed-swap: a later choice is not parked")


async def t_started_swap_keeps_hold():
    """The disarm must not weaken a swap that DID start: the hold is what keeps
    a freshly loaded model from being evicted by the next stray request."""
    async with Harness(running=[FLASH], hold=180.0, wait_s=30.0) as h:
        h.st.gate_loads = True                 # the gate's /running gains the model
        s, b = await h.post_chat(Q27)
        ck(s == 200 and b["model"] == Q27, "started-swap: the swap is served")
        ck(h.st.running == [Q27], "started-swap: the target is now running")
        await asyncio.sleep(0.4)               # the disarm task has settled
        ck(float(open(h.lastswap_file).read()) > 0.0,
           "started-swap: the hold for a real swap stays armed")


async def t_cancel_parked_in_hold_never_swaps():
    now = time.time()
    async with Harness(running=[FLASH], hold=30.0, lastswap=now, wait_s=30.0,
                       park_wake=0.2) as h:
        h.st.gate_delay = 0.3
        t = asyncio.create_task(h.client.post("/v1/chat/completions",
                                              json={"model": Q27}))
        await asyncio.sleep(0.6)          # several wake-ups, still parked
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
        await asyncio.sleep(0.5)
        ck(h.st.gate_chats == [], "parked-cancel: parked choice never forwarded")
        ck(h.st.unloads == [], "parked-cancel: nothing unloaded")
        ck(float(open(h.lastswap_file).read()) >= now - 1,
           "parked-cancel: an existing hold is left armed")


async def t_wait_path_cancel_abandons():
    async with Harness(running=[COMFY], healthy=False, wait_s=30.0) as h:
        t = asyncio.create_task(h.client.post("/v1/chat/completions",
                                              json={"model": FLASH}))
        await asyncio.sleep(0.5)
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
        await asyncio.sleep(0.4)
        ck(h.st.gate_chats == [], "wait-cancel: abandoned waiter never forwards")


async def t_arbiter_acquire_cancel_no_ghost():
    async with Harness(running=[FLASH], quantum=30.0, idle_switch=30.0,
                       wait_s=30.0) as h:
        h.st.gate_delay = 0.8
        arb = h.client.server.app["arb"]
        t1 = asyncio.create_task(h.post_chat(FLASH))
        await asyncio.sleep(0.15)

        async def queued():
            return await arb.acquire("Ghost Model", 30.0)

        t2 = asyncio.create_task(queued())
        await asyncio.sleep(0.2)
        ck(any(w["model"] == "Ghost Model" for w in arb.snapshot()["waiting"]),
           "acquire-cancel: ghost queued first")
        t2.cancel()
        try:
            await t2
        except asyncio.CancelledError:
            pass
        ck(not any(w["model"] == "Ghost Model" for w in arb.snapshot()["waiting"]),
           "acquire-cancel: cancelled waiter removes itself")
        s1, _ = await t1
        ck(s1 == 200 and arb.inflight == 0, "acquire-cancel: holder unaffected")


async def t_stream_token_counter():
    """The door's per-request counter (Spec 2026-12-01: every model's card
    shows progress) must count SSE token lines even when chunks split a line
    mid-way, ignore role-only deltas and [DONE], and survive junk without
    breaking the proxy or inflating the count."""
    progress = {"started": True, "tokens": 0, "streaming": False}
    sse = (b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
           b'data: {"choices":[{"delta":{"content":"Hel"}}]}\n\n'
           b'data: {"choices":[{"delta":{"content":"lo"}}]}\n\n'
           b'data: {"choices":[{"delta":{"reasoning_content":"hmm"}}]}\n\n'
           b'data: [DONE]\n\n')
    for i in range(0, len(sse), 7):          # awkward 7-byte chunk splits
        W._count_stream_tokens(sse[i:i + 7], progress)
    ck(progress["tokens"] == 3,
       "counter: content + reasoning deltas count, role-only/[DONE] do not")
    ck(progress["streaming"] is True, "counter: streaming flips on first token")
    ck(progress.get("_buf") == b"", "counter: buffer drains when the stream ends")
    W._count_stream_tokens(b"not sse at all\n", progress)
    W._count_stream_tokens(b'data: {broken json\n', progress)
    ck(progress["tokens"] == 3, "counter: junk never breaks or inflates the count")


async def t_card_progress_flows_through_queue_state():
    """Spec 2026-12-01: the door counts generated tokens per request from the
    SSE stream it already proxies, and the /queue snapshot exposes
    started/tokens/streaming/max_tokens per request — so a request card shows
    its own prefill/generation progress for EVERY engine, not just the ones
    with a live metrics block."""
    async with Harness(running=[Q27], quantum=30.0, idle_switch=30.0,
                       wait_s=30.0) as h:
        h.st.gate_sse = True
        t = asyncio.create_task(
            h.client.post("/v1/chat/completions",
                          json={"model": Q27, "max_tokens": 99}))
        max_seen, seen = 0, None
        for _ in range(200):
            await asyncio.sleep(0.05)
            async with h.client.get("/queue") as r:
                snap = await r.json()
            reqs = snap.get("inflight_requests") or []
            if reqs:
                seen = reqs[0]
                max_seen = max(max_seen, seen.get("tokens") or 0)
                if max_seen >= 3 and seen.get("streaming"):
                    break
        resp = await t
        status = resp.status
        await resp.read()
        ck(status == 200, "card-progress: stream completed through the door")
        ck(seen is not None, "card-progress: request visible in /queue mid-stream")
        ck(seen.get("started") is True, "card-progress: started flag set")
        ck(seen.get("streaming") is True, "card-progress: streaming flag set")
        ck(max_seen == 3, "card-progress: token count matches the three deltas")
        ck(seen.get("max_tokens") == 99, "card-progress: caller's max_tokens carried")
        ck(seen.get("waited_s") is not None,
           "card-progress: waited_s still present for the card's wait fields")


# ---------------------------------------------- 2026-12-05 never-fail batch

async def t_cancel_load_stands_down_for_queued_waiter():
    """A cancelled load must not shoot down a SECOND caller waiting for the
    same model: the unload loop sees the queued waiter and stands down (Spec
    2026-12-05 — the old loop only watched the ACTIVE holder, so a re-pick
    that had not acquired a slot yet got its load killed under it)."""
    async with Harness(running=[FLASH], quantum=30.0, idle_switch=30.0,
                       wait_s=30.0) as h:
        arb = h.client.server.app["arb"]
        swap = h.client.server.app["swap"]
        sess = h.client.server.app["session"]

        async def hold_slot():
            return await arb.acquire(FLASH, 30.0)

        slot = asyncio.create_task(hold_slot())
        await asyncio.sleep(0.2)

        async def queued():
            return await arb.acquire(DS, 30.0)

        w = asyncio.create_task(queued())
        await asyncio.sleep(0.3)
        ck(any(x["model"] == DS for x in arb.snapshot()["waiting"]),
           "standdown-queue: a DS waiter is queued behind the slot holder")
        before = len(h.st.unloads)
        await W._cancel_load(sess, swap, arb, DS, time.time(), None)
        ck(len(h.st.unloads) == before,
           "standdown-queue: the queued waiter stopped the cancel unload")
        w.cancel()
        slot.cancel()
        for tsk in (w, slot):
            try:
                await tsk
            except asyncio.CancelledError:
                pass


async def t_cancel_load_stands_down_for_fresh_intent():
    """A re-pick (console Load button / harness re-request) that lands during
    the cancel writes a NEWER intent naming the model — the unload loop must
    stand down instead of fighting the new load (the 'half the time the load
    button doesn't work' fingerprint)."""
    async with Harness(running=[FLASH], wait_s=30.0) as h:
        arb = h.client.server.app["arb"]
        swap = h.client.server.app["swap"]
        sess = h.client.server.app["session"]
        with open(h.intent_file, "w") as f:
            json.dump({"model": DS, "at": time.time() + 30.0}, f)  # newer than the cancel
        before = len(h.st.unloads)
        await W._cancel_load(sess, swap, arb, DS, time.time(), None)
        ck(len(h.st.unloads) == before,
           "standdown-intent: a newer intent for the target stops the unload")


async def t_cancel_clears_the_stale_intent():
    """The cancelled request's own intent (which named the model it was
    loading) must be cleared by the cancel — otherwise the idle backstops
    would restore a model whose caller left (Spec 2026-12-05)."""
    async with Harness(running=[FLASH], hold=180.0, wait_s=30.0) as h:
        h.st.gate_delay = 3.0
        with open(h.intent_file, "w") as f:
            json.dump({"model": Q27, "at": time.time()}, f)
        t = asyncio.create_task(h.client.post("/v1/chat/completions",
                                              json={"model": Q27_ALIAS}))
        await asyncio.sleep(0.5)
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
        await asyncio.sleep(2.5)         # watcher poll + background unload
        ck(Q27 in h.st.unloads,
           "intent-clear: the cancelled load is being cancelled")
        ck(h.intent() is None, "intent-clear: the stale intent is gone from disk")


async def t_held_requests_visible_in_state():
    """Spec 2026-12-05: a request parked in the hysteresis hold was invisible
    to /state — it must show with its model, phase and wait time, and vanish
    the moment it is gone."""
    now = time.time()
    async with Harness(running=[FLASH], hold=30.0, lastswap=now,
                       wait_s=30.0, park_wake=0.2) as h:
        t = asyncio.create_task(h.client.post("/v1/chat/completions",
                                              json={"model": DS}))
        await asyncio.sleep(0.8)
        async with h.client.get("/state") as r:
            d = await r.json()
        held = d.get("held_requests") or []
        ck(any(x.get("model") == DS for x in held),
           "held: the parked request shows in /state")
        ck(any(x.get("phase") == "hold" for x in held),
           "held: the hold phase is named")
        ck(all(x.get("waited_s") is not None for x in held),
           "held: the wait time rides along")
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
        await asyncio.sleep(0.5)
        async with h.client.get("/state") as r:
            d = await r.json()
        ck(not (d.get("held_requests") or []),
           "held: a departed request leaves the list")


async def t_manual_swap_immediate_handoff():
    """Spec 2026-12-08: an operator switch (console Load / swap-to probe, the
    entry marked manual) takes the slot the MOMENT the old model's streams
    drain — the quantum and idle-switch timers never gate an explicit switch.
    A live stream is still never cut."""
    q0, i0 = W.QUANTUM_S, W.IDLE_SWITCH_S
    W.QUANTUM_S, W.IDLE_SWITCH_S = 1000.0, 500.0
    try:
        arb = W.Arbiter()
        a = await arb.acquire(FLASH, 1.0)
        arb.release(a)                          # drained; timers would now hold ~1000s
        b = await arb.acquire(DS, 1.0, manual=True)
        ck(b["admitted"] and arb.active == DS,
           "manual: an operator switch hops the drained slot immediately")
        arb.release(b)
        s = await arb.acquire(DS, 1.0)          # a stream is running on DS
        task = asyncio.create_task(arb.acquire(FLASH, 1.0, manual=True))
        await asyncio.sleep(0.2)
        ck(not task.done(),
           "manual: a live stream is never cut — the hop waits for it to drain")
        arb.release(s)
        m = await asyncio.wait_for(task, 0.5)
        ck(m["admitted"] and arb.active == FLASH,
           "manual: the hop lands the moment the stream ends")
        arb.release(m)
        try:
            c = await arb.acquire(DS, 0.4)      # normal traffic is still gated
            admitted = c["admitted"]
        except W.QueueTimeout:
            admitted = False
        ck(not admitted,
           "manual: without the flag the quantum/idle wait still applies")
    finally:
        W.QUANTUM_S, W.IDLE_SWITCH_S = q0, i0


async def t_manual_swap_intent_detection():
    """A manual handoff fires only for the model of a JUST-written swap
    intent (fresh within MANUAL_SWAP_IMMEDIATE_S, aliases resolved)."""
    fd, path = tempfile.mkstemp(prefix=".t-manual-intent-")
    os.close(fd)
    old = W.INTENT_FILE
    W.INTENT_FILE = path
    try:
        def put(model, age_s):
            with open(path, "w") as f:
                json.dump({"model": model, "at": time.time() - age_s}, f)
        put(DS, 5)
        ck(W.manual_swap_target(DS), "manual-intent: a fresh intent names its operator target")
        ck(not W.manual_swap_target(FLASH), "manual-intent: only the intent model qualifies")
        put(DS, 200)
        ck(not W.manual_swap_target(DS), "manual-intent: a stale intent grants no override")
        put("ds-alias", 5)
        ck(W.manual_swap_target(DS, lambda x: DS if x == "ds-alias" else x),
           "manual-intent: an alias intent resolves like the door resolves names")
    finally:
        W.INTENT_FILE = old
        os.unlink(path)


async def t_swap_probe_tagged_invisible():
    # Issue #2: the swap-to.sh switch probe (which the console's Load button
    # also runs) is machinery, not traffic. It still occupies the slot and
    # warms the engine — but every snapshot must TAG it so the console never
    # grows a "card of its own" while a model loads.
    probe_body = ('{"model":"' + FLASH + '","messages":[{"role":"user",'
                  '"content":"model switch probe. Reply with exactly: ok"}],'
                  '"max_tokens":512}').encode()
    ck(W.is_swap_probe(probe_body),
       "probe: swap-to.sh's canned body reads as a switch probe")
    ck(not W.is_swap_probe(b'{"model":"M","messages":[{"role":"user",'
                           b'"content":"hello"}]}'),
       "probe: ordinary traffic is not a probe")
    ck(not W.is_swap_probe(b""), "probe: empty body is never a probe")
    ck(not W.is_swap_probe(None),  # type: ignore[arg-type]
       "probe: a missing body is never a probe")
    async with Harness(running=[FLASH], quantum=30.0, wait_s=10.0) as h:
        arb = h.client.server.app["arb"]
        e_probe = await arb.acquire(FLASH, 5.0, probe=True)
        e_user = await arb.acquire(FLASH, 5.0)
        infl = arb.snapshot()["inflight_requests"]
        ck(any(e["probe"] for e in infl),
           "probe: the inflight snapshot tags the switch probe")
        ck(any(not e["probe"] for e in infl),
           "probe: ordinary traffic stays untagged in the same snapshot")
        arb.release(e_probe)
        arb.release(e_user)
        he = W._held_add(FLASH, "hold", 10, probe=True)
        try:
            ck(any(x["probe"] for x in W.held_snapshot()),
               "probe: a probe parked at the door is tagged in held_requests")
        finally:
            W._held_drop(he)
        hn = W._held_add(FLASH, "hold", 10)
        try:
            ck(all(not x["probe"] for x in W.held_snapshot()),
               "probe: ordinary held requests stay untagged")
        finally:
            W._held_drop(hn)


TESTS = [v for k, v in sorted(globals().items()) if k.startswith("t_")]


async def main():
    for t in TESTS:
        try:
            await t()
        except Exception as e:
            ck(False, f"{t.__name__} raised {type(e).__name__}: {e}")
    print(f"\n{CHECKS - len(FAILS)}/{CHECKS} checks passed")
    if FAILS:
        print("FAILED:", *FAILS, sep="\n  - ")
        sys.exit(1)
    print("ALL GREEN")


if __name__ == "__main__":
    asyncio.run(main())
