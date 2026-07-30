#!/usr/bin/env python3
"""
NervCTF remote-monitor heavy-duty stress tester.

Unlike `stress_test.py`, which drives load through CTFd's HTTP API (login, CSRF,
/containers/request, /challenges/attempt) and therefore exercises CTFd + plugin +
monitor together, this harness targets the remote-monitor *directly* via its
authenticated `/api/v1/plugin/*` endpoints. It synthesises arbitrary team and
user identifiers (the monitor trusts the team_id supplied by the plugin), so it
can drive far more teams than would be practical to create in CTFd, and it
isolates the monitor as the component under measurement.

It runs in two phases and records latency and throughput for each:

  Phase 1 — Provision: for every (team, challenge) pair, POST /plugin/request and
            poll /plugin/info until the instance is 'running'. Each pair's flag is
            read back from the monitor (no SSH needed).
  Phase 2 — Submit: fire concurrent flag submissions at /plugin/attempt. Each
            submission is, by configurable probability, the team's own correct
            flag, another team's flag (exercising flag-sharing detection), or
            random garbage.

LOGS AND METRICS produced:
  * <log-file>                      timestamped event log (phase transitions,
                                    errors, periodic progress) — also echoed to console
  * <prefix>_provision.csv          one row per provision: iso_ts, latency_ms, ok
  * <prefix>_attempt.csv            one row per submission: iso_ts, latency_ms, ok, sharing
  * <prefix>_timeseries.csv         per-second: t_s, phase, prov_inflight, att_inflight,
                                    prov_done, att_done, att_per_s
  * <output>.json                   machine-readable run summary (latency percentiles,
                                    throughput, peak concurrency, sharing counts)

The harness is fully non-interactive for repeatable benchmark runs.

Requirements: pip install requests

Example:
  python3 monitor_stress.py \\
      --monitor-url http://ctf-landing.lan.xstf.pt:33133 \\
      --monitor-token <monitor token> \\
      --teams 100 --provision-concurrency 16 \\
      --submit-concurrency 64 --submit-duration 60 \\
      --correct-chance 0.2 --sharing-chance 0.2 --cleanup
"""

import argparse
import csv
import json
import logging
import os
import random
import statistics
import string
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional

import requests


# Testbed defaults (override on the command line).
DEFAULT_CTFD_URL = "http://ctf-landing.lan.xstf.pt"
DEFAULT_CTFD_TOKEN = os.getenv("CTFD_TOKEN", "")
DEFAULT_MONITOR_URL = "http://ctf-landing.lan.xstf.pt:33133"

log = logging.getLogger("monitor_stress")


def _iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# ---------------------------------------------------------------------------
# Latency / concurrency instrumentation
# ---------------------------------------------------------------------------

class Metric:
    """Thread-safe collector of latency samples. Each sample is (wall_ts, dt_s, ok, extra)."""

    def __init__(self, name: str):
        self.name = name
        self._lock = threading.Lock()
        self.rows: List[tuple] = []   # (iso_ts, dt_s_or_None, ok_bool, extra)
        self.done = 0
        self.errors = 0

    def record(self, dt: float, extra: Optional[bool] = None):
        with self._lock:
            self.rows.append((_iso(), dt, True, extra))
            self.done += 1

    def record_error(self):
        with self._lock:
            self.rows.append((_iso(), None, False, None))
            self.errors += 1

    def snapshot_done(self) -> int:
        with self._lock:
            return self.done

    def write_csv(self, path: str, extra_header: Optional[str] = None):
        with self._lock:
            rows = list(self.rows)
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            header = ["iso_ts", "latency_ms", "ok"]
            if extra_header:
                header.append(extra_header)
            w.writerow(header)
            for ts, dt, ok, extra in rows:
                row = [ts, round(dt * 1000, 3) if dt is not None else "", int(ok)]
                if extra_header:
                    row.append("" if extra is None else int(bool(extra)))
                w.writerow(row)

    def summary(self, wall_seconds: float) -> dict:
        with self._lock:
            s = sorted(dt for _, dt, ok, _ in self.rows if ok and dt is not None)
            errs = self.errors
        n = len(s)
        if n == 0:
            return {"name": self.name, "count": 0, "errors": errs, "throughput_per_s": 0.0}

        def pct(p: float) -> float:
            if n == 1:
                return s[0]
            return s[min(n - 1, int(round((p / 100.0) * (n - 1))))]

        return {
            "name": self.name,
            "count": n,
            "errors": errs,
            "mean_ms": round(statistics.fmean(s) * 1000, 2),
            "p50_ms": round(pct(50) * 1000, 2),
            "p95_ms": round(pct(95) * 1000, 2),
            "p99_ms": round(pct(99) * 1000, 2),
            "max_ms": round(s[-1] * 1000, 2),
            "throughput_per_s": round(n / wall_seconds, 2) if wall_seconds > 0 else 0.0,
        }


