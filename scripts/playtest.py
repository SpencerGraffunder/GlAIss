#!/usr/bin/env python3
"""GlAIss console PLAYTEST — the loop that DSH Game Studio (github.com/
ZSeven-W/dsh-game-studio, r/LocalLLaMA Nov 2026) proves agents need: after
every change the agent itself drives the real UI in a headless browser and
reads back OBSERVED behavior — phases, errors, screenshots — instead of
trusting endpoint 200s. A green pytest run plus a green playtest is the bar
before saying a UI change is done.

Honesty rails (same ideas as game_studio_playtest):
  * The synthetic card state drives the PAGE'S OWN render functions through
    a page-world script tag — the console's equivalent of __autoplay. If the
    page world cannot be reached the playtest FAILS, it never guesses.
  * Results cross worlds through documentElement.dataset (the shared DOM);
    window expandos are world-local in camoufox and would fake "no data".
  * Every phase writes a screenshot next to the JSON report, so the caller
    (the agent) can LOOK at what the user would see.
  * Exit code 0 only when every check passed; failures print which phase.

Run (llpc):
    timeout 240 ~/.venvs/camoufox/bin/python scripts/playtest.py
    # options: --url http://127.0.0.1:8899/  --out <dir for report+screens>
"""
import argparse, json, sys, time
from pathlib import Path

from camoufox.sync_api import Camoufox

DESKTOP = {"width": 1440, "height": 900}
PHONE = {"width": 390, "height": 844}
TABS = ["logs", "metrics", "models", "services"]
CHARTS = ["power-chart", "ram-chart", "vram-chart", "tps-chart"]

# Runs in the PAGE world (add_script_tag): can see the page's top-level
# consts (state, renderQueue, engineSplit) that page.evaluate cannot.
BASE_JS = """
(() => {
  const R = { tiles: [], charts: {}, anchors: {} };
  document.querySelectorAll('.stats .stat').forEach(s => R.tiles.push({
    id: (s.querySelector('.value')||{}).id || '?',
    w: Math.round(s.getBoundingClientRect().width),
    val: (s.querySelector('.value')||{}).textContent || '' }));
  R.queue_h = Math.round(document.getElementById('queue-strip').getBoundingClientRect().height);
  R.offline_slot = !!document.getElementById('offline-slot');
  const paint = id => { const c = document.getElementById(id); if (!c) return -1;
    try { const px = c.getContext('2d').getImageData(0,0,c.width,c.height).data; let n = 0;
      for (let i = 3; i < px.length; i += 4) if (px[i] > 0) n++; return n; } catch (e) { return -2; } };
  CHART_IDS.forEach(id => R.charts[id] = paint(id));
  document.querySelectorAll('.stats .stat,.tab,#queue-strip').forEach((el, i) => {
    const r = el.getBoundingClientRect(); R.anchors['a' + i] = [Math.round(r.x), Math.round(r.y), Math.round(r.width)]; });
  document.documentElement.dataset.ptBase = JSON.stringify(R);
})();
""".replace("CHART_IDS", json.dumps(CHARTS))

