#!/usr/bin/env bash
# llpc model switch helper: point the active local text model at TARGET.
#
# Usage: swap-to.sh <model-name-or-alias> [stale-label]
#   e.g. swap-to.sh "Qwen 3.8 Flash Next Q4" "qwen3.8-27b"
#        swap-to.sh "Qwen 3.8 27B Q6"
#
# How it works: the :8080 model-waitroom (v2) inspects the model field of chat
# requests. A request naming the UNLOADED model is forwarded to llama-swap
# (:8090), which evicts the current text model, loads the target, then serves
# the request — so this probe blocks until the swap has completed.
#
# PROBE RETRY (Spec 2026-12-05, "the load button must never fail"): one
# transient failure (engine hiccup, door 502) used to fail the whole switch.
# The probe is retried once before giving up.
#
# ORPHAN CLEANUP (Spec 2026-12-05: a model that never generated and has no
# queued requests is unloaded, never parked in VRAM): if the probe fails on
# BOTH attempts, the target may still be loaded (or stuck loading) with the
# probe as its only caller — the cleanup checks the door's /state for other
# callers and, when none exist, asks llama-swap to cancel the load.
#
# STALE LABEL: a Hermes session cannot change its own model label, so after
# switching on its behalf it keeps sending the OLD name. Pass [stale-label]
# when the calling session's current label differs from TARGET: the waitroom
# records it and lets requests carrying that name ride the new model instead
# of swapping back (TTL 12 h). Omit it when the session's label is already
# the target — then other requests (the picker, other sessions) may swap the
# machine again normally.
set -euo pipefail
# --force may appear in any argument position
FORCE=""
_ARGS=()
for _a in "$@"; do
  if [ "$_a" = "--force" ]; then FORCE=1; else _ARGS+=("$_a"); fi
done
set -- "${_ARGS[@]}"
TARGET="${1:?usage: swap-to.sh <model-name-or-alias> [stale-label] [--force]}"
STALE="${2:-}"
# --force: skip the drain-gate for whatever text unit is currently active
# (kill a live generation on purpose). Normal switches never need it.
if [ -n "$FORCE" ]; then
  for u in $(python3 /home/graffunder/llama-swap/llpc_models.py text-units 2>/dev/null); do
    if systemctl is-active --quiet "$u"; then
      mkdir -p /home/graffunder/.llama-swap
      touch "/home/graffunder/.llama-swap/drain-force-$u"
      echo "force flag written for $u (drain-gate will allow this stop)"
    fi
  done
fi
WAITROOM="${WAITROOM_URL:-http://127.0.0.1:8080}"
INTENT_FILE="${INTENT_FILE:-/home/graffunder/llama-swap/waitroom-intent}"
# KEY: the llama-swap client key. NOT a grep for 'strata-*' tokens — the
# apiKeys were rotated into long hyphen-hex forms and that pattern now
# returns a 12-char prefix off a comment (401s; Spec's Load clicks died
# 2026-12-08). Read the FIRST entry under the config's apiKeys: list, the
# same source the console's collectors use.
KEY="${LLAMA_SWAP_KEY:-}"
if [ -z "$KEY" ]; then
  KEY="$(awk '
    /^[[:space:]]*apiKeys:([[:space:]]*)?$/ {f=1; next}
    f && /^[[:space:]]*-?[[:space:]]*$/ {next}
    f && /^[[:space:]]*-/ { sub(/^[[:space:]]*-[[:space:]]*/, ""); gsub(/["\047]/, ""); print; exit }
    f { exit }' /home/graffunder/llama-swap/config.yaml)"
fi
if [ -z "$KEY" ]; then
  echo "FATAL: could not derive the llama-swap API key from config.yaml (apiKeys: list)" >&2
  exit 2
fi

python3 - "$TARGET" "$STALE" "$INTENT_FILE" <<'EOF'
import json, sys, time
target, stale, path = sys.argv[1], sys.argv[2], sys.argv[3]
d = {"model": target,
     "stale_label": stale if stale and stale != target else None,
     "at": time.time()}
with open(path, "w") as f:
    json.dump(d, f)
print(f"intent set: model={target} stale={d['stale_label'] or 'none'}")
EOF

# max_tokens >= 512: the Qwen 3.8 models are reasoning models — smaller caps
# return content=null (see llama-swap smoke-test gotcha). First attempt gets
# 1500s (a cold swap has finished long before), the retry 800s; the console's
# ControlJob budget (3000s) covers both plus the cleanup.
probe() {
  curl -sS --max-time "${1:-1500}" -H "Authorization: Bearer $KEY" \
    -H "Content-Type: application/json" \
    -d "{\"model\":\"$TARGET\",\"messages\":[{\"role\":\"user\",\"content\":\"model switch probe. Reply with exactly: ok\"}],\"max_tokens\":512}" \
    "$WAITROOM/v1/chat/completions" > /tmp/swap-to-probe.json
  python3 - <<'EOF'
import json
d = json.load(open('/tmp/swap-to-probe.json'))
if 'error' in d:
    raise SystemExit(f"swap probe failed: {d['error']}")
c = (d.get('choices') or [{}])[0].get('message', {}).get('content')
print('probe ok, model replied:', repr(c)[:80])
EOF
}

cleanup_orphan() {
  python3 - "$TARGET" "$KEY" <<'PY'
import json, sys, urllib.parse, urllib.request

target, key = sys.argv[1], sys.argv[2]
HEAD = {"Authorization": f"Bearer {key}"}


def get(url, timeout=10):
    req = urllib.request.Request(url, headers=HEAD)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


try:
    st = get("http://127.0.0.1:8080/state")
except Exception:
    st = {}
others = [w.get("model") for w in (st.get("waiting") or [])] + \
         [r.get("model") for r in (st.get("inflight_requests") or [])]
if target in others:
    print(f"orphan cleanup: '{target}' has queued/inflight callers; leaving it alone")
    raise SystemExit(0)
req = urllib.request.Request(
    "http://127.0.0.1:8090/api/models/unload/" + urllib.parse.quote(target, safe=""),
    headers=HEAD, data=b"", method="POST")
try:
    with urllib.request.urlopen(req, timeout=30) as r:
        r.read()
    print(f"orphan cleanup: unload of '{target}' accepted (probe never served)")
except Exception as e:
    print(f"orphan cleanup: unload call failed ({e}); the engine may simply be idle")
PY
}

if ! probe 1500; then
  echo "swap probe failed once; retrying in 5s" >&2
  sleep 5
  if ! probe 800; then
    echo "swap probe failed twice" >&2
    cleanup_orphan
    exit 1
  fi
fi

curl -sS -H "Authorization: Bearer $KEY" http://127.0.0.1:8090/running | python3 -m json.tool