class Concurrency:
    """Tracks in-flight operations and the peak observed."""

    def __init__(self):
        self._lock = threading.Lock()
        self.current = 0
        self.peak = 0

    def __enter__(self):
        with self._lock:
            self.current += 1
            self.peak = max(self.peak, self.current)
        return self

    def __exit__(self, *exc):
        with self._lock:
            self.current -= 1

    def inflight(self) -> int:
        with self._lock:
            return self.current


class TimeSeries:
    """Background sampler: once per second, log in-flight concurrency and throughput."""

    def __init__(self, path: str, prov: Metric, att: Metric,
                 prov_conc: Concurrency, att_conc: Concurrency):
        self.path = path
        self.prov, self.att = prov, att
        self.prov_conc, self.att_conc = prov_conc, att_conc
        self.phase = "idle"
        self._stop = threading.Event()
        self._rows: List[list] = []
        self._t = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._t.start()

    def set_phase(self, phase: str):
        self.phase = phase

    def _run(self):
        t0 = time.perf_counter()
        last_att = 0
        while not self._stop.wait(1.0):
            att_done = self.att.snapshot_done()
            row = [round(time.perf_counter() - t0, 1), self.phase,
                   self.prov_conc.inflight(), self.att_conc.inflight(),
                   self.prov.snapshot_done(), att_done, att_done - last_att]
            last_att = att_done
            self._rows.append(row)
            log.info("ts phase=%s prov_inflight=%d att_inflight=%d prov_done=%d att_done=%d att_per_s=%d",
                     *row[1:])

    def stop_and_write(self):
        self._stop.set()
        self._t.join(timeout=3)
        with open(self.path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["t_s", "phase", "prov_inflight", "att_inflight",
                        "prov_done", "att_done", "att_per_s"])
            w.writerows(self._rows)


@dataclass
class Pair:
    team_id: int
    user_id: int
    challenge: str
    flag: Optional[str] = None
    provisioned: bool = False


# ---------------------------------------------------------------------------
# Monitor client
# ---------------------------------------------------------------------------

class Monitor:
    def __init__(self, base_url: str, token: str, timeout: int = 120, pool: int = 256):
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Token {token}",
                               "Content-Type": "application/json"})
        # Size the connection pool to the worst-case concurrency so high worker
        # counts don't churn connections (which would skew latency measurements).
        adapter = requests.adapters.HTTPAdapter(pool_connections=32, pool_maxsize=pool)
        self.s.mount("http://", adapter)
        self.s.mount("https://", adapter)

    def preflight(self) -> tuple:
        """Validate reachability and the token before driving load. Returns (ok, detail)."""
        try:
            r = self.s.get(f"{self.base}/api/v1/instance/list", timeout=15)
        except requests.RequestException as e:
            return False, f"monitor unreachable at {self.base}: {e}"
        if r.status_code == 401:
            return False, ("monitor token rejected (HTTP 401). Set MONITOR_TOKEN to the "
                           "monitor's admin token (the value the monitor was started with: "
                           "MONITOR_TOKEN in its compose/.env, or monitor_token in .nervctf.yml).")
        if r.status_code >= 400:
            return False, f"monitor returned HTTP {r.status_code} for /instance/list"
        return True, "ok"

    def list_challenges(self) -> List[str]:
        r = self.s.get(f"{self.base}/api/v1/instance/list", timeout=30)
        d = _json(r)
        if "_error" in d:
            raise RuntimeError(
                f"monitor /instance/list returned {d['_error']} "
                f"(check --monitor-url and --monitor-token)")
        return [c["challenge_name"] for c in d.get("configs", [])]

    def request_instance(self, challenge: str, team_id: int, user_id: int) -> dict:
        return _json(self.s.post(f"{self.base}/api/v1/plugin/request",
                     json={"challenge_name": challenge, "team_id": team_id,
                           "user_id": user_id}, timeout=self.timeout))

    def info(self, challenge: str, team_id: int) -> dict:
        return _json(self.s.get(f"{self.base}/api/v1/plugin/info",
                     params={"challenge_name": challenge, "team_id": team_id}, timeout=30))

    def attempt(self, challenge: str, team_id: int, user_id: int,
                submitted_flag: str, is_correct: bool) -> dict:
        return _json(self.s.post(f"{self.base}/api/v1/plugin/attempt",
                     json={"challenge_name": challenge, "team_id": team_id,
                           "user_id": user_id, "submitted_flag": submitted_flag,
                           "is_correct": is_correct}, timeout=30))

    def stop_all(self, challenge: str) -> dict:
        return _json(self.s.delete(f"{self.base}/api/v1/plugin/stop_all",
                     json={"challenge_name": challenge}, timeout=120))


