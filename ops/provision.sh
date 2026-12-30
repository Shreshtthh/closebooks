#!/usr/bin/env bash
# Idempotent Sprites 2 provisioner for CloseBooks (Fly.io Hack-mas 2026).
# Usage: ./ops/provision.sh <FLY_ORG_SLUG>
#
# Verified against flyctl v0.5.44 and OpenAPI 2026-12-01:
# - Uses durable disks on all 3 Sprites (fits inside Free-plan 3-Sprite cap; --ephemeral-disk 409s on restore)
# - Enforces strict worker provisioning order:
#   label -> apt/pip packages -> code push -> chown sprite -> runner service -> deny-all egress (--yes)
#   -> verify runner survives cold restart -> golden checkpoint ckpt_a -> fork cb-worker-b
#   -> immediately create cb-worker-b's OWN golden checkpoint ckpt_b (forks don't inherit parent checkpoints!)
set -euo pipefail

export PATH="$HOME/.fly/bin:$PATH"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

ORG="${1:-${FLY_ORG:-}}"
if [[ -z "$ORG" ]]; then
  echo "Usage: $0 <fly-org-slug>" >&2
  exit 1
fi

BRIDGE="cb-bridge"
WORKER_A="cb-worker-a"
WORKER_B="cb-worker-b"

echo "==> [1/8] Checking flyctl authentication and existing Sprites in org '$ORG'..."
flyctl auth whoami >/dev/null
EXISTING="$(flyctl sprites list -o "$ORG" --json | jq -r '(.sprites // .)[] | .name // empty' || true)"

sprite_exists() {
  grep -Fxq "$1" <<<"$EXISTING"
}

echo "==> [2/8] Provisioning $BRIDGE (durable disk, label cb-vault, idle-timeout 5m, spend-limit \$2)..."
if ! sprite_exists "$BRIDGE"; then
  flyctl sprites create -o "$ORG" "$BRIDGE" \
    --label cb-vault \
    --idle-timeout 5m \
    --skip-console
else
  flyctl sprites config update -o "$ORG" "$BRIDGE" --idle-timeout 5m >/dev/null
  flyctl sprites labels add -o "$ORG" cb-vault "$BRIDGE" >/dev/null || true
fi
flyctl sprites spend-limit set -o "$ORG" "$BRIDGE" 2.00 >/dev/null

echo "==> [3/8] Provisioning $WORKER_A (durable disk, label cb-worker, spend-limit \$1)..."
if ! sprite_exists "$WORKER_A"; then
  flyctl sprites create -o "$ORG" "$WORKER_A" \
    --label cb-worker \
    --skip-console
else
  flyctl sprites labels add -o "$ORG" cb-worker "$WORKER_A" >/dev/null || true
fi
flyctl sprites spend-limit set -o "$ORG" "$WORKER_A" 1.00 >/dev/null
flyctl sprites keep-awake -o "$ORG" "$WORKER_A" --for 10m >/dev/null || true

echo "==> [4/8] Installing OCR, PDF, ExifTool, and DuckDB toolchain on $WORKER_A..."
flyctl sprites file push -o "$ORG" -s "$WORKER_A" -p \
  ./requirements-worker.txt /home/sprite/closebooks/requirements-worker.txt

NEED_APT="$(flyctl sprites exec -o "$ORG" -s "$WORKER_A" --no-port-forward -- \
  bash -c 'if /home/sprite/venv/bin/python -c "import duckdb, pdfplumber, openpyxl, PIL" >/dev/null 2>&1 && command -v tesseract pdftoppm pdftotext >/dev/null 2>&1; then echo no; else echo yes; fi')"

if [[ "$NEED_APT" == *"yes"* ]]; then
  flyctl sprites network-policy reset -o "$ORG" "$WORKER_A" --yes >/dev/null 2>&1 || true
  flyctl sprites keep-awake -o "$ORG" "$WORKER_A" --for 10m >/dev/null || true
  flyctl sprites exec -o "$ORG" -s "$WORKER_A" --no-port-forward --timeout 10m -- \
    bash -c '
      set -euo pipefail
      sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq
      sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
        poppler-utils tesseract-ocr qpdf libimage-exiftool-perl python3-venv python3-pip
      sudo chown -R sprite:sprite /home/sprite/closebooks
      if [[ ! -d /home/sprite/venv ]]; then
        python3 -m venv /home/sprite/venv
      fi
      /home/sprite/venv/bin/pip install --quiet --upgrade pip
      /home/sprite/venv/bin/pip install --quiet -r /home/sprite/closebooks/requirements-worker.txt
    '
