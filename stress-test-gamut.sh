#!/usr/bin/env bash
# NervCTF full evaluation gamut — runs Parts A through D from TEST-PLAN.md.
#
# Prerequisites:
#   1. Export MONITOR_TOKEN (monitor admin token).
#   2. Export CTFD_TOKEN (CTFd admin API token; needed for Part C only).
#   3. Set MONITOR_DB_REMOTE to the path of monitor.db on the SSH target
#      (default: /home/admin/remote-monitor/data/monitor.db).
#   4. The monitor must be running the NORMAL-pragma build.
#   5. Challenges must be deployed: nervctf deploy.
#
# Usage:
#   source ./.env        # loads MONITOR_TOKEN, CTFD_TOKEN from .env
#   ./stress-test-gamut.sh
#
# All artifacts go into ./suite/<TEST-ID>/ (results.json, monitor.db).
# Stdout from stress_test.py calls is also tee'd to ./suite/<TEST-ID>.log.

set -euo pipefail

source ./.env

MONITOR_URL="http://ctf-landing.lan.xstf.pt:33133"
CTFD_URL="http://ctf-landing.lan.xstf.pt"
# SSH_TARGET: the runner — used for docker exec (flag retrieval) and docker ps (container checks).
# Containers run on the runner, not on ctf-landing.
SSH_TARGET="root@remote-instances.lan.xstf.pt"
# MONITOR_DB_LOCAL: local path to monitor.db on this machine (ctf-landing hosts the monitor).
# Exported via cp, not scp, since the gamut runs on the same machine.
MONITOR_DB_LOCAL="${MONITOR_DB_LOCAL:-/home/root/CTFd/remote-monitor/data/monitor.db}"

CH='Short Circuit OP,NoteTaker 1,NoteTaker 2,Speed Racer,cetified-bbs,legacy-bbs,ritica,Noodle2526,Sigma Notes,notebook,Vault volt'

mkdir -p suite

# ---------------------------------------------------------------------------
# Part A — Monitor-direct: submission path
# ---------------------------------------------------------------------------

echo "=== A1: Submission concurrency sweep ==="
for c in 1 2 4 8 16 32 64 128 256; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" --submit-only \
    --challenges stress-a,stress-b,stress-c --teams 200 \
    --submit-concurrency $c --submit-duration 60 \
    --run-dir suite/A1-conc$c
done

sleep 60

echo "=== A2: Submission vs team-count ==="
for t in 50 200 500 1000 2000; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" --submit-only \
    --challenges "$CH" --teams $t --submit-concurrency 32 --submit-duration 60 \
    --run-dir suite/A2-teams$t
done

sleep 60

echo "=== A3: Sustained soak ==="
for d in 60 300 900; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" --submit-only \
    --challenges "$CH" --teams 500 --submit-concurrency 32 --submit-duration $d \
    --run-dir suite/A3-dur$d
done

sleep 60

echo "=== A4: Sharing-detection accuracy sweep ==="
for s in 0.0 0.25 0.5 0.75 1.0; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" \
    --challenges "$CH" --teams 8 --provision-concurrency 8 --poll-timeout 180 \
    --submit-concurrency 32 --submit-duration 60 --correct-chance 0.2 --sharing-chance $s \
    --run-dir suite/A4-share$s --cleanup
  # results.json → attempt.sharing_detected == attempt.sharing_attempted; checked automatically above
done

sleep 60

echo "=== A5: Correct-chance sweep ==="
for k in 0.0 0.5 1.0; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" --submit-only \
    --challenges "$CH" --teams 200 --submit-concurrency 32 --submit-duration 60 \
    --correct-chance $k --sharing-chance 0.0 --run-dir suite/A5-correct$k
done

sleep 60

# ---------------------------------------------------------------------------
# Part B — Monitor-direct: provisioning path
# ---------------------------------------------------------------------------

echo "=== B1: Provision-request throughput sweep (NORMAL) ==="
for c in 8 16 32 50 100; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" --provision-no-wait --no-submit \
    --challenges "$CH" --teams 500 --provision-concurrency $c \
    --run-dir suite/B1-conc$c --cleanup
done

sleep 60

echo "=== B2: Time-to-running vs team count ==="
for t in 1 2 5 10 20 40; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" \
    --challenges "$CH" --teams $t --provision-concurrency 16 --poll-timeout 180 \
    --no-submit --run-dir suite/B2-teams$t --cleanup
done

sleep 60

echo "=== B3: Per-challenge provisioning latency ==="
# All challenges run; replace with one per backend (docker/compose/lxc) to compare backends.
for ch in "Short Circuit OP" "NoteTaker 1" "NoteTaker 2" "Speed Racer" "cetified-bbs" "legacy-bbs" "ritica" "Noodle2526" "Sigma Notes" "notebook" "Vault volt"; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" \
    --challenges "$ch" --teams 10 --provision-concurrency 8 --poll-timeout 180 \
    --no-submit --run-dir "suite/B3-$ch" --cleanup
done

sleep 60

# ---------------------------------------------------------------------------
# Part C — Full stack: CTFd + plugin + monitor
# ---------------------------------------------------------------------------

