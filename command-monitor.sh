#!/usr/bin/env bash
# Heavy-duty stress test against the remote-monitor directly.
# Produces logs (monitor_stress.log) and metrics (monitor_stress_*.csv + results JSON).
#
# Fill in MONITOR_TOKEN below (the monitor's admin token, NOT the CTFd token).
# The CTFd URL/token defaults inside monitor_stress.py already point at the testbed
# (http://ctf-landing.lan.xstf.pt); they are only consulted with --challenge-source ctfd.
#
# WARNING: provisioning starts REAL containers — teams x challenges of them. Each
# instance consumes RAM, a host port, and (for compose challenges) a Docker network;
# the default Docker network pool is ~31 subnets. Start small and RAMP UP:
#   ./command-monitor.sh --teams 5      # then 10, 20, ... watching prov p95 climb
# Find the team count where provisioning latency departs from baseline — that is the
# number to report. To tear down after an interrupted run:
#   MONITOR_TOKEN=... ~/.venv/bin/python monitor_stress.py \
#       --monitor-token "$MONITOR_TOKEN" --challenges "A","B" --cleanup-only

set -euo pipefail

MONITOR_URL="http://ctf-landing.lan.xstf.pt:33133"
MONITOR_TOKEN="${MONITOR_TOKEN:-REPLACE_WITH_MONITOR_TOKEN}"

python monitor_stress.py \
    --monitor-url "$MONITOR_URL" \
    --monitor-token "$MONITOR_TOKEN" \
    --challenge-source monitor \
    --teams 1000 \
    --provision-concurrency 50 \
    --poll-timeout 120 \
    --submit-concurrency 64 \
    --submit-duration 60 \
    --correct-chance 0.2 \
    --sharing-chance 0.2 \
    --cleanup \
    "$@"   # forward extra flags, e.g. --challenges "A","B" or --teams 50
# Artifacts land in logs/stress-test-<timestamp>/ (log, CSVs, results.json).