else
  echo "    Toolchain already installed on $WORKER_A; skipping apt/pip."
fi

echo "==> [5/8] Uploading worker code, registering runner (:8082), and locking $WORKER_A to DENY-ALL egress..."
flyctl sprites exec -o "$ORG" -s "$WORKER_A" --no-port-forward -- \
  bash -c 'sudo rm -rf /home/sprite/closebooks/*.py /home/sprite/closebooks/__pycache__ /home/sprite/closebooks/worker'
flyctl sprites file push -o "$ORG" -s "$WORKER_A" -r -p \
  ./worker /home/sprite/closebooks/worker
flyctl sprites exec -o "$ORG" -s "$WORKER_A" --no-port-forward -- \
  sudo chown -R sprite:sprite /home/sprite/closebooks

flyctl sprites services register -o "$ORG" -s "$WORKER_A" runner \
  --port 8082 --protocol http --restart always \
  --cwd /home/sprite/closebooks \
  -- /home/sprite/venv/bin/python -m worker.runner_server

# Apply host-enforced total internet blackout (--yes skips cold-restart prompt)
echo '{"rules":[{"domain":"*","action":"deny"}]}' \
  | flyctl sprites network-policy set -o "$ORG" "$WORKER_A" --file - --yes

flyctl sprites keep-awake -o "$ORG" "$WORKER_A" --for 10m >/dev/null || true

# Verify runner comes back healthy after the network-policy cold restart
flyctl sprites exec -o "$ORG" -s "$WORKER_A" --no-port-forward --timeout 1m -- \
  bash -c '
    for i in $(seq 1 25); do
      if curl -fsS http://127.0.0.1:8082/health >/dev/null 2>&1; then exit 0; fi
      sleep 1
    done
    echo "runner failed to listen on :8082 after deny-all restart" >&2
    exit 1
  '
flyctl sprites keep-awake -o "$ORG" "$WORKER_A" --release >/dev/null 2>&1 || true

echo "==> [6/8] Ensuring golden checkpoint on $WORKER_A, forking $WORKER_B, and checkpointing $WORKER_B..."
CKPT_A="$(flyctl sprites checkpoint list -o "$ORG" -s "$WORKER_A" --json | jq -r 'if length > 0 then (sort_by(.create_time) | .[-1].id) else "" end')"
if [[ -z "$CKPT_A" ]]; then
  flyctl sprites checkpoint create -o "$ORG" -s "$WORKER_A" --comment "closebooks-golden" >/dev/null
  CKPT_A="$(flyctl sprites checkpoint list -o "$ORG" -s "$WORKER_A" --json | jq -r 'sort_by(.create_time) | .[-1].id')"
fi
echo "    $WORKER_A golden checkpoint: $CKPT_A"

EXISTING="$(flyctl sprites list -o "$ORG" --json | jq -r '(.sprites // .)[] | .name // empty' || true)"
if sprite_exists "$WORKER_B"; then
  echo "    Recreating $WORKER_B from latest $WORKER_A@$CKPT_A..."
  flyctl sprites destroy -o "$ORG" "$WORKER_B" --yes >/dev/null || true
  for _ in $(seq 1 20); do
    if ! flyctl sprites info -o "$ORG" "$WORKER_B" >/dev/null 2>&1; then break; fi
    sleep 2
  done
fi

flyctl sprites fork -o "$ORG" "$WORKER_A" --checkpoint "$CKPT_A" --name "$WORKER_B"
flyctl sprites spend-limit set -o "$ORG" "$WORKER_B" 1.00 >/dev/null

# CRITICAL: A fork does NOT inherit parent checkpoints! Create cb-worker-b's own golden checkpoint now:
flyctl sprites checkpoint create -o "$ORG" -s "$WORKER_B" --comment "closebooks-golden" >/dev/null
CKPT_B="$(flyctl sprites checkpoint list -o "$ORG" -s "$WORKER_B" --json | jq -r 'sort_by(.create_time) | .[-1].id')"
echo "    $WORKER_B golden checkpoint: $CKPT_B"

