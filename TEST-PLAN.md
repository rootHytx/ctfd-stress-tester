# NervCTF evaluation suite — test gamut

A wide battery of tests to characterise the remote-monitor and the full CTFd +
monitor real-world path. Run as many as you can; breadth is the goal. Each test
says what it proves and which research question (RQ1–RQ6) it supports.

## Prerequisites

- **Monitor token exported:** `export MONITOR_TOKEN='<monitor admin token>'`
- **NORMAL binary deployed:** the monitor on the testbed must be running the build
  with `PRAGMA synchronous=NORMAL` (`dist/remote-monitor-linux-x86_64-static`),
  otherwise the post-fix numbers won't reflect the change.
- **Full-stack tests also need a VALID CTFd admin API token** (`export ADMIN_KEY='ctfd_…'`).
  The earlier token returned `302 → /login`; get a working one from CTFd → Settings →
  Access Tokens (admin account). Verify: `curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Token $ADMIN_KEY" http://ctf-landing.xstf.lan/api/v1/challenges` must print `200`.
- **Run from the `ctfd-stress-tester/` directory** (not from inside `logs/`).
- **Provisioning tests start real containers** — ramp up, and run a cleanup between
  heavy tests: `python monitor_stress.py --monitor-token "$MONITOR_TOKEN" --challenges "<list>" --cleanup-only`

## Output convention (so results are analysable)

Put everything under one folder, e.g. `suite-2026xxxx/`.
- **Monitor-direct tests:** pass `--run-dir suite-2026xxxx/<TEST-ID>` so each test's
  log, CSVs, and `results.json` are self-labelled.
- **Full-stack tests:** `… | tee suite-2026xxxx/<TEST-ID>.log`, and **also export the
  monitor's SQLite DB afterwards** (it holds the real instances/flag_attempts/team_flags):
  `scp root@ctf-landing.xstf.lan:<ctfd_path>/remote-monitor/data/monitor.db suite-2026xxxx/<TEST-ID>-monitor.db`
- Zip the whole folder and hand it over; I'll consolidate and populate the thesis.

`CH="Short Circuit OP","NoteTaker 1","NoteTaker 2","Speed Racer",cetified-bbs,legacy-bbs,ritica,Noodle2526,"Sigma Notes",notebook,"Vault volt"`  ← reuse as `--challenges $CH`.

---

## Part A — Monitor-direct: submission path (RQ6)

Isolates the monitor's flag-attempt hot path. No CTFd, no containers.

**A1 — Submission concurrency sweep (the headline curve).**
Proves the throughput ceiling and Little's-Law latency growth under NORMAL.
```sh
for c in 1 2 4 8 16 32 64 128 256; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" --submit-only \
    --challenges stress-a,stress-b,stress-c --teams 200 \
    --submit-concurrency $c --submit-duration 60 \
    --run-dir suite/A1-conc$c
done
```

**A2 — Submission vs team-count (does the flag-ownership lookup scale?).**
Larger `team_flags` table; tests the index. Fixed concurrency.
```sh
for t in 50 200 500 1000 2000; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" --submit-only \
    --challenges $CH --teams $t --submit-concurrency 32 --submit-duration 60 \
    --run-dir suite/A2-teams$t
done
```

**A3 — Sustained soak (stability + WAL checkpoint behaviour over time).**
Throughput should stay flat; watch for drift at checkpoints.
```sh
for d in 60 300 900; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" --submit-only \
    --challenges $CH --teams 500 --submit-concurrency 32 --submit-duration $d \
    --run-dir suite/A3-dur$d
done
```

**A4 — Sharing-detection accuracy + cost (RQ4 under load).**
Full run so real per-team flags exist, then vary how often a foreign flag is submitted.
Provisions a FEW teams so flags exist; keep teams low to avoid container blowup.
```sh
for s in 0.0 0.25 0.5 0.75 1.0; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" \
    --challenges $CH --teams 8 --provision-concurrency 8 --poll-timeout 180 \
    --submit-concurrency 32 --submit-duration 60 --correct-chance 0.2 --sharing-chance $s \
    --run-dir suite/A4-share$s --cleanup
done
```
Check `results.json` → `attempt.sharing_detected == sharing_attempted` at every level.