# The console's __autoplay: synthetic requests fed to the REAL render path.
SYNTH_JS = """
(() => {
  try {
    const m = { active: 'Playtest Model A', loaded_model: 'Playtest Model A',
      current_loaded_model: 'Playtest Model A', inflight: 2,
      inflight_requests: [
        { model: 'Playtest Model A', since_s: 42, waited_s: 3, prompt_tokens_est: 11000, req_id: 'p1' },
        { model: 'Playtest Model A', since_s: 12, waited_s: 1, prompt_tokens_est: 2500,  req_id: 'p2' }],
      waiting: [ { model: 'Playtest Model B', waited_s: 27, prompt_tokens_est: 900, blocked: false, virtual: 'GlAIss' },
                 { model: 'Playtest Model Ccissimax Abliterated Q3', waited_s: 5, prompt_tokens_est: 120, blocked: true } ] };
    state.data = Object.assign({}, state.data, {
      system: Object.assign({}, (state.data || {}).system, {
        engine_live_state: 'generating', engine_live_running: 1,
        engine_prompt_total: 12800, engine_prompt_read: 5120 }),
      model: m });
    state.live = { phase: 'generating', gen: 800, rateGen: 40, mx: 2000,
                   tot: 12800, rd: 5120, rateRead: 0, t: performance.now() - 200 };
    renderQueue(m);
    const boxes = [...document.querySelectorAll('#queue-boxes .qbox')];
    document.documentElement.dataset.ptSynth = JSON.stringify({
      count: boxes.length,
      cards: boxes.map(b => ({ cls: b.className,
        w: Math.round(b.getBoundingClientRect().width),
        h: Math.round(b.getBoundingClientRect().height),
        st_w: Math.round(b.querySelector('.a .st').getBoundingClientRect().width),
        nm_t: b.querySelector('.a b').textContent,
        nm_sw: Math.round(b.querySelector('.a b').scrollWidth),
        nm_cw: Math.round(b.querySelector('.a b').clientWidth),
        nm_fs: getComputedStyle(b.querySelector('.a b')).fontSize,
        m_spans: b.querySelectorAll('.m > span').length,
        m_text: b.querySelector('.m').textContent })) });
  } catch (e) {
    document.documentElement.dataset.ptSynth = JSON.stringify({ error: String(e) });
  }
})();
"""

# Spec 2026-12-08 contract: while llama-swap boots a model, the FIRST request
# naming it reads 'loading model'; only requests BEHIND it say 'queued'.
# Synthetic because triggering a real cold swap for a probe would evict the
# serving model — the render path is still the page's own.
LOADING_JS = """
(() => {
  try {
    const L = 'Playtest Model L';
    const m = { active: L, loaded_model: null, current_loaded_model: null,
      inflight: 2,
      inflight_requests: [
        { model: L, since_s: 55, waited_s: 3, prompt_tokens_est: 8000, req_id: 'l1' },
        { model: L, since_s: 20, waited_s: 1, prompt_tokens_est: 400,  req_id: 'l2' }],
      llama_swap_running: { running: [ { model: L, state: 'booting' } ] },
      waiting: [], held_requests: [] };
    state.data = Object.assign({}, state.data, {
      system: Object.assign({}, (state.data || {}).system,
        { engine_live_state: null, engine_live_running: null }),
      model: m,
      collectors: Object.assign({}, (state.data || {}).collectors,
        { engine: { ok: false } }) });
    state.live = null;
    renderQueue(m);
    const mine = [...document.querySelectorAll('#queue-boxes .qbox')]
      .filter(b => b.textContent.includes(L));
    document.documentElement.dataset.ptLoading = JSON.stringify({
      st: mine.map(b => (b.querySelector('.a .st') || {}).textContent || ''),
      cls: mine.map(b => b.className),
      wait: mine.map(b => (b.querySelector('.m') || {}).textContent || '') });
  } catch (e) {
    document.documentElement.dataset.ptLoading = JSON.stringify({ error: String(e) });
  }
})();
"""

