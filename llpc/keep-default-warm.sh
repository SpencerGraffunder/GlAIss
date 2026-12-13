#!/bin/bash
# Watcher backstop: if llama-swap has NOTHING loaded, bring the intended text
# model back up. Never touches a running model. HYSTERESIS REGIME (Spec,
# 2026-11-08): nothing unloads on a timer any more (ttl: 0 everywhere), so the
# only way VRAM sits empty is a crash or a manual stop — this is a crash
# backstop, not a re-warm loop. LAST-USED STICKINESS (Spec, 2026-11-18): the
# box restores what it LAST SERVED (waitroom last-model file, no expiry), not
# the default — an idle/deepseek box never wakes up on Qwen Flash Next.
#
# MANUAL CONTROL SUPPRESSION (Spec, 2026-12-05): a console/CLI load, unload or
# lock writes ~/.llama-swap/manual-control.json; while its suppression window
# runs, this backstop STANDS DOWN — an explicit Unload must hold the slot
# empty instead of being "fixed" by the next tick (the unload button has to
# win), and a lock owns the slot too. Mirror of model_state.is_backstop_suppressed.
#
# Which model: current-model.sh (last-model file > waitroom INTENT when fresh
# within INTENT_TTL_S > default-model file > first catalog text model). Which
# UNITS count as "busy" and what the catalog holds
# both come from the model registry (llpc_models.py -> config.yaml), so adding
# a model needs no edit here — the old hardcoded unit list is what let this
# backstop fire a warm for Qwen while llama-dsv4 was loading (2026-11-16).
#
# NOTE: every llama-swap call carries "Authorization: Bearer $KEY" — a masked
# placeholder here made llama-swap 401 both the /running check and the warm
# request, leaving this backstop completely dead (found 2026-12-05; the
# 401-on-masked-key behaviour is verified against the live :8090).
set -u
SWAP=http://127.0.0.1:8090
DIR=/home/graffunder/llama-swap
# The FIRST entry under the config's apiKeys: list — NOT a 'strata-*' token
# grep (the 2026-12-08 key rotation into long hyphen-hex forms turned that
# grep into a 12-char prefix = permanent 401, the same 401-dead failure the
# masked literal caused on 2026-12-05).
KEY="$(awk '
  /^[[:space:]]*apiKeys:([[:space:]]*)?$/ {f=1; next}
  f && /^[[:space:]]*-?[[:space:]]*$/ {next}
  f && /^[[:space:]]*-/ { sub(/^[[:space:]]*-[[:space:]]*/, ""); gsub(/["\047]/, ""); print; exit }
  f { exit }' "$DIR/config.yaml")"
if [ -z "$KEY" ]; then
  echo "keep-warm: no llama-swap api key found in config.yaml (apiKeys:) — skipping" >&2
  exit 0
fi
STATE_DIR="${MPU_STATE_DIR:-/home/graffunder/.llama-swap}"
INTENT_FILE="${WAITROOM_INTENT_FILE:-$DIR/waitroom-intent}"
INTENT_TTL_S="${WAITROOM_INTENT_TTL_S:-43200}"
LASTSWAP_FILE="${WAITROOM_LASTSWAP_FILE:-$DIR/waitroom-last-swap}"
STAMP=$DIR/keep-warm-at
HYST_S="${KEEPWARM_HYST_S:-180}"

# --- manual control suppression: lock present, or manual mode with a live
# suppression window (missing/unreadable files fail OPEN — no suppression).
SUPPRESSED=$(python3 - "$STATE_DIR/model-lock.json" "$STATE_DIR/manual-control.json" <<'PY'
import json, sys, time

def suppressed() -> bool:
    try:
        if json.load(open(sys.argv[1])):
            return True                       # a lock owns the slot
    except Exception:
        pass
    try:
        m = json.load(open(sys.argv[2]))
    except Exception:
        return False
    if m.get("mode") != "manual":
        return False
    u = m.get("suppress_backstops_until")
    try:
        return u is None or float(u) > time.time()
    except Exception:
        return True                           # corrupt deadline: err on the operator's side

print(1 if suppressed() else 0)
PY
)
[ "$SUPPRESSED" = "1" ] && exit 0

# --- hysteresis: a very recent swap (or our own very recent warm) settles alone
now="$(date +%s)"
for f in "$LASTSWAP_FILE" "$STAMP"; do
  t="$(stat -c %Y "$f" 2>/dev/null || echo 0)"
  if [ $((now - t)) -lt "$HYST_S" ]; then exit 0; fi
done

curl -sf -m 5 "$SWAP/health" -o /dev/null || exit 0           # swap itself down

# Pitfall (fixed 2026-11-06): two bugs made this conclude "VRAM empty" on every
# 60 s tick and fire a warm request mid-switch. (1) /running was called with no
# Authorization header, so llama-swap answered 401 with an empty body; (2) it
# grepped "model_id", but the payload keys the model name as "model".
RUNNING="$(curl -sf -m 5 -H "Authorization: Bearer $KEY" "$SWAP/running" 2>/dev/null | grep -o '"model"' | wc -l)"
[ "${RUNNING:-0}" -gt 0 ] && exit 0                          # something is loaded: hands off

# ADOPTION (mpu cutover, 2026-12-13): strata-swift is an always-on unit that
# loads its model BY ITSELF, so after a reboot llama-swap's current model is nil
# while its engine is already healthy. The unit gate below read that as "a load
# is in flight" and stood down forever, and the door then held traffic against
# its legacy fail-open port until a human clicked Load in the console (mpu's
# 2026-12-13 boot: the door logged "backend down; holding" for ~2 min, Spec
# clicked, and only then did :8080 route). Adopt instead: name the model the box
# WANTS (current-model.sh) in a tiny completion — llama-swap's keepalive sees the
# unit active and blocks, and checkEndpoint (/health) adopts the live engine,
# which is exactly what the console button does. Gated on THAT model's own port
# answering /health, so an in-flight load of a DIFFERENT model is never
# disturbed (the 2026-11-16 "don't warm Qwen over a DeepSeek load" lesson holds).
MODEL="$("$DIR/current-model.sh" 2>/dev/null)"
PORT="$(/usr/bin/python3 -c '
import sys, yaml
cfg, want = sys.argv[1], sys.argv[2]
c = yaml.safe_load(open(cfg)) or {}
ms = c.get("models") or {}
items = ms.items() if isinstance(ms, dict) else [(m.get("name"), m) for m in ms if isinstance(m, dict)]
for name, m in items:
    if name == want and m.get("proxy"):
        print(str(m["proxy"]).rstrip("/").rsplit(":", 1)[-1]); break
' "$DIR/config.yaml" "$MODEL" 2>/dev/null)"
if [ -n "$MODEL" ] && [ -n "$PORT" ] && curl -sf -m 5 "http://127.0.0.1:${PORT}/health" -o /dev/null; then
  date +%s > "$STAMP"          # stamp before firing, exactly like the warm path below
  echo "keep-warm: nothing loaded but $MODEL is healthy on :$PORT — adopting"
  systemd-run --quiet --collect --unit="keep-warm-adopt-$(date +%s)" \
    /usr/bin/curl -s -m 3600 \
    -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
    -d "{\"model\":\"$MODEL\",\"messages\":[{\"role\":\"user\",\"content\":\"ping\"}],\"max_tokens\":512}" \
    "$SWAP/v1/chat/completions" -o /dev/null
  exit 0
fi

# Second gate: while ANY catalog model unit is up or coming up, hands off —
# closing the window where /running is briefly empty but a load is already in
# flight. Registry-driven: every model, present and future, is covered.
UNITS=$(python3 "$DIR/llpc_models.py" all-units 2>/dev/null) || UNITS=""
if [ -z "$UNITS" ]; then
  echo "keep-warm: model registry unreadable — not warming (fix llpc_models.py check)"
  exit 0
fi
for u in $UNITS; do
  systemctl is-active --quiet "$u" && exit 0
  systemctl is-activating --quiet "$u" 2>/dev/null && exit 0
done

# --- pick the model: fresh intent > default-model file > first catalog text model
# One implementation, shared with the plan installer (current-model.sh).
MODEL=$("$DIR/current-model.sh")

date +%s > "$STAMP"   # stamp before firing: concurrent ticks must not stack loads
# Fire the tiny completion as a TRANSIENT systemd unit — never nohup from a
# oneshot service: systemd kills the whole service cgroup the instant the main
# process exits, which reaped the detached curl mid-request (2026-11-09
# postmortem: engine dead 2h20m, every tick's warm curl died unstamped, the
# 2026-11-08 rewrite lost the survival guarantee the old caller had).
# max_tokens >= 512: the Qwen 3.8 reasoning models return content=null below it.
echo "keep-warm: nothing loaded, no unit up — firing warm for '$MODEL'"
systemd-run --quiet --collect --unit="keep-warm-ping-$(date +%s)" \
  /usr/bin/curl -s -m 3600 \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d "{\"model\":\"$MODEL\",\"messages\":[{\"role\":\"user\",\"content\":\"ping\"}],\"max_tokens\":512}" \
  "$SWAP/v1/chat/completions" -o /dev/null
exit 0