**A5 — Correct-chance sweep (solve vs incorrect path).**
```sh
for k in 0.0 0.5 1.0; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" --submit-only \
    --challenges $CH --teams 200 --submit-concurrency 32 --submit-duration 60 \
    --correct-chance $k --sharing-chance 0.0 --run-dir suite/A5-correct$k
done
```

---

## Part B — Monitor-direct: provisioning path (RQ3)

**B1 — Provision-request throughput sweep (NORMAL; compare to old FULL ~12/s).**
Request acceptance only; does not wait for containers. Run `--cleanup-only` afterwards.
```sh
for c in 8 16 32 50 100; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" --provision-no-wait --no-submit \
    --challenges $CH --teams 500 --provision-concurrency $c \
    --run-dir suite/B1-conc$c --cleanup
done
```

**B2 — Time-to-running vs team count (the runner-capacity knee).**
Full wait mode; find where `not_running_in_time` becomes non-zero. Small steps.
```sh
for t in 1 2 5 10 20 40; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" \
    --challenges $CH --teams $t --provision-concurrency 16 --poll-timeout 180 \
    --no-submit --run-dir suite/B2-teams$t --cleanup
done
```

**B3 — Per-backend provisioning latency (Docker vs Compose vs LXC).**
Pick one challenge of each backend (you know which is which). One example per backend:
```sh
# replace names with one docker-, one compose-, one lxc-backed challenge
for ch in "notebook" "Sigma Notes" "<an-lxc-challenge>"; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" \
    --challenges "$ch" --teams 10 --provision-concurrency 8 --poll-timeout 180 \
    --no-submit --run-dir "suite/B3-$ch" --cleanup
done
```

---

## Part C — Full stack: CTFd + plugin + monitor (RQ1, RQ4, RQ6 — the real-world path)

Uses `stress_test.py`, which logs in real CTFd users, requests instances through the
CTFd plugin, retrieves flags over SSH, and submits through CTFd. **It is interactive**
(prompts "Press Enter to release workers") — press Enter once all users have provisioned.
After each test, export the monitor DB (see output convention).

**C1 — End-to-end scale ramp.** Full pipeline correctness + latency as users grow.
```sh
for u in 5 10 20 30; do
  python stress_test.py --ctfd-url http://ctf-landing.xstf.lan --admin-key "$ADMIN_KEY" \
    --monitor-url http://ctf-landing.xstf.lan:33133 --monitor-token "$MONITOR_TOKEN" \
    --ssh-target root@ctf-landing.xstf.lan --users $u --workers 8 \
    --correct-chance 0.3 --sharing-chance 0.0 --cleanup --provision-stagger 2 \
    | tee suite/C1-users$u.log
  # then: scp the monitor.db to suite/C1-users$u-monitor.db
done
```

**C2 — End-to-end flag sharing (RQ4 through the real plugin path).**
```sh
python stress_test.py --ctfd-url http://ctf-landing.xstf.lan --admin-key "$ADMIN_KEY" \
  --monitor-url http://ctf-landing.xstf.lan:33133 --monitor-token "$MONITOR_TOKEN" \
  --ssh-target root@ctf-landing.xstf.lan --users 10 --workers 6 \
  --correct-chance 0.4 --sharing-chance 0.5 --cleanup --provision-stagger 2 \
  | tee suite/C2-sharing.log
# export monitor.db → suite/C2-sharing-monitor.db (inspect flag_attempts.is_flag_sharing)
```

**C3 — Provisioning storm / idempotency.** Many users provision at once (low stagger);
confirms the plugin→monitor 409 / existing-instance handling and the semaphore hold up.
```sh
python stress_test.py --ctfd-url http://ctf-landing.xstf.lan --admin-key "$ADMIN_KEY" \
  --monitor-url http://ctf-landing.xstf.lan:33133 --monitor-token "$MONITOR_TOKEN" \
  --ssh-target root@ctf-landing.xstf.lan --users 20 --workers 16 \
  --correct-chance 0.0 --sharing-chance 0.0 --cleanup --provision-stagger 0 \
  | tee suite/C3-storm.log
```