def list_challenges_via_ctfd(ctfd_url: str, ctfd_token: str) -> List[str]:
    # CTFd only processes the Authorization token when request.is_json (checks Content-Type,
    # not Accept), so GET requests also need Content-Type: application/json.
    r = requests.get(f"{ctfd_url.rstrip('/')}/api/v1/challenges",
                     headers={"Authorization": f"Token {ctfd_token}",
                              "Content-Type": "application/json"},
                     timeout=30, allow_redirects=False)
    if r.status_code in (301, 302, 303, 307, 308):
        raise RuntimeError(
            f"CTFd /api/v1/challenges redirected (HTTP {r.status_code} -> "
            f"{r.headers.get('Location')!r}); the admin token was likely not accepted")
    if not r.text.strip():
        raise RuntimeError(
            f"CTFd /api/v1/challenges returned an empty body (HTTP {r.status_code}). "
            "Ensure CTFd setup is complete and the admin token is valid.")
    try:
        data = r.json().get("data", [])
    except ValueError:
        raise RuntimeError(
            f"CTFd /api/v1/challenges returned non-JSON (HTTP {r.status_code}): "
            f"{r.text[:160]!r}. The token may be invalid or the URL may be wrong.")
    return [c["name"] for c in data if c.get("type") == "instance"]


def _json(r: requests.Response) -> dict:
    status = r.status_code
    if not r.text.strip():
        return {"_error": f"empty (HTTP {status})", "_status": status}
    try:
        d = r.json()
    except Exception:
        return {"_error": f"non-JSON (HTTP {status}): {r.text[:120]!r}", "_status": status}
    d["_status"] = status
    # Surface any non-2xx (e.g. 401 Unauthorized, 404 Challenge not registered) as an
    # error so every caller detects it uniformly — a 401 JSON body otherwise parses
    # cleanly and would be mistaken for a valid-but-empty response.
    if status >= 400:
        d["_error"] = f"HTTP {status}: {d.get('error', d)}"
    return d


def _rand_flag() -> str:
    return "CTF{" + "".join(random.choices(string.ascii_lowercase + string.digits, k=24)) + "}"


# ---------------------------------------------------------------------------
# Phase 1 — provisioning
# ---------------------------------------------------------------------------

def provision_pair(mon: Monitor, pair: Pair, prov: Metric, ready: Metric,
                   conc: Concurrency, poll_timeout: float, no_wait: bool) -> Pair:
    """Provision one (team, challenge). Two distinct metrics are recorded:

      prov  — request-acceptance latency: how long /plugin/request takes to accept
              the request. This is a pure MONITOR metric, independent of container
              build time, and scales with the monitor's request handling.
      ready — time-to-running: how long until the instance is actually up. This is
              bounded by the runner and the monitor's provisioning semaphore, so it
              saturates far earlier than the request path.

    With no_wait, only `prov` is measured (the slot is released immediately, so the
    monitor's request throughput can be pushed without waiting on containers).
    """
    try:
        t0 = time.perf_counter()
        with conc:
            res = mon.request_instance(pair.challenge, pair.team_id, pair.user_id)
            req_dt = time.perf_counter() - t0
            if "_error" in res:
                prov.record_error()
                log.warning("provision t%d/%s: %s", pair.team_id, pair.challenge, res["_error"])
                return pair
            prov.record(req_dt)
            flag = res.get("flag")
            if flag:                          # already running on first response
                pair.flag, pair.provisioned = flag, True
                ready.record(req_dt)
                return pair
            if no_wait:                       # request-throughput mode: don't wait
                return pair
            deadline = time.perf_counter() + poll_timeout
            while time.perf_counter() < deadline:
                time.sleep(0.5)
                info = mon.info(pair.challenge, pair.team_id)
                if info.get("status") == "running":
                    pair.flag, pair.provisioned = info.get("flag"), True
                    ready.record(time.perf_counter() - t0)
                    return pair
            ready.record_error()              # accepted but not running within timeout
            log.warning("provision t%d/%s: not running within %.0fs",
                        pair.team_id, pair.challenge, poll_timeout)
    except Exception as e:
        prov.record_error()
        log.warning("provision t%d/%s: exception %s", pair.team_id, pair.challenge, e)
    return pair


