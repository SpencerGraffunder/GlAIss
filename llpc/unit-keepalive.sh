#!/bin/bash
# llpc llama-swap helper: systemd-upstream keepalive for a `cmd:` entry, with a
# strict EJECT-BEFORE-LOAD gate and SWAP SERIALIZATION.
#
# llama-swap executes `cmd` WITHOUT a shell: it whitespace-splits the string
# into argv and execs it, so shell syntax (`;`, `while`, `$(...)`) and
# multi-line YAML blocks do not work — the tokens reach the target binary as
# literal arguments and the upstream "exits prematurely". Hence this script,
# invoked with plain args:
#
#   cmd: /home/graffunder/llama-swap/unit-keepalive.sh <unit> [poll]
#
# WHICH SIBLINGS TO EJECT AND WHICH PORT TO WAIT FOR COME FROM THE MODEL
# REGISTRY (mpu_models.py -> llama-swap/config.yaml), NOT from argv: every
# other catalog engine is a sibling, so adding a model needs no edit here, and
# an engine the registry cannot see is refused rather than run invisibly
# (2026-11-16: a model missing from the backstops' lists was evicted by them).
#
# Semantics:
#   0. DECLARE: every invocation writes its unit name into the swap-desired
#      file BEFORE taking the lock — the newest invocation is the box's intent.
#      (2026-11-09 incident: two overlapping swaps interleaved and a stale
#      worker started llama-qwen AFTER the newer swap had already committed.)
#   1. SERIALIZE: hold an exclusive flock around eject→load, so two swaps can
#      never interleave their stop/start sequences.
#   2. EJECT: stop every other catalog engine, wait until systemd reports each
#      one inactive/undeactivating, then wait for GPU memory usage to stop
#      shrinking. Why: the models are mutually exclusive on VRAM, and a load
#      that starts while the predecessor's CUDA context is still being released
#      dies on `cudaMalloc failed: out of memory`. llama-swap's own group stop
#      runs concurrently with the next cmd and does not wait for the memory to
#      actually come back. Since 2026-11-09 the text units stop through the
#      drain-gate (ExecStop), which holds the stop while a live generation is
#      streaming — this wait window covers that too.
#   3. STALE-CHECK: after the eject wait (which can last minutes), re-read the
#      swap-desired file. If another keepalive declared a different unit while
#      we were waiting, we lost the race: abort WITHOUT starting, so a stale
#      swap can never resurrect its model under the newer one.
#   4. PORT PATIENCE: wait until this engine's own served port has no listener
#      before starting — a predecessor's unit can report inactive while its
#      process still holds the port (NCCL/cleanup); an engine started into a
#      held port exits 1 and Restart=on-failure storms every 30s. (Skipped when
#      THIS unit is already active — that is the adopt path, the listener is us.)
#   5. LOAD: reset-failed (a start-limit trip from a previous collision must
#      not block an explicit start) then start this unit, and block for as long
#      as it is active — which is what llama-swap needs from a cmd (the process
#      must live while the model is loaded). To evict, llama-swap kills this
#      script and runs cmdStop.
set -u
unit=${1:?usage: unit-keepalive.sh <systemd-unit> [poll-seconds]}
poll=${2:-5}

HERE=$(cd "$(dirname "$0")" && pwd)
STATE_DIR="${KEEPALIVE_DIR:-$HOME/.llama-swap}"
LOCK="$STATE_DIR/swap.lock"
DESIRED="$STATE_DIR/swap-desired"
mkdir -p "$STATE_DIR"

reg() { python3 "$HERE/mpu_models.py" "$@"; }

# --- canonicalize the unit token through the registry ------------------------
# The unit name arrives from llama-swap's IN-MEMORY config, which can lag the
# config.yaml on disk (2026-11-30 incident: the DeepSeek cutover left the
# running daemon on the pre-cutover unit name; every stale load ejected the
# backstop's correct engine and started the retired unit). Whatever name
# arrives, the registry's canonical unit for that model is what gets declared,
# ejected and started.
canon=$(reg unit "$unit" 2>/dev/null) || canon=""
if [ -n "$canon" ] && [ "$canon" != "$unit" ]; then
  echo "keepalive[$unit]: registry canonicalizes this model to '$canon' (stale daemon config?) — acting as '$canon'" >&2
  unit="$canon"
fi

unit_busy() {
  systemctl is-active --quiet "$1" && return 0
  systemctl is-activating --quiet "$1" 2>/dev/null && return 0
  systemctl show "$1" -p ActiveState --value 2>/dev/null | grep -qE 'deactivating|activating' && return 0
  return 1
}

gpu_used_mib() {
  nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits 2>/dev/null \
    | awk '{s += $1} END {if (NR > 0) print s+0}'
}

port_busy() {
  ss -ltn "( sport = :$1 )" 2>/dev/null | grep -q LISTEN
}