# Issue #2 (2026-12-15): the door's switch probe is machinery, never a card.
# A cold swap's REAL shape: the probe holds the booting slot while the USER's
# request waits — exactly one card, reading 'loading model'; a load with no
# traffic shows nothing at all.
PROBE_JS = """
(() => {
  try {
    const L = 'Playtest Model P';
    const booting = { running: [ { model: L, state: 'booting' } ] };
    const mk = (extra) => Object.assign({ active: L, loaded_model: null,
      current_loaded_model: null, llama_swap_running: booting,
      inflight: 0, inflight_requests: [], waiting: [], held_requests: [] }, extra);
    const render = (m) => {
      state.data = Object.assign({}, state.data, {
        system: Object.assign({}, (state.data || {}).system,
          { engine_live_state: null, engine_live_running: null }),
        model: m,
        collectors: Object.assign({}, (state.data || {}).collectors,
          { engine: { ok: false } }) });
      state.live = null;
      renderQueue(m);
      return [...document.querySelectorAll('#queue-boxes .qbox')]
        .filter(b => b.textContent.includes(L))
        .map(b => ((b.querySelector('.a .st') || {}).textContent || ''));
    };
    const A = render(mk({ inflight: 1,
      inflight_requests: [{ model: L, since_s: 40, prompt_tokens_est: 40,
                            req_id: 'p1', probe: true }],
      waiting: [{ model: L, waited_s: 12, prompt_tokens_est: 900 },
                { model: L, waited_s: 4, prompt_tokens_est: 500 }] }));
    const B = render(mk({ inflight: 1,
      inflight_requests: [{ model: L, since_s: 8, prompt_tokens_est: 40,
                            req_id: 'p2', probe: true }] }));
    document.documentElement.dataset.ptProbe = JSON.stringify({ A, B });
  } catch (e) {
    document.documentElement.dataset.ptProbe = JSON.stringify({ error: String(e) });
  }
})();
"""

# 2026-12-04 UI-bug contracts, executed against the REAL page functions.
CONTRACT_JS = """
(() => {
  const R = {};
  try {
    // (1) Apostrophe/quote round trip through the real attribute generator.
    const name = "Bob's \\"test\\" & Model";
    const div = document.createElement('div');
    div.innerHTML = modelActions({ name, unlisted: false });
    const attr = div.querySelector('button').getAttribute('onclick');
    let captured = null;
    new Function('loadModel', 'return ' + attr)(v => { captured = v; });
    R.apos_ok = captured === name;
    R.apos = { attr: attr, captured: captured };
    // (2) Offline pill blames the right hop: console down must NOT read
    // "waitroom door unreachable"; door down (console up) must.
    const sw = { ws: state.wsOpen, door: state.doorOk, con: state.consoleOk };
    const txt = () => document.getElementById('offline-text').textContent;
    state.wsOpen = true; state.consoleOk = false; state.doorOk = false; updateOffline();
    const consoleDown = txt();
    state.consoleOk = true; state.doorOk = false; updateOffline();
    const doorDown = txt();
    document.getElementById('offline').classList.remove('show');
    state.wsOpen = sw.ws; state.doorOk = sw.door; state.consoleOk = sw.con;
    updateOffline();
    R.pill_ok = consoleDown.includes('console unreachable')
             && !consoleDown.includes('waitroom door')
             && doorDown.includes('waitroom door unreachable');
    R.pill = { consoleDown: consoleDown, doorDown: doorDown };
    // (3) log-unit dropdown learns services added after load, keeps selection.
    const sel = document.getElementById('log-unit');
    renderServices([{ display: 'aaa.service' }]);
    const hasA = [...sel.options].some(o => o.value === 'aaa.service');
    sel.value = 'aaa.service';
    renderServices([{ display: 'aaa.service' }, { display: 'bbb.service' }]);
    const hasB = [...sel.options].some(o => o.value === 'bbb.service');
    R.drop_ok = hasA && hasB && sel.value === 'aaa.service';
    R.drop = { hasA: hasA, hasB: hasB, keep: sel.value };
    // (4) The model row must read 'loading' while llama-swap is still
    // starting that engine (Spec 2026-12-08: it lied 'generating' while
    // Qwen's weights streamed), and 'generating' once /running says ready.
    const jobsBak = state.jobs; state.jobs = [];
    const rowFor = (rs) => modelRowStatus({ name: 'Playtest Load M', loaded: true },
      { system: {}, model: { active: 'Playtest Load M', inflight: 1,
        llama_swap_running: { running: [{ model: 'Playtest Load M', state: rs }] } } });
    R.bootrow = rowFor('booting'); R.readyrow = rowFor('ready');
    state.jobs = jobsBak;
    R.rowload_ok = /loading/.test(R.bootrow) && !/generating|prefill/.test(R.bootrow)
                && /generating/.test(R.readyrow);
    R.rowload = { booting: R.bootrow, ready: R.readyrow };
    // Issue #8: a unit that died on its own reads 'crashed' on the row —
    // it outranks loaded/generating, which would claim a live engine.
    const jobsBak2 = state.jobs; state.jobs = [];
    R.crashrow = modelRowStatus({ name: 'Playtest Crash M', loaded: true,
                                  crashed: true }, { system: {}, model: {} });
    state.jobs = jobsBak2;
    R.crash_ok = /crashed/.test(R.crashrow) && !/generating|prefill/.test(R.crashrow);
    state.logUnitSig = null;           // next real poll rebuilds from real rows
  } catch (e) { R.error = String(e); }
  document.documentElement.dataset.ptContract = JSON.stringify(R);
})();
"""