# ---------------------------------------------------------------------------
# Phase 2 — submissions
# ---------------------------------------------------------------------------

class SharingCounter:
    def __init__(self):
        self._lock = threading.Lock()
        self.detected = 0
        self.attempted = 0

    def add(self, attempted: bool, detected: bool):
        with self._lock:
            self.attempted += int(attempted)
            self.detected += int(detected)


def submit_once(mon: Monitor, pairs_by_chall: Dict[str, List[Pair]], pair: Pair,
                att: Metric, conc: Concurrency, sharing: SharingCounter,
                correct_chance: float, sharing_chance: float):
    roll = random.random()
    is_correct = False
    sharing_attempt = False
    if roll < correct_chance and pair.flag:
        submission, is_correct = pair.flag, True
    elif roll < correct_chance + sharing_chance:
        others = [p.flag for p in pairs_by_chall.get(pair.challenge, [])
                  if p.team_id != pair.team_id and p.flag]
        if others:
            submission, sharing_attempt = random.choice(others), True
        else:
            submission = _rand_flag()
    else:
        submission = _rand_flag()

    t0 = time.perf_counter()
    try:
        with conc:
            res = mon.attempt(pair.challenge, pair.team_id, pair.user_id, submission, is_correct)
        if "_error" in res:
            att.record_error()
            return
        detected = bool(res.get("is_flag_sharing"))
        att.record(time.perf_counter() - t0, extra=detected)
        sharing.add(sharing_attempt, detected)
    except Exception:
        att.record_error()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(
        description="NervCTF remote-monitor heavy-duty stress tester",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("--monitor-url", default=DEFAULT_MONITOR_URL)
    ap.add_argument("--monitor-token", required=True)
    ap.add_argument("--ctfd-url", default=DEFAULT_CTFD_URL,
                    help="CTFd base URL (only used when --challenge-source ctfd)")
    ap.add_argument("--ctfd-token", default=DEFAULT_CTFD_TOKEN,
                    help="CTFd admin token (only used when --challenge-source ctfd)")
    ap.add_argument("--challenge-source", choices=["monitor", "ctfd"], default="monitor",
                    help="Where to fetch the instance-challenge list from")
    ap.add_argument("--challenges", default="",
                    help="Comma-separated challenge names; overrides --challenge-source")
    ap.add_argument("--teams", type=int, default=50)
    ap.add_argument("--team-base", type=int, default=900000,
                    help="Starting synthetic team_id (high, to avoid clashing with real teams)")
    ap.add_argument("--provision-concurrency", type=int, default=16)
    ap.add_argument("--poll-timeout", type=float, default=120.0)
    ap.add_argument("--submit-concurrency", type=int, default=64)
    ap.add_argument("--submit-duration", type=float, default=60.0)
    ap.add_argument("--correct-chance", type=float, default=0.1)
    ap.add_argument("--sharing-chance", type=float, default=0.1)
    ap.add_argument("--no-provision", action="store_true")
    ap.add_argument("--no-submit", action="store_true")
    ap.add_argument("--provision-no-wait", action="store_true",
                    help="Measure provision REQUEST-acceptance throughput only: do not "
                         "poll for instances to reach 'running'. Decouples the monitor's "
                         "request handling from container build time, so it can be pushed "
                         "to high team counts. NOTE: the monitor still queues background "
                         "builds, so pair with --cleanup. No live instances result, so "
                         "the submission phase is skipped.")
    ap.add_argument("--submit-only", action="store_true",
                    help="Benchmark the flag-attempt hot path alone: no provisioning, "
                         "no live instances required. Submits garbage/cross-team flags "
                         "against synthetic (team, challenge) pairs to measure attempt "
                         "throughput and the flag-ownership lookup. Works with zero "
                         "registered challenges; pair with --challenges to name them.")
    ap.add_argument("--cleanup", action="store_true")
    ap.add_argument("--cleanup-only", action="store_true",
                    help="Stop all instances for the resolved challenges and exit "
                         "(teardown after an interrupted run). Drives no load.")
    ap.add_argument("--output", default="results.json")
    ap.add_argument("--log-file", default="monitor_stress.log")
    ap.add_argument("--csv-prefix", default="monitor_stress")
    ap.add_argument("--run-dir", default="",
                    help="Directory for all artifacts (log, CSVs, JSON). "
                         "Default: <stress-tester>/logs/stress-test-<timestamp>/")
    args = ap.parse_args()

    # All artifacts go into a per-run directory. Default it under the script's own
    # logs/ folder (anchored to the script location, not the CWD) so runs are tidy
    # and never scattered across the repo root.
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    script_dir = os.path.dirname(os.path.abspath(__file__))
    run_dir = args.run_dir or os.path.join(script_dir, "logs", f"stress-test-{stamp}")
    os.makedirs(run_dir, exist_ok=True)
    log_path = os.path.join(run_dir, os.path.basename(args.log_file))
    output_path = os.path.join(run_dir, os.path.basename(args.output))
    csv_prefix = os.path.join(run_dir, os.path.basename(args.csv_prefix))

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler(log_path)],
    )
    log.info("run dir: %s", run_dir)
    log.info("run start: %s", json.dumps({k: v for k, v in vars(args).items()
                                          if k not in ("monitor_token", "ctfd_token")}))

    mon = Monitor(args.monitor_url, args.monitor_token,
                  pool=max(args.provision_concurrency, args.submit_concurrency) + 8)

    # Fail fast on an unreachable monitor or a rejected token, before driving load.
    ok, detail = mon.preflight()
    if not ok:
        log.error(detail)
        sys.exit(1)
    log.info("preflight OK: monitor reachable and token accepted")

    if args.challenges:
        challenges = [c.strip() for c in args.challenges.split(",") if c.strip()]
    else:
        # Try the chosen source, then fall back to the other one on failure.
        order = (["ctfd", "monitor"] if args.challenge_source == "ctfd"
                 else ["monitor", "ctfd"])
        challenges = []
        for src in order:
            try:
                challenges = (list_challenges_via_ctfd(args.ctfd_url, args.ctfd_token)
                              if src == "ctfd" else mon.list_challenges())
                if challenges:
                    log.info("challenge list resolved via %s source", src)
                    break
                log.warning("%s source returned no instance challenges", src)
            except Exception as e:
                log.warning("%s source failed: %s", src, e)
    if not challenges:
        if args.submit_only:
            # The attempt endpoint accepts any challenge_name; use a synthetic one
            # so the submission hot path can be benchmarked with nothing deployed.
            challenges = ["stress-synthetic"]
            log.warning("no registered challenges found; using synthetic name(s) %s "
                        "for --submit-only", challenges)
        else:
            log.error("no instance challenges found from any source; "
                      "pass --challenges name1,name2 explicitly, or use --submit-only "
                      "to benchmark the flag-attempt path without provisioning. Aborting.")
            sys.exit(1)
    log.info("targeting %d challenge(s): %s", len(challenges), challenges)
    log.info("synthesising %d team(s) from base id %d", args.teams, args.team_base)

    if args.cleanup_only:
        log.info("cleanup-only: stopping all instances for %d challenge(s)", len(challenges))
        for c in challenges:
            r = mon.stop_all(c)
            log.info("stop_all %r: %s", c, r.get("_error") or "ok")
        log.info("cleanup-only done")
        sys.exit(0)

    if args.cleanup:
        log.info("pre-run cleanup")
        for c in challenges:
            mon.stop_all(c)

    pairs = [Pair(args.team_base + t, args.team_base + t, c)
             for t in range(args.teams) for c in challenges]
    pairs_by_chall: Dict[str, List[Pair]] = {}
    for p in pairs:
        pairs_by_chall.setdefault(p.challenge, []).append(p)

    prov, ready, att = Metric("provision_request"), Metric("time_to_running"), Metric("attempt")
    prov_conc, att_conc = Concurrency(), Concurrency()
    sharing = SharingCounter()
    ts = TimeSeries(f"{csv_prefix}_timeseries.csv", prov, att, prov_conc, att_conc)
    ts.start()
    results: dict = {"started": _iso(),
                     "config": {k: v for k, v in vars(args).items()
                                if k not in ("monitor_token", "ctfd_token")},
                     "challenges": challenges}

    # ── Phase 1 ──────────────────────────────────────────────────────────────
    if args.submit_only:
        # Skip provisioning entirely; treat every synthetic pair as submittable.
        # submit_once() sends garbage when a pair has no flag, so this measures the
        # attempt endpoint and the flag-ownership lookup without any live instance.
        for p in pairs:
            p.provisioned = True
        log.info("submit-only mode: skipping provisioning, %d synthetic pair(s)", len(pairs))
    elif not args.no_provision:
        ts.set_phase("provision")
        log.info("phase 1: provisioning %d instance(s), concurrency %d",
                 len(pairs), args.provision_concurrency)
        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=args.provision_concurrency) as ex:
            for _ in as_completed([ex.submit(provision_pair, mon, p, prov, ready, prov_conc,
                                              args.poll_timeout, args.provision_no_wait)
                                   for p in pairs]):
                pass
        wall = time.perf_counter() - t0
        results["provision_request"] = {**prov.summary(wall), "wall_s": round(wall, 2),
                                         "peak_concurrency": prov_conc.peak,
                                         "targets": len(pairs)}
        if not args.provision_no_wait:
            results["time_to_running"] = {**ready.summary(wall),
                                          "reached_running": sum(1 for p in pairs if p.provisioned),
                                          "not_running_in_time": ready.errors}
        log.info("provision requests accepted: %d, reached running: %d/%d in %.1fs, peak conc %d",
                 results["provision_request"]["count"],
                 sum(1 for p in pairs if p.provisioned), len(pairs), wall, prov_conc.peak)
    else:
        for p in pairs:
            info = mon.info(p.challenge, p.team_id)
            if info.get("status") == "running":
                p.flag, p.provisioned = info.get("flag"), True

    live = [p for p in pairs if p.provisioned]
    log.info("%d live instance(s) available for submission", len(live))

    # ── Phase 2 ──────────────────────────────────────────────────────────────
    if not args.no_submit and live:
        ts.set_phase("submit")
        log.info("phase 2: submitting for %.0fs, concurrency %d",
                 args.submit_duration, args.submit_concurrency)
        stop_at = time.perf_counter() + args.submit_duration
        t0 = time.perf_counter()

        def worker():
            while time.perf_counter() < stop_at:
                submit_once(mon, pairs_by_chall, random.choice(live), att, att_conc,
                            sharing, args.correct_chance, args.sharing_chance)

        with ThreadPoolExecutor(max_workers=args.submit_concurrency) as ex:
            for _ in as_completed([ex.submit(worker) for _ in range(args.submit_concurrency)]):
                pass
        wall = time.perf_counter() - t0
        results["attempt"] = {**att.summary(wall), "wall_s": round(wall, 2),
                              "peak_concurrency": att_conc.peak,
                              "sharing_attempted": sharing.attempted,
                              "sharing_detected": sharing.detected}
        log.info("submissions done: %d ok, %d errors, sharing %d/%d detected/attempted",
                 results["attempt"]["count"], results["attempt"]["errors"],
                 sharing.detected, sharing.attempted)

    if args.cleanup:
        ts.set_phase("cleanup")
        log.info("post-run cleanup")
        for c in challenges:
            mon.stop_all(c)

    # ── Persist logs and metrics ──────────────────────────────────────────────
    ts.set_phase("done")
    ts.stop_and_write()
    prov.write_csv(f"{csv_prefix}_provision_request.csv")
    ready.write_csv(f"{csv_prefix}_time_to_running.csv")
    att.write_csv(f"{csv_prefix}_attempt.csv", extra_header="sharing")
    results["finished"] = _iso()
    results["run_dir"] = run_dir
    with open(output_path, "w") as f:
        json.dump(results, f, indent=2)

    log.info("=" * 56)
    log.info("STRESS TEST SUMMARY")
    for phase in ("provision_request", "time_to_running", "attempt"):
        if phase in results:
            log.info("[%s] %s", phase, json.dumps(results[phase]))
    if "attempt" in results:
        att_r = results["attempt"]
        attempted = att_r.get("sharing_attempted", 0)
        detected = att_r.get("sharing_detected", 0)
        if attempted > 0:
            pct = 100.0 * detected / attempted
            verdict = "PASS" if detected == attempted else "WARN — missed detections"
            log.info("[sharing-accuracy] detected=%d / attempted=%d (%.1f%%) — %s",
                     detected, attempted, pct, verdict)
        else:
            log.info("[sharing-accuracy] no sharing attempts recorded "
                     "(set --sharing-chance > 0 to exercise RQ4)")
    log.info("all artifacts written to %s/", run_dir)


if __name__ == "__main__":
    main()