# --- registry: refuse to run an engine nobody else can see -------------------
PORT=$(reg port "$unit") || PORT=""
if [ -z "$PORT" ]; then
  echo "keepalive[$unit]: not in the model registry (config.yaml) — add it as a models.<name> entry so the backstops, the queue and the start guard can see it" >&2
  exit 1
fi
SIBLINGS=$(reg siblings "$unit") || SIBLINGS=""
if [ -z "$SIBLINGS" ]; then
  echo "keepalive[$unit]: registry returned no siblings — refusing to load without an eject list" >&2
  exit 1
fi

# --- 0. declare intent (atomic, before the lock: a queued newer swap must
#        out-declare us even while we hold the lock mid-eject) ---
printf '%s\n' "$unit" > "$DESIRED.tmp.$$" && mv -f "$DESIRED.tmp.$$" "$DESIRED"

# --- 1. serialize swaps (cap covers a full drain-gate hold) ---
exec 9>"$LOCK"
if ! flock -w 1800 9; then
  echo "keepalive[$unit]: swap lock busy >1800s — another swap is wedged; aborting"
  exit 1
fi

eject_siblings() {
  local -a list=()
  local u
  IFS=',' read -ra req <<< "$SIBLINGS"
  for u in "${req[@]}"; do
    [ -z "$u" ] && continue
    unit_busy "$u" && list+=("$u")
  done
  [ ${#list[@]} -eq 0 ] && return 0

  echo "keepalive[$unit]: ejecting before load: ${list[*]}"
  sudo systemctl stop --no-block "${list[@]}" || true

  # A sibling stopped through the drain-gate can legitimately take minutes
  # (live generations drain first; 2026-11-09 incident). Wait it out —
  # starting this unit against an active sibling just fails its ExecStartPre.
  for i in $(seq 1 1250); do
    local busy=0
    for u in "${list[@]}"; do unit_busy "$u" && busy=1; done
    [ "$busy" -eq 0 ] && break
    [ $((i % 60)) -eq 0 ] && echo "keepalive[$unit]: still waiting for eject of ${list[*]} (${i}s — live generation draining?)"
    sleep 1
  done

  # Memory settle: three equal consecutive readings means the CUDA contexts are
  # gone, not just that systemd thinks the units stopped.
  local prev="" stable=0 used
  for _ in $(seq 1 45); do
    used=$(gpu_used_mib)
    [ -z "$used" ] && break
    if [ "$used" = "$prev" ]; then
      stable=$((stable + 1))
      [ "$stable" -ge 3 ] && break
    else
      stable=0; prev=$used
    fi
    sleep 1
  done
  echo "keepalive[$unit]: VRAM settled at ${used:-?} MiB used — loading"
}

eject_siblings

# --- 3. stale-swap abort: intent moved on while we were locking/ejecting ---
cur=$(cat "$DESIRED" 2>/dev/null)
if [ "$cur" != "$unit" ]; then
  echo "keepalive[$unit]: ABORT stale — swap intent moved to '$cur' while we were ejecting; not starting"
  exit 0
fi

# --- 4. port patience (skip when we are already the loaded/adopted unit) ---
if ! unit_busy "$unit"; then
  if port_busy "$PORT"; then
    echo "keepalive[$unit]: :$PORT still held by a predecessor's dying process — waiting"
    # 150s, matching the unit's ExecStartPre guard (port-guard.py
    # GUARD_PORT_WAIT_S): a ~100 GB engine unmaps its pinned arena and CUDA
    # contexts slowly, and every second of that is legitimate work, not a hang.
    # Absorbing it HERE (before a start job exists) is cheaper than letting the
    # guard pay it, because the guard's wait has to fit inside the unit's
    # TimeoutStartSec and its failure is invisible to llama-swap.
    for i in $(seq 1 150); do
      port_busy "$PORT" || break
      sleep 1
    done
    if port_busy "$PORT"; then
      echo "keepalive[$unit]: :$PORT STILL busy after 150s — starting anyway; the unit's start guard decides"
    fi
  fi
fi

# --- 5. load + residency ---
sudo systemctl reset-failed "$unit" 2>/dev/null || true
if ! sudo systemctl start "$unit"; then
  # llama-swap's only report of this exit is "upstream command exited
  # prematurely", which names no cause. Say WHY where the operator is looking:
  # the unit's failure result and its last journal lines (that is where a
  # port-guard refusal, a start-limit-hit or a bad ExecStartPre shows itself).
  echo "keepalive[$unit]: systemctl start FAILED (result=$(systemctl show "$unit" -p Result --value), state=$(systemctl is-active "$unit" 2>/dev/null)) — last journal lines:" >&2
  journalctl -u "$unit" --no-pager -n 8 -o short-iso 2>/dev/null | sed 's/^/  /' >&2
  exit 1
fi
exec 9>&-   # residency must not block the next swap
while systemctl is-active --quiet "$unit"; do
  sleep "$poll"
done