MOBILE_JS = """
() => { const d = document.documentElement; const r = {};
  r.page_scroll = d.scrollHeight > innerHeight + 2 || d.scrollWidth > innerWidth + 2;
  r.clipped = [...document.querySelectorAll('#ops-tabs button, #ops-actions *')]
    .filter(el => el.getBoundingClientRect().right > innerWidth + 1)
    .map(el => el.id || el.textContent.slice(0, 16));
  const qs = getComputedStyle(document.getElementById('queue-strip'));
  r.queue_overflow = [qs.overflowX, qs.overflowY];
  return r; }
"""

DLG_JS = """
(() => {
  const R = {};
  try {
    // The Hermes plugin embeds this page in a sandboxed iframe where native
    // modals are suppressed; the #dialog overlay is the only dialog style.
    // Drive it through the REAL buttons and assert the promise results.
    const dEl = document.getElementById('dialog');
    const inp = document.getElementById('dialog-input');
    R.hidden0 = getComputedStyle(dEl).display === 'none';
    const facts = [];
    dlgAlert('playtest notice'); facts.push(dEl.classList.contains('show'));
    dEl.querySelector('[data-role="ok"]').click();
    facts.push(getComputedStyle(dEl).display === 'none');
    const pc = dlgConfirm('playtest decide');
    const opened = dEl.classList.contains('show');
    dEl.querySelector('[data-role="cancel"]').click();
    const pd = dlgPrompt('playtest text', '20:00-06:00');
    const preset = inp.value;
    inp.value = '06:00-20:00';
    dEl.querySelector('[data-role="ok"]').click();
    Promise.all([pc, pd]).then(rs => {
      R.shown = facts[0] && opened;
      R.closed = facts[1] && getComputedStyle(dEl).display === 'none';
      R.confirm_cancel_false = rs[0] === false;
      R.prompt_value = rs[1] === '06:00-20:00';
      R.input_preset = preset === '20:00-06:00';
      R.ok = R.hidden0 && R.shown && R.closed && R.confirm_cancel_false
          && R.prompt_value && R.input_preset;
      document.documentElement.dataset.ptDialog = JSON.stringify(R);
    });
  } catch (e) {
    document.documentElement.dataset.ptDialog = JSON.stringify({ error: String(e) });
  }
})();
"""