echo "==> [7/8] Creating internal network & platform capability Service Grants..."
create_or_update_grant() {
  local gid="$1" svc="$2" src="$3" tgt="$4" desc="$5"
  flyctl sprites grants delete -o "$ORG" "$gid" --service "$svc" --yes >/dev/null 2>&1 || true
  flyctl sprites grants create -o "$ORG" "$gid" \
    --service "$svc" \
    --source-label "$src" \
    --target-label "$tgt" \
    --description "$desc"
}

create_or_update_grant "cb-bridge-to-runner" "runner" "cb-vault" "cb-worker" \
  "CloseBooks bridge dispatches jobs to air-gapped workers"
create_or_update_grant "cb-worker-to-boxfs" "boxfs" "cb-worker" "cb-vault" \
  "Air-gapped workers pull read-only staged batches from boxfs"
create_or_update_grant "cb-bridge-restore-workers" "sprite.restore" "cb-vault" "cb-worker" \
  "CloseBooks bridge wipes workers to golden checkpoints with zero tokens on disk"
create_or_update_grant "cb-bridge-start-workers" "sprite.start" "cb-vault" "cb-worker" \
  "CloseBooks bridge wakes cold/suspended workers before checkpoint restore" || true

echo "==> [8/8] Deploying bridge services (:8080 public http, :8081 internal boxfs) & weekly Automation..."
if [[ ! -f ./seed/generated_pack/bank_statement_dec_2026.csv ]]; then
  echo "    Generating calibrated 6-file seed pack locally..."
  if [[ -x ./.venv/bin/python ]]; then
    ./.venv/bin/python -m seed.generate_demo_pack
  else
    python3 -m seed.generate_demo_pack
  fi
fi

cat > ./bridge/runtime_config.json <<EOF
{
  "org": "$ORG",
  "bridge_sprite": "$BRIDGE",
  "worker_a": "$WORKER_A",
  "worker_b": "$WORKER_B",
  "ckpt_a": "$CKPT_A",
  "ckpt_b": "$CKPT_B",
  "transport_mode": "boxfs_pull",
  "box_comments_supported": false,
  "bridge_egress_mode": "pending_preflight"
}
EOF

flyctl sprites keep-awake -o "$ORG" "$BRIDGE" --for 5m >/dev/null || true
flyctl sprites file push -o "$ORG" -s "$BRIDGE" -r -p \
  ./bridge ./worker ./seed /home/sprite/closebooks/
flyctl sprites exec -o "$ORG" -s "$BRIDGE" --no-port-forward -- \
  sudo chown -R sprite:sprite /home/sprite/closebooks

flyctl sprites services register -o "$ORG" -s "$BRIDGE" boxfs \
  --port 8081 --protocol http --restart always \
  --cwd /home/sprite/closebooks \
  -- python3 -m bridge.boxfs_server

flyctl sprites services register -o "$ORG" -s "$BRIDGE" http \
  --port 8080 --protocol http --restart always \
  --cwd /home/sprite/closebooks \
  -- python3 -m bridge.server

flyctl sprites config update -o "$ORG" "$BRIDGE" --url-auth public >/dev/null

# Weekly Monday 9:00 AM America/Los_Angeles book-closing automation
flyctl sprites automations create -o "$ORG" "$BRIDGE" weekly-close \
  --cron '0 9 * * MON' \
  --timezone America/Los_Angeles \
  --after sleep_if_woken \
  --exec -- sh -c 'cd /home/sprite/closebooks && python3 -m bridge.cli_cron'
flyctl sprites keep-awake -o "$ORG" "$BRIDGE" --release >/dev/null 2>&1 || true

PUBLIC_URL="$(flyctl sprites url -o "$ORG" "$BRIDGE" || true)"
echo ""
echo "============================================================"
echo " CloseBooks Phase A Infrastructure Provisioned!"
echo " Public URL : $PUBLIC_URL"
echo " Worker A   : $WORKER_A (ckpt=$CKPT_A, deny-all egress)"
echo " Worker B   : $WORKER_B (ckpt=$CKPT_B, forked + deny-all egress)"
echo " Next Step  : python3 ops/preflight_check.py $ORG"
echo "============================================================"
