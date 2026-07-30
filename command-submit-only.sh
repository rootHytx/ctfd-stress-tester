#!/usr/bin/env bash
# Benchmark the remote-monitor's flag-attempt HOT PATH only.
# Needs NO deployed challenges and provisions NO containers: it measures the
# /api/v1/plugin/attempt endpoint (flag-ownership lookup + attempt insert) under
# concurrency, which is the most performance-critical monitor path.
#
# Set MONITOR_TOKEN to the monitor's admin token before running.

set -euo pipefail

MONITOR_URL="http://ctf-landing.lan.xstf.pt:33133"
MONITOR_TOKEN="${MONITOR_TOKEN:-REPLACE_WITH_MONITOR_TOKEN}"

python monitor_stress.py \
    --monitor-url "$MONITOR_URL" \
    --monitor-token "$MONITOR_TOKEN" \
    --submit-only \
    --challenges stress-a,stress-b,stress-c \
    --teams 200 \
    --submit-concurrency 64 \
    --submit-duration 60 \
    "$@"   # forward extra flags, e.g. --teams 500 or --submit-duration 120
# Artifacts land in logs/stress-test-<timestamp>/ (log, CSVs, results.json).