# Issue #6 (2026-12-18): the prefill-% seed contract, driven through the
# PAGE'S OWN extrapolator. Synthetic reading snapshot with avg history must
# seed rateRead and produce a moving percent immediately; the same snapshot
# without history must stay conservative (rate 0 -> plain percent-less card
# until the first real boundary). Restores state.live before reporting.
PREFILL_JS = """
(() => {
  const done = (o) => { document.documentElement.dataset.ptPrefill = JSON.stringify(o); };
  try {
    if (typeof anchorLive !== 'function' || typeof liveStatus !== 'function')
      return done({ error: 'extrapolator not reachable in page world' });
    const saved = state.live;
    const s = { engine_live_state: 'reading',
                engine_live_prompt_read: 0, engine_live_prompt_total: 40000,
                engine_live_generated: null, engine_live_max_tokens: null,
                engine_live_tok_s: null };
    const savedData = state.data;
    state.data = { models: [{ name: 'Prefill Test', avg_prefill_tps: 6000 }],
                   model: { current_loaded_model: 'Prefill Test' } };
    state.live = null;
    anchorLive(s);
    const seeded = (state.live || {}).rateRead;
    const st1 = liveStatus(Date.now() + 1000);
    state.data = { models: [{ name: 'Prefill Test', avg_prefill_tps: null }],
                   model: { current_loaded_model: 'Prefill Test' } };
    state.live = null;
    anchorLive(s);
    const unseeded = (state.live || {}).rateRead;
    state.data = savedData;
    state.live = saved;
    done({ seeded, st1: st1 && st1.status, unseeded });
  } catch (e) { done({ error: String(e) }); }
})();
"""


def read_bridge(page, key, timeout=9000):
    page.wait_for_function(f"() => !!document.documentElement.dataset.{key}", timeout=timeout)
    val = page.evaluate(f"() => document.documentElement.dataset.{key}")
    page.evaluate(f"() => {{ delete document.documentElement.dataset.{key}; }}")
    return json.loads(val)


