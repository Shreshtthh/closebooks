#!/usr/bin/env bash
# Fast incremental code deployment & golden checkpoint refresh for CloseBooks.
# Usage:
#   ./ops/deploy.sh <FLY_ORG_SLUG>               # redeploy workers + refresh ckpt_a/ckpt_b + redeploy bridge
#   ./ops/deploy.sh <FLY_ORG_SLUG> --bridge-only # redeploy cb-bridge code/UI only (~8s)
set -euo pipefail

export PATH="$HOME/.fly/bin:$PATH"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

ORG="${1:-${FLY_ORG:-}}"
MODE="${2:-full}"
if [[ -z "$ORG" ]]; then
  echo "Usage: $0 <fly-org-slug> [--bridge-only]" >&2
  exit 1
fi

BRIDGE="cb-bridge"
WORKER_A="cb-worker-a"
WORKER_B="cb-worker-b"
CFG_FILE="./bridge/runtime_config.json"

if [[ ! -f ./seed/generated_pack/bank_statement_dec_2026.csv ]]; then
  echo "==> Generating calibrated 6-file seed pack locally..."
  if [[ -x ./.venv/bin/python ]]; then
    ./.venv/bin/python -m seed.generate_demo_pack
  else
    python3 -m seed.generate_demo_pack
  fi
fi

if [[ "$MODE" != "--bridge-only" ]]; then
  echo "==> [1/3] Pushing updated worker code to $WORKER_A and restarting runner (:8082)..."
  flyctl sprites keep-awake -o "$ORG" "$WORKER_A" --for 5m >/dev/null || true
  flyctl sprites exec -o "$ORG" -s "$WORKER_A" --no-port-forward -- \
    bash -c 'sudo rm -rf /home/sprite/closebooks/worker'
  flyctl sprites file push -o "$ORG" -s "$WORKER_A" -r -p \
    ./worker /home/sprite/closebooks/worker
  flyctl sprites exec -o "$ORG" -s "$WORKER_A" --no-port-forward -- \
    sudo chown -R sprite:sprite /home/sprite/closebooks
  flyctl sprites services restart -o "$ORG" -s "$WORKER_A" runner --yes >/dev/null

  flyctl sprites exec -o "$ORG" -s "$WORKER_A" --no-port-forward --timeout 1m -- \
    bash -c '
      for i in $(seq 1 25); do
        if curl -fsS http://127.0.0.1:8082/health >/dev/null 2>&1; then exit 0; fi
        sleep 1
      done
      echo "runner failed to listen on :8082" >&2
      exit 1
    '
  flyctl sprites keep-awake -o "$ORG" "$WORKER_A" --release >/dev/null 2>&1 || true

  echo "==> [2/3] Refreshing golden checkpoints on $WORKER_A and forked $WORKER_B..."
  flyctl sprites checkpoint create -o "$ORG" -s "$WORKER_A" --comment "closebooks-deploy" >/dev/null
  CKPT_A="$(flyctl sprites checkpoint list -o "$ORG" -s "$WORKER_A" --json | jq -r 'sort_by(.create_time) | .[-1].id')"
  echo "    $WORKER_A new checkpoint: $CKPT_A"

  flyctl sprites destroy -o "$ORG" "$WORKER_B" --yes >/dev/null 2>&1 || true
  for _ in $(seq 1 20); do
    if ! flyctl sprites info -o "$ORG" "$WORKER_B" >/dev/null 2>&1; then break; fi
    sleep 2
  done

  flyctl sprites fork -o "$ORG" "$WORKER_A" --checkpoint "$CKPT_A" --name "$WORKER_B"
  flyctl sprites spend-limit set -o "$ORG" "$WORKER_B" 1.00 >/dev/null
  flyctl sprites checkpoint create -o "$ORG" -s "$WORKER_B" --comment "closebooks-deploy" >/dev/null
  CKPT_B="$(flyctl sprites checkpoint list -o "$ORG" -s "$WORKER_B" --json | jq -r 'sort_by(.create_time) | .[-1].id')"
  echo "    $WORKER_B new checkpoint: $CKPT_B"

  python3 - "$CFG_FILE" "$ORG" "$BRIDGE" "$WORKER_A" "$WORKER_B" "$CKPT_A" "$CKPT_B" <<'PY'
import json, pathlib, sys
cfg_path = pathlib.Path(sys.argv[1])
org, bridge, wa, wb, ca, cb = sys.argv[2:8]
cfg = json.loads(cfg_path.read_text()) if cfg_path.exists() else {}
cfg.update({
    "org": org,
    "bridge_sprite": bridge,
    "worker_a": wa,
    "worker_b": wb,
    "ckpt_a": ca,
    "ckpt_b": cb,
})
cfg.setdefault("transport_mode", "boxfs_pull")
cfg.setdefault("box_comments_supported", False)
cfg.setdefault("bridge_egress_mode", "deny_all")
cfg_path.write_text(json.dumps(cfg, indent=2) + "\n")
PY
fi

echo "==> [3/3] Pushing updated bridge/UI/seed files to $BRIDGE and restarting boxfs + http..."
flyctl sprites file push -o "$ORG" -s "$BRIDGE" -r -p \
  ./bridge ./worker ./seed /home/sprite/closebooks/
flyctl sprites exec -o "$ORG" -s "$BRIDGE" --no-port-forward -- \
  sudo chown -R sprite:sprite /home/sprite/closebooks

flyctl sprites services restart -o "$ORG" -s "$BRIDGE" boxfs --yes >/dev/null
flyctl sprites services restart -o "$ORG" -s "$BRIDGE" http --yes >/dev/null

PUBLIC_URL="$(flyctl sprites url -o "$ORG" "$BRIDGE" --json 2>/dev/null | jq -r '.url // empty' || true)"
if [[ -z "$PUBLIC_URL" ]]; then
  PUBLIC_URL="$(flyctl sprites url -o "$ORG" "$BRIDGE" | grep -Eo 'https://[^[:space:]]+' | head -n1 || true)"
fi

if [[ -n "$PUBLIC_URL" ]]; then
  echo "==> Verifying public health at ${PUBLIC_URL%/}/health ..."
  curl -fsS "${PUBLIC_URL%/}/health" && echo ""
fi
echo "==> Deploy complete! Public Workbench: $PUBLIC_URL"