**C4 — Lifecycle: expiry + cleanup consistency.** Provision a handful, then leave them
to expire (challenges' `timeout_minutes`); afterwards confirm containers are gone and
CTFd `flags` rows for random-flag challenges were deleted.
```sh
python stress_test.py … --users 5 --provision-stagger 2 --correct-chance 0.0 | tee suite/C4-lifecycle.log
# wait past timeout_minutes, then capture:
ssh root@ctf-landing.xstf.lan 'docker ps --format "{{.Names}}" | grep ctf- | wc -l'  # expect 0
# export monitor.db → suite/C4-lifecycle-monitor.db (instances should be gone/expired)
```

---

## Part D — Robustness & integrity

**D1 — Error handling (status codes).** Confirms clean failure modes.
```sh
# bad token → preflight 401
python monitor_stress.py --monitor-token WRONG --submit-only --challenges stress-a --teams 1 \
  --run-dir suite/D1-badtoken || true
# unregistered challenge → 404 per request
python monitor_stress.py --monitor-token "$MONITOR_TOKEN" --challenges "does-not-exist" \
  --teams 2 --no-submit --poll-timeout 10 --run-dir suite/D1-unregistered || true
```

**D2 — Crash recovery (validates the crash-safe provision ordering).** Manual:
start a `--no-submit` provisioning run, and midway **restart the monitor container**
(`docker compose restart remote-monitor` on the host). Afterwards export monitor.db and
run a cleanup; confirm no orphaned `flags` rows remain in CTFd and no stuck `provisioning`
instances. Capture the run log + monitor.db → `suite/D2-*`.

**D3 — Durability A/B (optional, needs a FULL rebuild).** The `synchronous=FULL` baseline
is already captured (earlier `logs/`). Only redo if you want a fresh side-by-side; otherwise
I'll use the existing FULL sweep against the new NORMAL A1 sweep.

**D4 — Long-run integrity soak.** A mixed provision+submit run at moderate load for
10–15 min, then check for leaks:
```sh
python monitor_stress.py --monitor-token "$MONITOR_TOKEN" --challenges $CH \
  --teams 20 --provision-concurrency 8 --poll-timeout 180 \
  --submit-concurrency 32 --submit-duration 600 --correct-chance 0.2 --sharing-chance 0.3 \
  --run-dir suite/D4-soak --cleanup
ssh root@ctf-landing.xstf.lan 'docker ps -a --format "{{.Names}}" | grep ctf- | wc -l'  # after cleanup, expect ~0
# export monitor.db → suite/D4-soak-monitor.db
```

---

## Coverage summary

| Dimension varied | Tests |
|---|---|
| Submission concurrency | A1 |
| Dataset size (team count) | A2, B2 |
| Duration / soak | A3, D4 |
| Sharing rate (integrity) | A4, C2 |
| Correct/solve rate | A5 |
| Provision request rate | B1 |
| Runner capacity knee | B2 |
| Backend (docker/compose/lxc) | B3 |
| Full real-world pipeline | C1–C4 |
| Idempotency / storm | C3 |
| Lifecycle / expiry | C4 |
| Error/failure modes | D1 |
| Crash recovery | D2 |
| Durability A/B | A1 vs old FULL, D3 |
| Leak/integrity over time | D4 |

## Notes / known tooling gaps
- `stress_test.py` is interactive (press Enter to release). Tell me if you want a
  `--auto-start` flag so the full-stack tests can run unattended in a loop.
- The harness has no dedicated **renew/stop load** generator; renewal is exercised only
  manually. Say the word and I'll add a `--renew-chance` / lifecycle mode.
- For full-stack tests the richest data is the monitor's `monitor.db` — always export it.
