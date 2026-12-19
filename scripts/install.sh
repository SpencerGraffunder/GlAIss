#!/usr/bin/env bash
# Install/deploy GlAIss and its llpc waitroom-side integration.
#
# Usage:
#   scripts/install.sh web       # install/restart the GlAIss :8899 web console
#   scripts/install.sh waitroom  # install/waitroom code and unit (restarts routing)
#   scripts/install.sh all       # both
#
# Safety: model units (strata31, llama-qwen, comfyui, xolotl-dsv41) are never
# touched. waitroom restarts only model-waitroom, which can pause a routing
# decision briefly; use --no-restart to stage without restarting.
set -euo pipefail

REPO="${REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
DEST="${DEST:-/opt/glaiss}"
STATE_DIR="${STATE_DIR:-/var/lib/glaiss}"
MPU_HOME="${MPU_HOME:-/home/graffunder}"
MPU_SWAP="${MPU_SWAP:-${MPU_HOME}/llama-swap}"
WEB_UNIT="${WEB_UNIT:-/etc/systemd/system/glaiss.service}"
WAITROOM_UNIT="${WAITROOM_UNIT:-/etc/systemd/system/model-waitroom.service}"
DO_WEB=0
DO_WAITROOM=0
RESTART=1
ORIGINAL_ARGS=("$@")

usage() { sed -n '2,9p' "$0" >&2; exit 2; }
while [[ $# -gt 0 ]]; do
  case "$1" in
    web) DO_WEB=1 ;;
    waitroom) DO_WAITROOM=1 ;;
    all) DO_WEB=1; DO_WAITROOM=1 ;;
    --no-restart) RESTART=0 ;;
    -h|--help) usage ;;
    *) echo "unknown argument: $1" >&2; usage ;;
  esac
  shift
done
[[ $((DO_WEB + DO_WAITROOM)) -eq 0 ]] && usage

if [[ $EUID -ne 0 ]]; then
  exec sudo "$0" "${ORIGINAL_ARGS[@]}"
fi

sync_repo() {
  install -d -o graffunder -g graffunder "$DEST"
  rsync -a --delete \
    --exclude '.git/' \
    --exclude '.venv/' \
    --exclude '__pycache__/' \
    --exclude '*.py[cod]' \
    --exclude 'glaiss_config.json' \
    "$REPO/" "$DEST/"
}

install_web() {
  echo "==> syncing GlAIss from $REPO to $DEST"
  sync_repo
  install -d -o graffunder -g graffunder "$STATE_DIR"
  if [[ ! -d "$DEST/.venv" ]]; then
    sudo -u graffunder python3 -m venv "$DEST/.venv"
  fi
  sudo -u graffunder "$DEST/.venv/bin/pip" install -q -U pip wheel
  sudo -u graffunder "$DEST/.venv/bin/pip" install -q -r "$REPO/requirements.txt"
  install -m 0644 "$REPO/systemd/glaiss.service" "$WEB_UNIT"
  systemctl daemon-reload
  systemctl enable glaiss.service
  if [[ "$RESTART" == "1" ]]; then
    systemctl restart glaiss.service
  fi
  systemctl --no-pager --full status glaiss.service || true
}

install_waitroom() {
  echo "==> installing llpc waitroom-side code into $MPU_SWAP"
  backup="$MPU_SWAP/.pre-glaiss-$(date +%Y%m%d-%H%M%S)"
  install -d -o graffunder -g graffunder "$backup"
  for f in waitroom.py current-model.sh slot-watchdog.py swap-to.sh keep-default-warm.sh \
           port-guard.py unit-keepalive.sh drain-gate.py mpu_models.py; do
    if [[ -e "$MPU_SWAP/$f" ]]; then
      install -o graffunder -g graffunder "$MPU_SWAP/$f" "$backup/$f"
    fi
    install -o graffunder -g graffunder -m 0755 "$REPO/llpc/$f" "$MPU_SWAP/$f"
  done
  install -o graffunder -g graffunder -m 0644 "$REPO/llpc/model_control.py" "$MPU_SWAP/model_control.py"
  install -m 0644 "$REPO/systemd/model-waitroom.service" "$WAITROOM_UNIT"
  # Engine units: port-guard.py waits up to 150s for a dying predecessor to
  # release the engine's own port, so every engine unit needs a start timeout
  # larger than that. systemd's 90s default killed the guard mid-wait on
  # 2026-12-18: the unit restarted into `activating`, and port-guard refused
  # every other engine for as long as it sat there. Only engines installed on
  # this box get a drop-in (idempotent, so a catalog change needs no edit here).
  for u in strata31 strata-swift ninfer-qwen4 xolotl-dsv41 maya-glm53 comfyui; do
    if [[ -e "/etc/systemd/system/$u.service" ]]; then
      install -d "/etc/systemd/system/$u.service.d"
      install -m 0644 "$REPO/llpc/systemd/40-start-budget.conf" \
        "/etc/systemd/system/$u.service.d/40-start-budget.conf"
    fi
  done
  systemctl daemon-reload
  systemctl enable model-waitroom.service
  if [[ "$RESTART" == "1" ]]; then
    systemctl restart model-waitroom.service
  fi
  systemctl --no-pager --full status model-waitroom.service || true
}

[[ $DO_WEB == 1 ]] && install_web
[[ $DO_WAITROOM == 1 ]] && install_waitroom
echo "GlAIss install complete."