echo "=== C1: End-to-end scale ramp ==="
for u in 5 10 20 30; do
  python stress_test.py \
    --ctfd-url "$CTFD_URL" --admin-key "$CTFD_TOKEN" \
    --monitor-url "$MONITOR_URL" --monitor-token "$MONITOR_TOKEN" \
    --ssh-target "$SSH_TARGET" --users $u --workers 8 \
    --correct-chance 0.3 --sharing-chance 0.0 --cleanup --provision-stagger 2 \
    --auto-start --force-create --run-dir "suite/C1-users$u" \
    | tee suite/C1-users$u.log
  cp "$MONITOR_DB_LOCAL" "suite/C1-users$u/monitor.db" \
    && echo "[C1] monitor.db → suite/C1-users$u/monitor.db" \
    || echo "[C1] WARN: monitor.db copy failed"
done

sleep 60

echo "=== C2: End-to-end flag sharing ==="
python stress_test.py \
  --ctfd-url "$CTFD_URL" --admin-key "$CTFD_TOKEN" \
  --monitor-url "$MONITOR_URL" --monitor-token "$MONITOR_TOKEN" \
  --ssh-target "$SSH_TARGET" --users 10 --workers 6 \
  --correct-chance 0.4 --sharing-chance 0.5 --cleanup --provision-stagger 2 \
  --auto-start --force-create --run-dir suite/C2-sharing \
  | tee suite/C2-sharing.log
cp "$MONITOR_DB_LOCAL" suite/C2-sharing/monitor.db \
  && echo "[C2] monitor.db → suite/C2-sharing/monitor.db" \
  || echo "[C2] WARN: monitor.db copy failed"
# inspect flag_attempts.is_flag_sharing in the exported DB

sleep 60

echo "=== C3: Provisioning storm / idempotency ==="
python stress_test.py \
  --ctfd-url "$CTFD_URL" --admin-key "$CTFD_TOKEN" \
  --monitor-url "$MONITOR_URL" --monitor-token "$MONITOR_TOKEN" \
  --ssh-target "$SSH_TARGET" --users 20 --workers 16 \
  --correct-chance 0.0 --sharing-chance 0.0 --cleanup --provision-stagger 0 \
  --auto-start --force-create --run-dir suite/C3-storm \
  | tee suite/C3-storm.log

sleep 60

echo "=== C4: Lifecycle — expiry + cleanup consistency ==="
python stress_test.py \
  --ctfd-url "$CTFD_URL" --admin-key "$CTFD_TOKEN" \
  --monitor-url "$MONITOR_URL" --monitor-token "$MONITOR_TOKEN" \
  --ssh-target "$SSH_TARGET" --users 5 --workers 5 \
  --correct-chance 0.0 --sharing-chance 0.0 --provision-stagger 2 \
  --auto-start --force-create --run-dir suite/C4-lifecycle \
  | tee suite/C4-lifecycle.log
cp "$MONITOR_DB_LOCAL" suite/C4-lifecycle/monitor.db \
  && echo "[C4] monitor.db (run-time) → suite/C4-lifecycle/monitor.db" \
  || echo "[C4] WARN: monitor.db copy failed"

# Wait past timeout_minutes for instances to expire naturally.
# MANUAL: adjust sleep to match challenge timeout_minutes (default: 600s = 10 min).
echo "[C4] Waiting 600s for instance expiry (adjust to your challenge timeout_minutes)..."
sleep 600

echo "[C4] Container count after expiry (expect 0):"
ssh "$SSH_TARGET" 'docker ps --format "{{.Names}}" | grep ctf- | wc -l' \
  || echo "[C4] WARN: SSH to runner failed — cannot verify container count"
cp "$MONITOR_DB_LOCAL" suite/C4-lifecycle/monitor-postexpiry.db \
  && echo "[C4] post-expiry monitor.db → suite/C4-lifecycle/monitor-postexpiry.db" \
  || echo "[C4] WARN: post-expiry db copy failed"

sleep 60

# ---------------------------------------------------------------------------
# Part D — Robustness & integrity
# ---------------------------------------------------------------------------

echo "=== D1: Error handling ==="
python monitor_stress.py --monitor-token WRONG --submit-only --challenges stress-a --teams 1 \
  --run-dir suite/D1-badtoken || true

python monitor_stress.py --monitor-token "$MONITOR_TOKEN" --challenges "does-not-exist" \
  --teams 2 --no-submit --poll-timeout 10 --run-dir suite/D1-unregistered || true

sleep 60

echo "=== D4: Long-run integrity soak ==="
python monitor_stress.py --monitor-token "$MONITOR_TOKEN" --challenges "$CH" \
  --teams 20 --provision-concurrency 8 --poll-timeout 180 \
  --submit-concurrency 32 --submit-duration 600 --correct-chance 0.2 --sharing-chance 0.3 \
  --run-dir suite/D4-soak --cleanup

echo "[D4] Container count after cleanup (expect ~0):"
ssh "$SSH_TARGET" 'docker ps -a --format "{{.Names}}" | grep ctf- | wc -l' \
  || echo "[D4] WARN: SSH to runner failed — cannot verify container count"
cp "$MONITOR_DB_LOCAL" suite/D4-soak/monitor.db \
  && echo "[D4] monitor.db → suite/D4-soak/monitor.db" \
  || echo "[D4] WARN: db copy failed"

echo ""
echo "=== Gamut complete. Artifacts in ./suite/ ==="
echo "Zip and share: zip -r suite-$(date +%Y%m%d).zip suite/"
