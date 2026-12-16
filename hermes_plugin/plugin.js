/**
 * GlAIss — Hermes desktop/webapp plugin.
 *
 * Gives Hermes the whole GlAIss inference console: a sidebar/rail icon opens
 * the `/glaiss` page, which embeds the live console (the same page as
 * http://<base>/ on mpu) in a sandboxed iframe — the interface stays one
 * product with the GlAIss repo, so console updates need no plugin update.
 *
 * Source of truth: /mnt/ai-workspace/glaiss/hermes_plugin/plugin.js
 * Installed by /mnt/ai-workspace/glaiss/scripts/install-hermes-plugin.sh as a
 * SYMLINK at ~/.hermes/desktop-plugins/glaiss/plugin.js — edit the repo copy;
 * the desktop app hot-reloads it on save through the link.
 *
 * Requirements on the console side: CORS `Access-Control-Allow-Origin: *`
 * (a sandboxed iframe fetches with an opaque origin). That ships in the same
 * repo (glaiss_app/console.py).
 */
import {
  Button,
  Input,
  PALETTE_AREA,
  ROUTES_AREA,
  SandboxedFrame,
  SIDEBAR_NAV_AREA,
  StatusDot,
  Tip,
  haptic,
  host,
  usePluginI18n,
  useQuery
} from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'
import { useState } from 'react'

const ID = 'glaiss'
const ROUTE = '/glaiss'
// Spec accesses the Hermes webapp from other devices, so the default is the
// Cloudflare-tunnel hostname — the one address every device can reach. The
// frame and health fetches run in the CLIENT (browser/webview): LAN/loopback
// IPs only work for devices on that network, so they stay as suggestions.
// The tunnel needs a Cloudflare Access session ON THE CLIENT: the Access
// login page sends X-Frame-Options DENY, so the login itself must happen in
// a real browser window (the header's "open in browser" button) before the
// frame will show the console.
const DEFAULT_BASE = 'https://glaiss.nuclearquads.com'
// Suggestions for the URL editor: the tunnel (auth'd in this browser), the
// LAN address (devices on the same network), loopback (app running on mpu).
const SUGGESTIONS = ['https://glaiss.nuclearquads.com', 'http://192.168.4.164:8899', 'http://127.0.0.1:8899']
const POLL_MS = 10000