def run(url: str, out: Path) -> int:
    fails, errors = [], []
    out.mkdir(parents=True, exist_ok=True)
    report = {"url": url, "phases": []}

    def phase(name, **kw):
        report["phases"].append(dict(phase=name, **kw))

    def check(name, ok, detail=""):
        phase(name, ok=bool(ok), detail=detail)
        if not ok:
            fails.append(f"{name}: {detail}")

    with Camoufox(headless=True) as browser:
        ctx = browser.new_context(viewport=DESKTOP)
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))

        page.goto(url, wait_until="load", timeout=30000)
        page.screenshot(path=str(out / "01-desktop-load.png"))

        # PHASE 1 — real polls run: wait past three 2 s cycles, nothing may throw.
        time.sleep(7)
        page.add_script_tag(content=BASE_JS)
        base = read_bridge(page, "ptBase")
        page.screenshot(path=str(out / "02-desktop-polls.png"))
        check("pageerrors: none", not errors, "; ".join(errors))
        tiles = {t["id"]: t for t in base["tiles"]}
        check("tiles present", all(i in tiles for i in
              ("stat-loaded", "stat-busy", "stat-wait", "stat-power", "stat-ram", "stat-vram")),
              str(sorted(tiles)))
        check("loaded-model tile has a value", tiles.get("stat-loaded", {}).get("val", "—") not in ("", "—"))
        expected_w = {"stat-loaded": 258, "proxy-endpoint": 172}
        check("tiles fixed width (92px; 258 model, 172 proxy chip)",
              all(t["w"] == expected_w.get(t["id"], 92) for t in base["tiles"]),
              str([(t["id"], t["w"]) for t in base["tiles"]]))

        # PHASE 2 — every tab opens; the four charts must have real painted
        # pixels; and the queue strip must stay 72px on EVERY tab (2026-12-05:
        # 52px cards + padding; the 2026-12-04 flex:none rule still holds).
        strip_h = {}
        for tab in TABS:
            page.click(f'#ops-tabs [data-tab="{tab}"]')
            time.sleep(0.7)
            strip_h[tab] = round(page.evaluate(
                "() => document.getElementById('queue-strip').getBoundingClientRect().height"))
        check("queue strip stays 72px on every tab", all(h == 72 for h in strip_h.values()),
              str(strip_h))
        page.add_script_tag(content=BASE_JS)
        after_tabs = read_bridge(page, "ptBase")
        page.screenshot(path=str(out / "03-desktop-tabs.png"))
        bad = {k: v for k, v in after_tabs["charts"].items() if not (isinstance(v, int) and v > 0)}
        check("all charts painted", not bad, str(bad))

        # PHASE 3 — layout stability: anchors must not move while values change.
        time.sleep(4.5)
        page.add_script_tag(content=BASE_JS)
        again = read_bridge(page, "ptBase")
        moved = {k: (base["anchors"][k], again["anchors"][k])
                 for k in base["anchors"] if base["anchors"][k] != again["anchors"].get(k)}
        check("nothing shifts as values change", not moved, str(moved)[:200])
        check("queue strip fixed height 72px", again["queue_h"] == 72, str(again["queue_h"]))

        # PHASE 4 — the __autoplay hook: synthetic traffic through the REAL
        # render path; cards must be fixed-size and carry the 2-value contract.
        page.click('#ops-tabs [data-tab="logs"]')
        # Issue #7 (2026-12-18) log hygiene: every row carries its real
        # service label (never the 'unknown' placeholder the old collector
        # printed), and no sudo line leaks the operator user or the
        # TTY/PWD/USER preamble. Reads the LIVE log box after the tab click's
        # own pollLogs() has landed.
        page.wait_for_timeout(2500)
        hy = page.evaluate("""() => {
          const rows = [...document.querySelectorAll('#log-box .log')];
          return { n: rows.length,
                   unknown: rows.filter(r => ((r.querySelector('.unit')||{}).textContent||'').trim() === 'unknown').length,
                   sudo_leak: rows.filter(r => /\\w+\\s*:\\s+.*PWD=.*USER=\\w+\\s*;\\s*COMMAND=/.test(r.textContent)).length };
        }""")
        check("no log line labeled 'unknown'", hy.get("unknown", 1) == 0, str(hy))
        check("no sudo user/USER= preamble in log lines", hy.get("sudo_leak", 1) == 0, str(hy))
        page.add_script_tag(content=SYNTH_JS)
        synth = read_bridge(page, "ptSynth")
        page.screenshot(path=str(out / "04-desktop-synth-cards.png"))
        if synth.get("error"):
            check("synthetic playtest hook", False, synth["error"])
        else:
            # REAL traffic may add .done boxes beside the synthetic ones (it
            # did on first run: the agent's own completion finished). The
            # contract checks apply to the synthetic cards; done boxes must
            # simply never break the shape of the strip.
            all_cards = synth.get("cards", [])
            cards = [c for c in all_cards if "done" not in c["cls"]]
            check("cards render for synthetic traffic", len(cards) == 4,
                  str([c["cls"] for c in all_cards]))
            check("cards fixed 320x52", all(c["w"] == 320 and c["h"] == 52 for c in all_cards),
                  str([(c["w"], c["h"]) for c in all_cards]))
            longs = [c for c in all_cards if "Abliterated" in c.get("nm_t", "")]
            # The synthetic card plus the REAL Abliterated model (quant-agnostic
            # rename 2026-12-14 means the live name carries "Abliterated" too —
            # pin the synthetic's presence, then assert NONE of them clip).
            check("long model names shrink to fit, never clip",
                  any(c["nm_t"].startswith("Playtest Model Ccissimax") for c in longs) and all(
                      c["nm_sw"] <= c["nm_cw"] + 1 and float(c["nm_fs"].rstrip("px")) <= 12
                      for c in longs),
                  str([[c["nm_t"], c["nm_sw"], c["nm_cw"], c["nm_fs"]] for c in longs])[:220])
            check("card bottom is exactly 2 values (done cards: 1)",
                  all(c["m_spans"] == (1 if "done" in c["cls"] else 2) for c in all_cards),
                  str([(c["cls"], c["m_spans"]) for c in all_cards]))
            live = next((c for c in cards if "running" in c["cls"] and "behind" not in c["cls"]), {})
            check("live card reads running + measured length",
                  "running " in live.get("m_text", "") and "length " in live.get("m_text", "")
                  and "/" in live.get("m_text", ""), live.get("m_text", ""))
            rest = [c for c in cards if c is not live]
            check("waiting cards read waiting + estimate, never measured",
                  all("waiting " in c["m_text"] and "length ~" in c["m_text"] for c in rest),
                  str([c["m_text"] for c in rest]))
            virt = [c for c in cards if c.get("nm_t") == "GlAIss"]
            check("queued card names the virtual model GlAIss (Spec 2026-12-10)",
                  len(virt) == 1 and "waiting " in virt[0]["m_text"],
                  str([c.get("nm_t") for c in cards]))
            check("no request numbers or ids on cards",
                  not any(("request" in c["m_text"]) or ("id " in c["m_text"]) for c in all_cards))
        # PHASE 4a — the 2026-12-08 loading contract: llama-swap 'booting'
        # a model, the head request says 'loading model', the one behind it
        # says 'queued'. Driven through the page's own render path.
        page.add_script_tag(content=LOADING_JS)
        loading = read_bridge(page, "ptLoading")
        page.screenshot(path=str(out / "04a-desktop-loading-cards.png"))
        if loading.get("error"):
            check("loading-phase hook", False, loading["error"])
        else:
            sts = loading.get("st", [])
            check("load-waiting head card reads 'loading model'",
                  len(sts) == 2 and sts[0] == "loading model", str(sts))
            check("request behind the loader reads 'queued'",
                  len(sts) == 2 and sts[1] == "queued", str(sts))
            check("loading cards keep the dimmed outline (behind)",
                  len(loading.get("cls", [])) == 2
                  and all("behind" in c for c in loading["cls"]),
                  str(loading.get("cls")))
            check("loading cards count their wait + estimate",
                  all(w.startswith("waiting ") and "length ~" in w
                      for w in loading.get("wait", [])),
                  str(loading.get("wait")))
        # PHASE 4a2 — issue #2: the switch probe grows NO card of its own;
        # the first real request naming the booting model carries 'loading
        # model'; a load with no user traffic shows an empty strip.
        page.add_script_tag(content=PROBE_JS)
        probe = read_bridge(page, "ptProbe")
        page.screenshot(path=str(out / "04a2-desktop-probe-cards.png"))
        if probe.get("error"):
            check("probe-suppression hook", False, probe["error"])
        else:
            check("switch probe never grows a card of its own",
                  probe.get("B") == [], str(probe.get("B")))
            check("real cold swap shows only the user's cards, head reads 'loading model'",
                  probe.get("A") == ["loading model", "waiting"], str(probe.get("A")))
        # the real 2 s poll must restore server state; the synthetic model may
        # linger up to DONE_SHOW_S=5 s as a done card, then must be gone.
        # 9 s (not 7): worst case is a full 2 s poll interval before the drop
        # starts counting, so 7.0 sat exactly on the boundary and flaked.
        time.sleep(9.0)
        gone = page.evaluate("() => ![...document.querySelectorAll('#queue-boxes .qbox')]"
                             ".some(b => b.textContent.includes('Playtest Model'))")
        check("real poll restores server state", gone)

        # PHASE 4b — 2026-12-04 UI contracts: apostrophe-safe attributes,
        # line breaks on missing samples, dropdown that learns new services.
        page.add_script_tag(content=CONTRACT_JS)
        contract = read_bridge(page, "ptContract")
        if contract.get("error"):
            check("ui-contract hook", False, contract["error"])
        else:
            check("model names with apostrophes survive onclick",
                  contract.get("apos_ok"), str(contract.get("apos")))
            check("offline pill blames the right hop (console vs door)",
                  contract.get("pill_ok"), str(contract.get("pill")))
            check("log dropdown learns new services and keeps selection",
                  contract.get("drop_ok"), str(contract.get("drop")))
            check("model row reads loading while the engine boots, generating once ready",
                  contract.get("rowload_ok"), str(contract.get("rowload"))[:200])
        check("crashed engine row says 'crashed', not loaded/generating (issue #8)",
              contract.get("crash_ok"), str(contract.get("crashrow"))[:200])

        # PHASE 4c — in-page dialogs: native modals are suppressed in the
        # Hermes plugin's sandboxed iframe, so the #dialog overlay must
        # open/close via its buttons and resolve with the native semantics.
        page.add_script_tag(content=DLG_JS)
        dlg = read_bridge(page, "ptDialog")
        if dlg.get("error"):
            check("dialog hook", False, dlg["error"])
        else:
            check("in-page dialogs open/close and resolve like the native ones",
                  dlg.get("ok"), str(dlg))

        # PHASE 4d — issue #6 (2026-12-18): prefill % seeds from the model's
        # average prefill t/s, driven through the page's own extrapolator.
        page.add_script_tag(content=PREFILL_JS)
        prefill = read_bridge(page, "ptPrefill")
        if prefill.get("error"):
            check("prefill-seed hook", False, prefill["error"])
        else:
            check("prefill % seeds from avg_prefill_tps",
                  abs((prefill.get("seeded") or 0) - 6000) < 1, str(prefill))
            check("seeded reading card shows a moving percent",
                  (prefill.get("st1") or "").startswith("prefill")
                  and "%" in (prefill.get("st1") or "")
                  and any(c.isdigit() for c in prefill.get("st1") or ""),
                  str(prefill.get("st1")))
            check("no history seeds nothing (stays conservative)",
                  prefill.get("unseeded") == 0, str(prefill.get("unseeded")))

        ctx.close()

        # PHASE 5 — the phone: the page never scrolls and clips no control.
        ctx2 = browser.new_context(viewport=PHONE, has_touch=True)
        p2 = ctx2.new_page()
        p2.on("pageerror", lambda e: errors.append("mobile: " + str(e)))
        p2.goto(url, wait_until="load", timeout=30000)
        time.sleep(5)
        mob_strip = {}
        for tab in TABS:
            p2.click(f'#ops-tabs [data-tab="{tab}"]')
            time.sleep(0.6)
            mob_strip[tab] = round(p2.evaluate(
                "() => document.getElementById('queue-strip').getBoundingClientRect().height"))
        mob = p2.evaluate(MOBILE_JS)
        p2.screenshot(path=str(out / "05-phone.png"), full_page=False)
        check("mobile: queue strip stays 72px on every tab",
              all(h == 72 for h in mob_strip.values()), str(mob_strip))
        check("mobile: page never scrolls", not mob["page_scroll"], str(mob))
        check("mobile: no clipped controls", not mob["clipped"], str(mob["clipped"])[:200])
        check("mobile: queue strip scrolls sideways only",
              mob["queue_overflow"] == ["auto", "hidden"], str(mob["queue_overflow"]))
        check("mobile: pageerrors none", not errors, "; ".join(errors))
        ctx2.close()

    report["failures"] = fails
    (out / "playtest-report.json").write_text(json.dumps(report, indent=1))
    print(json.dumps({"pass": not fails, "failures": fails,
                      "report": str(out / "playtest-report.json"),
                      "screenshots": sorted(str(p) for p in out.glob("*.png"))}, indent=1))
    return 0 if not fails else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="GlAIss console playtest (real browser, observed behavior)")
    ap.add_argument("--url", default="http://127.0.0.1:8899/")
    ap.add_argument("--out", default=None, help="dir for report + screenshots")
    a = ap.parse_args()
    out = Path(a.out) if a.out else Path(f"/tmp/glaiss-playtest-{time.strftime('%Y%m%d-%H%M%S')}")
    sys.exit(run(a.url, out))