const normBase = raw => {
  let v = String(raw || '').trim().replace(/\/+$/, '')
  if (v && !/^https?:\/\//i.test(v)) v = `http://${v}`
  return v || DEFAULT_BASE
}

async function fetchHealth(base) {
  // credentials:'include' — without it the health call is a cross-origin,
  // cookie-less request, and Cloudflare Access 302s it to a login page that
  // has no CORS headers, so the dot reads "unreachable" through the tunnel
  // even when the frame itself is fine (2026-12-16).
  const r = await fetch(`${base}/api/health`, { cache: 'no-store', credentials: 'include', signal: AbortSignal.timeout(5000) })
  if (!r.ok) throw new Error(`HTTP ${r.status}`)
  return r.json()
}

function GlaissPage({ ctx }) {
  const t = usePluginI18n(ID)
  const [base, setBase] = useState(() => normBase(ctx.storage.get('base', DEFAULT_BASE)))
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState(base)
  // Nonce (not a counter): it doubles as the frame URL's ?v= query, so every
  // remount — apply-URL, ↻, page open — is a URL the browser has never
  // cached and the frame always re-fetches freshly deployed HTML
  // (2026-12-16: after the credentials fix, a counter kept reusing the
  // same cached document, so a reload looked like "same thing").
  const [frameKey, setFrameKey] = useState(() => Date.now())

  const health = useQuery({
    queryKey: ['glaiss-health', base],
    queryFn: () => fetchHealth(base),
    refetchInterval: POLL_MS,
    refetchIntervalInBackground: false
  })
  const up = health.isFetched && !health.isError

  const applyUrl = () => {
    const next = normBase(draft)
    setBase(next)
    setDraft(next)
    setEditing(false)
    ctx.storage.set('base', next)
    setFrameKey(k => k + 1)
  }

  const reload = () => {
    haptic('tap')
    setFrameKey(k => k + 1)
    health.refetch()
  }

  return jsxs('div', {
    className: 'flex h-full min-h-0 flex-col',
    children: [
      jsxs('div', {
        className: 'flex flex-wrap items-center gap-2 border-b border-(--ui-stroke-secondary) px-3 py-1.5 text-xs',
        children: [
          jsx('span', {
            className: 'text-sm font-bold tracking-wide text-(--ui-accent)',
            children: 'GLAISS'
          }),
          jsx(Tip, {
            label: up
              ? t('tipUp', base)
              : t('tipDown', base, health.error?.message || t('checking')),
            children: jsx('span', {
              className: 'inline-flex items-center gap-1.5 text-(--ui-text-tertiary)',
              children: jsx(StatusDot, { tone: up ? 'good' : 'bad' })
            })
          }),
          editing
            ? jsxs('span', {
                className: 'inline-flex items-center gap-1',
                children: [
                  jsx(Input, {
                    value: draft,
                    list: 'glaiss-base-suggestions',
                    placeholder: DEFAULT_BASE,
                    className: 'h-6 w-64 text-xs',
                    onChange: e => setDraft(e.target.value),
                    onKeyDown: e => { if (e.key === 'Enter') applyUrl(); if (e.key === 'Escape') setEditing(false) }
                  }),
                  jsx(Button, {
                    variant: 'secondary', size: 'sm',
                    onClick: applyUrl, children: t('apply')
                  })
                ]
              })
            : jsx(
                Button,
                {
                  variant: 'ghost', size: 'sm',
                  title: t('tipBase', base),
                  onClick: () => { haptic('tap'); setDraft(base); setEditing(true) },
                  children: jsx('span', { className: 'font-mono', children: base })
                }
              ),
          jsx('datalist', {
            id: 'glaiss-base-suggestions',
            children: SUGGESTIONS.map(u => jsx('option', { value: u }, u))
          }),
          jsx('span', { className: 'flex-1', children: null }),
          jsx(Button, {
            variant: 'ghost', size: 'sm',
            title: t('tipReload'),
            onClick: reload,
            children: '↻'
          }),
          jsx(Button, {
            variant: 'ghost', size: 'sm',
            title: t('tipExternal'),
            onClick: () => { haptic('tap'); ctx.os.openExternal(`${base}/`) },
            children: '⧉'
          })
        ]
      }),
      jsx('div', {
        className: 'min-h-0 flex-1',
        children: jsx(SandboxedFrame, {
          key: frameKey,
          src: `${base}/?v=${frameKey}`,
          title: 'GlAIss console',
          className: 'h-full w-full border-0'
        })
      }),
      !editing && !up && health.isFetched
        ? jsx('div', {
            className: 'border-t border-(--ui-stroke-secondary) px-3 py-1 text-[11px] text-(--ui-text-tertiary)',
            children: t('unreachable', base, health.error?.message || t('checking'))
          })
        : null
    ]
  })
}

export default {
  id: ID,
  name: 'GlAIss',
  register(ctx) {
    ctx.i18n.register({
      en: {
        nav: 'GlAIss',
        open: 'Open GlAIss console',
        apply: 'Apply',
        checking: 'checking…',
        tipUp: base => `GlAIss console is answering at ${base}`,
        tipDown: (base, why) => `GlAIss console not answering at ${base} (${why})`,
        tipBase: base => `Console address — click to change (${base})`,
        tipReload: 'Reload the console frame',
        tipExternal: 'Open the console in a browser window',
        unreachable: (base, why) => `Console not answering at ${base} — ${why}. Check the URL (button above), the glaiss service, and that this machine can reach it.`
      }
    })

    ctx.registerMany([
      {
        id: 'page',
        area: ROUTES_AREA,
        data: { path: ROUTE },
        render: () => jsx(GlaissPage, { ctx })
      },
      {
        id: 'nav',
        area: SIDEBAR_NAV_AREA,
        order: 55,
        data: { path: ROUTE, label: ctx.i18n.t('nav'), codicon: 'dashboard' }
      },
      {
        id: 'open',
        area: PALETTE_AREA,
        data: {
          id: 'glaiss.open',
          label: ctx.i18n.t('open'),
          keywords: ['glaiss', 'console', 'models', 'model', 'gpu', 'queue', 'inference', 'vram'],
          run: () => host.navigate(ROUTE)
        }
      }
    ])
  }
}
