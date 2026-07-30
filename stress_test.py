#!/usr/bin/env python3
"""
NervCTF Stress Tester

Creates N users/teams on a running CTFd instance, provisions an instance of
every available "instance" challenge per user, then hammers the flag submission
endpoint with garbage.  At configurable (small) probability it submits:
  - the user's own correct flag  → exercises the solve + teardown path
  - a flag belonging to another team → exercises flag-sharing detection

Flag retrieval is done via SSH into the CTFd host and docker exec into the
per-team container:
  ssh <ssh-target> 'docker exec ctf-<challenge>-t<team_id> /bin/sh -c "cat /flag.txt"'

Requirements:
  pip install requests

Usage:
  python3 stress_test.py \\
      --ctfd-url http://ctf-landing.lan.xstf.pt \\
      --admin-key ctfd_abc123... \\
      --monitor-url http://ctf-landing.lan.xstf.pt:33133 \\
      --monitor-token mysecret \\
      --ssh-target docker@192.168.1.1 \\
      --users 10

  # Faster solve rate for quick smoke-testing:
  python3 stress_test.py --ctfd-url http://ctf-landing.lan.xstf.pt --admin-key ctfd_... \\
      --ssh-target docker@192.168.1.1 \\
      --users 5 --correct-chance 0.01 --sharing-chance 0.01 --delay 0.1
"""

import argparse
from datetime import datetime
import json
import os
import random
import re
import string
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional, Tuple

import requests


# ---------------------------------------------------------------------------
# Data containers
# ---------------------------------------------------------------------------

class UserContext:
    def __init__(self, user_id: int, team_id: int, username: str,
                 session: requests.Session, csrf_nonce: str):
        self.user_id = user_id
        self.team_id = team_id
        self.username = username
        self.session = session
        self.csrf_nonce = csrf_nonce


class InstanceInfo:
    def __init__(self, challenge_id: int, challenge_name: str, flag: str):
        self.challenge_id = challenge_id
        self.challenge_name = challenge_name
        self.flag = flag


class Stats:
    def __init__(self):
        self._lock = threading.Lock()
        self.submissions = 0
        self.correct_solves = 0
        self.sharing_attempts = 0
        self.errors = 0

    def add(self, submissions: int = 0, correct_solves: int = 0,
            sharing_attempts: int = 0, errors: int = 0):
        with self._lock:
            self.submissions += submissions
            self.correct_solves += correct_solves
            self.sharing_attempts += sharing_attempts
            self.errors += errors

    def report(self) -> str:
        with self._lock:
            return (f"submissions={self.submissions}  correct={self.correct_solves}"
                    f"  sharing_attempts={self.sharing_attempts}  errors={self.errors}")


# ---------------------------------------------------------------------------
# CTFd API helpers
# ---------------------------------------------------------------------------

def _rand_str(n: int = 10) -> str:
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=n))


def _extract_csrf_nonce(html: str) -> str:
    m = re.search(r"""["\']?csrfNonce["\']?\s*[:=]\s*["\']([a-f0-9]+)["\']""", html)
    return m.group(1) if m else ""


def save_users(path: str, records: List[dict]):
    with open(path, "w") as f:
        json.dump(records, f, indent=2)


def load_users(path: str) -> List[dict]:
    try:
        with open(path) as f:
            return json.load(f)
    except (json.JSONDecodeError, ValueError):
        print(f"  [!] {path} is empty or corrupt — starting fresh")
        return []


def create_user_and_team(base_url: str, admin_key: str,
                         idx: int, total: int) -> Optional[Tuple[int, int, str, str]]:
    """Create a user + team, add user to team. Returns (user_id, team_id, username, password)."""
    username = f"stress_{_rand_str(6)}"
    password = _rand_str(16)
    team_name = f"team_{_rand_str(6)}"
    try:
        r = requests.post(
            f"{base_url}/api/v1/users",
            headers={"Authorization": f"Token {admin_key}", "Content-Type": "application/json"},
            json={"name": username, "password": password,
                  "email": f"{username}@stress.local", "type": "user"},
            timeout=10,
        )
        r.raise_for_status()
        user_id = r.json()["data"]["id"]

        r = requests.post(
            f"{base_url}/api/v1/teams",
            headers={"Authorization": f"Token {admin_key}", "Content-Type": "application/json"},
            json={"name": team_name, "password": _rand_str(12)},
            timeout=10,
        )
        r.raise_for_status()
        team_id = r.json()["data"]["id"]

        requests.post(
            f"{base_url}/api/v1/teams/{team_id}/members",
            headers={"Authorization": f"Token {admin_key}", "Content-Type": "application/json"},
            json={"user_id": user_id},
            timeout=10,
        )
        print(f"  [{idx+1}/{total}] {username}  user_id={user_id}  team_id={team_id}")
        return user_id, team_id, username, password
    except Exception as e:
        print(f"  [{idx+1}/{total}] FAILED to create user: {e}")
        return None


def login(base_url: str, username: str, password: str,
          retries: int = 5) -> Tuple[requests.Session, str]:
    """Log in as a CTFd user, return (session, csrf_nonce). Retries with backoff on empty response."""
    last_exc: Optional[Exception] = None
    for attempt in range(retries):
        if attempt > 0:
            time.sleep(2 ** attempt + random.uniform(0, 1))
        try:
            s = requests.Session()
            r = s.get(f"{base_url}/login", timeout=15)
            nonce = _extract_csrf_nonce(r.text)
            resp = s.post(
                f"{base_url}/login",
                data={"name": username, "password": password, "nonce": nonce},
                timeout=15,
                allow_redirects=True,
            )
            # If CTFd redirected us back to /login the credentials are wrong (or user doesn't exist).
            if "/login" in resp.url:
                raise RuntimeError(
                    f"login POST redirected back to {resp.url} — "
                    "user does not exist or password is wrong; run with --force-create to create fresh users"
                )
            me = s.get(f"{base_url}/api/v1/users/me", timeout=15)
            if me.status_code != 200:
                raise RuntimeError(f"HTTP {me.status_code}")
            ct = me.headers.get("Content-Type", "")
            if "json" not in ct:
                raise RuntimeError(
                    f"non-JSON response from /api/v1/users/me (Content-Type: {ct!r}) — "
                    "session is not authenticated; user may not exist in CTFd"
                )
            data = me.json().get("data", {})
            if not data.get("id"):
                raise RuntimeError("no user id in response")
            r = s.get(f"{base_url}/challenges", timeout=15)
            fresh = _extract_csrf_nonce(r.text)
            return s, fresh or nonce
        except Exception as e:
            last_exc = e
    raise RuntimeError(f"login failed after {retries} attempts: {last_exc}")


def get_instance_challenges(base_url: str, admin_key: str) -> List[dict]:
    # Content-Type: application/json is required even on GET — CTFd only processes the
    # Authorization token header when request.is_json is True (checks Content-Type, not Accept).
    r = requests.get(
        f"{base_url}/api/v1/challenges",
        headers={"Authorization": f"Token {admin_key}",
                 "Content-Type": "application/json"},
        timeout=10,
    )
    r.raise_for_status()
    if not r.text.strip():
        raise RuntimeError(
            f"CTFd returned an empty body for /api/v1/challenges (HTTP {r.status_code}, "
            f"final URL: {r.url}). "
            "Make sure CTFd initial setup is complete and challenge visibility is set to Public."
        )
    return [c for c in r.json().get("data", []) if c.get("type") == "instance"]


def request_instance(ctx: UserContext, base_url: str, challenge_id: int) -> dict:
    r = ctx.session.post(
        f"{base_url}/api/v1/containers/request",
        headers={"Content-Type": "application/json", "CSRF-Token": ctx.csrf_nonce},
        json={"challenge_id": challenge_id},
        timeout=120,
    )
    if not r.text.strip():
        return {"error": f"empty response (HTTP {r.status_code})"}
    try:
        return r.json()
    except Exception:
        return {"error": f"non-JSON (HTTP {r.status_code}): {r.text[:300]}"}


def submit_flag(ctx: UserContext, base_url: str,
                challenge_id: int, submission: str) -> dict:
    r = ctx.session.post(
        f"{base_url}/api/v1/challenges/attempt",
        headers={"Content-Type": "application/json", "CSRF-Token": ctx.csrf_nonce},
        json={"challenge_id": challenge_id, "submission": submission},
        timeout=10,
    )
    if not r.text.strip():
        return {"error": f"empty response (HTTP {r.status_code})"}
    try:
        return r.json()
    except Exception:
        return {"error": f"non-JSON (HTTP {r.status_code}): {r.text[:200]}"}


def stop_all_instances(monitor_url: str, monitor_token: str, challenges: List[dict],
                       ssh_target: Optional[str] = None):
    """Stop all running instances via the monitor admin API, then prune orphaned networks."""
    for chall in challenges:
        try:
            r = requests.delete(
                f"{monitor_url}/api/v1/plugin/stop_all",
                headers={"Authorization": f"Token {monitor_token}",
                         "Content-Type": "application/json"},
                json={"challenge_name": chall["name"]},
                timeout=60,
            )
            print(f"  stop_all {chall['name']!r}: HTTP {r.status_code}")
        except Exception as e:
            print(f"  stop_all {chall['name']!r}: {e}")

    if ssh_target:
        # Prune networks that no longer have any containers attached.
        # Docker's default pool has ~30 /24 subnets; orphaned compose networks exhaust it fast.
        try:
            time.sleep(3)   # give compose down a moment to detach containers first
            r = _ssh_run(ssh_target, "docker network prune -f", timeout=30)
            pruned = [l for l in r.stdout.splitlines() if l.strip() and "Deleted" not in l]
            count = len([l for l in r.stdout.splitlines() if l.strip()])
            print(f"  network prune: removed {count} network(s) (rc={r.returncode})")
            if r.stderr.strip():
                print(f"  network prune stderr: {r.stderr.strip()}")
        except Exception as e:
            print(f"  network prune failed: {e}")


# ---------------------------------------------------------------------------
# Flag retrieval via SSH + docker exec
# ---------------------------------------------------------------------------

_verbose = False


def _ssh_run(ssh_target: str, remote_cmd: str, timeout: int = 10) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes",
         ssh_target, remote_cmd],
        capture_output=True, text=True, timeout=timeout,
    )


def get_instance_info(monitor_url: str, monitor_token: str,
                      challenge_name: str, team_id: int) -> dict:
    """Query the monitor for instance info (container_id, flag, status, ...)."""
    try:
        r = requests.get(
            f"{monitor_url}/api/v1/plugin/info",
            headers={"Authorization": f"Token {monitor_token}",
                     "Content-Type": "application/json"},
            params={"challenge_name": challenge_name, "team_id": team_id},
            timeout=10,
        )
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return {}


def get_flag_via_ssh(ssh_target: str, container_id: str,
                     flag_path: str = "/flag.txt") -> Optional[str]:
    """SSH into the CTFd host and exec into the named container/project to read the flag.

    `container_id` is either a docker container name or a compose project name.
    Tries in order:
      1. docker exec <container_id> cat <flag_path>
      2. docker exec <container_id> printenv FLAG
      3. List containers under the compose project, try cat + printenv on each
    """
    def _exec_flag(container: str) -> Optional[str]:
        for cmd in [
            f"docker exec {container} /bin/sh -c 'cat {flag_path}'",
            f"docker exec {container} printenv FLAG",
        ]:
            try:
                r = _ssh_run(ssh_target, cmd)
                if _verbose:
                    print(f"    [ssh] {cmd}")
                    print(f"    [ssh] rc={r.returncode} stdout={r.stdout.strip()!r} stderr={r.stderr.strip()!r}")
                flag = r.stdout.strip().strip('"').strip("'")
                if r.returncode == 0 and flag:
                    return flag
            except Exception as e:
                if _verbose:
                    print(f"    [ssh] exception: {e}")
        return None

    # Strategy 1 & 2: exact container name (docker single-container backend)
    flag = _exec_flag(container_id)
    if flag:
        return flag

    # Strategy 3: compose — find containers belonging to this project
    try:
        r = _ssh_run(ssh_target,
                     f"docker ps --filter 'name={container_id}' --format '{{{{.Names}}}}'")
        if _verbose:
            print(f"    [ssh] compose probe rc={r.returncode} stdout={r.stdout.strip()!r}")
        for container in r.stdout.strip().splitlines():
            container = container.strip()
            if container:
                flag = _exec_flag(container)
                if flag:
                    return flag
    except Exception as e:
        if _verbose:
            print(f"    [ssh] compose probe exception: {e}")

    return None


# ---------------------------------------------------------------------------
# Per-challenge submission worker (one thread per user×challenge)
# ---------------------------------------------------------------------------

def challenge_submit_worker(
    ctx: UserContext,
    inst: InstanceInfo,
    flags_pool: Dict[int, List[Tuple[int, str]]],
    pool_lock: threading.Lock,
    base_url: str,
    correct_chance: float,
    sharing_chance: float,
    delay: float,
    stats: Stats,
):
    """Submit flags for one (user, challenge) pair until solved.

    Each attempt independently rolls the dice:
      - with correct_chance  → submit own real flag
      - with sharing_chance  → submit a random other team's flag (if any known)
      - otherwise            → submit random garbage

    Continues looping regardless of role until CTFd returns correct/already_solved.
    """
    tag = f"[{ctx.username}/t{ctx.team_id}/{inst.challenge_name}]"

    while True:
        roll = random.random()
        sharing = False

        if roll < correct_chance:
            if random.random() < sharing_chance:
                with pool_lock:
                    others = [f for tid, f in flags_pool.get(inst.challenge_id, [])
                              if tid != ctx.team_id]
                if others:
                    submission = random.choice(others)
                    sharing = True
                else:
                    submission = inst.flag
            else:
                submission = inst.flag
        else:
            submission = "CTF{" + _rand_str(20) + "}"

        try:
            result = submit_flag(ctx, base_url, inst.challenge_id, submission)
            if "error" in result:
                stats.add(errors=1)
                if _verbose:
                    print(f"  {tag} submit error: {result['error']}")
                time.sleep(delay)
                continue
            status = result.get("data", {}).get("status", "")
            is_correct = status == "correct"
            is_already = status == "already_solved"
            stats.add(
                submissions=1,
                correct_solves=1 if is_correct else 0,
                sharing_attempts=1 if sharing else 0,
            )
            if is_correct:
                print(f"  {tag} SOLVED! ({'shared' if sharing else 'own'} flag={submission!r})")
                return
            if is_already:
                print(f"  {tag} already solved")
                return
            if status == "ratelimited":
                msg = result.get("data", {}).get("message", "")
                m = re.search(r'(\d+)\s+second', msg)
                wait = int(m.group(1)) + 1 if m else 5
                if _verbose:
                    print(f"  {tag} ratelimited — sleeping {wait}s")
                time.sleep(wait)
                continue  # don't count as submission
            if status not in ("incorrect", ""):
                print(f"  {tag} unexpected status={status!r} result={result}")
            elif _verbose:
                print(f"  {tag} incorrect ({'shared' if sharing else 'own' if roll < correct_chance else 'noise'}, {submission!r})")
        except Exception as e:
            stats.add(errors=1)
            print(f"  {tag} submit error: {e}")

        time.sleep(delay)


# ---------------------------------------------------------------------------
# Per-user worker
# ---------------------------------------------------------------------------

def user_worker(
    ctx: UserContext,
    challenges: List[dict],
    ssh_target: str,
    flag_path: str,
    monitor_url: str,
    monitor_token: str,
    flags_pool: Dict[int, List[Tuple[int, str]]],
    pool_lock: threading.Lock,
    base_url: str,
    correct_chance: float,
    sharing_chance: float,
    delay: float,
    stagger: float,
    stats: Stats,
    barrier: threading.Barrier,
    provision_timeout: int = 180,
):
    tag = f"[{ctx.username}/team{ctx.team_id}]"

    if stagger > 0:
        time.sleep(stagger)

    # ── Phase 1: Provision instances ─────────────────────────────────────────
    instances: List[InstanceInfo] = []
    for chall in challenges:
        try:
            result = request_instance(ctx, base_url, chall["id"])

            if result.get("solved"):
                print(f"  {tag} {chall['name']}: already solved, skipping")
                continue
            if result.get("error"):
                print(f"  {tag} {chall['name']}: provision error — {result['error']}")
                stats.add(errors=1)
                continue

            # If provisioning, poll until status becomes 'running' (compose up runs in background)
            if result.get("status") == "provisioning":
                print(f"  {tag} {chall['name']}: provisioning, waiting for running...")
                for _ in range(provision_timeout * 2):   # 0.5 s steps
                    time.sleep(0.5)
                    info = get_instance_info(monitor_url, monitor_token,
                                             chall["name"], ctx.team_id)
                    if info.get("status") == "running":
                        break
                else:
                    print(f"  {tag} {chall['name']}: timed out waiting for provisioning")
                    stats.add(errors=1)
                    continue
            else:
                # Already running — do a quick poll to ensure container_id is written
                info = {}
                for _ in range(10):
                    info = get_instance_info(monitor_url, monitor_token,
                                             chall["name"], ctx.team_id)
                    if info.get("container_id"):
                        break
                    time.sleep(0.5)

            container_id: Optional[str] = info.get("container_id")
            if not container_id:
                print(f"  {tag} {chall['name']}: provisioned but container_id not found in monitor")
                stats.add(errors=1)
                continue

            # Prefer flag from monitor API (authoritative, avoids SSH ambiguity).
            # Fall back to SSH only when the monitor has no flag stored (static-flag challenges).
            flag: Optional[str] = info.get("flag")
            if flag:
                if _verbose:
                    print(f"  {tag} {chall['name']}: flag from monitor API")
            else:
                for _ in range(10):     # up to ~5 s for container to start
                    flag = get_flag_via_ssh(ssh_target, container_id, flag_path)
                    if flag:
                        break
                    time.sleep(0.5)

            if not flag:
                print(f"  {tag} {chall['name']}: provisioned but flag not found"
                      f" (container_id={container_id!r}, use --verbose for details)")
                stats.add(errors=1)
                continue

            inst = InstanceInfo(chall["id"], chall["name"], flag)
            instances.append(inst)
            with pool_lock:
                flags_pool.setdefault(chall["id"], []).append((ctx.team_id, flag))
            print(f"  {tag} {chall['name']}: provisioned, flag obtained")

        except Exception as e:
            print(f"  {tag} {chall['name']}: exception during provision — {e}")
            stats.add(errors=1)

    print(f"  {tag} provisioned {len(instances)} instance(s) — ready, waiting for start signal...")

    # ── Phase 2: Barrier — wait for every user to finish provisioning ─────────
    try:
        barrier.wait()
    except threading.BrokenBarrierError:
        pass  # some other worker aborted — proceed anyway with what we have

    if not instances:
        print(f"  {tag} no instances provisioned, exiting")
        return

    print(f"  {tag} all users ready — starting submissions")

    # ── Phase 3: Submit simultaneously (one thread per challenge) ─────────────
    sub_threads = [
        threading.Thread(
            target=challenge_submit_worker,
            args=(ctx, inst, flags_pool, pool_lock, base_url,
                  correct_chance, sharing_chance, delay, stats),
            daemon=True,
        )
        for inst in instances
    ]
    for t in sub_threads:
        t.start()
    for t in sub_threads:
        t.join()


# ---------------------------------------------------------------------------
# Stats printer
# ---------------------------------------------------------------------------

def stats_printer(stats: Stats, interval: float = 5.0):
    while True:
        time.sleep(interval)
        print(f"[stats] {stats.report()}")


# ---------------------------------------------------------------------------
# Post-run helpers
# ---------------------------------------------------------------------------

def _verify_containers(ssh_target: str):
    """SSH to the host and count leftover ctf-* containers; print a PASS/WARN verdict."""
    print("\n[verify] Checking for leftover containers after run...")
    try:
        r = _ssh_run(ssh_target,
                     "docker ps -a --format '{{.Names}}' | grep ctf- | wc -l", timeout=20)
        count = r.stdout.strip()
        ok = count == "0"
        print(f"  [verify] containers with 'ctf-' prefix: {count} (expect 0) — "
              f"{'OK' if ok else 'WARN — containers still present'}")
        if not ok:
            r2 = _ssh_run(ssh_target,
                          "docker ps -a --format '{{.Names}}' | grep ctf- | head -10", timeout=10)
            for line in r2.stdout.strip().splitlines():
                print(f"    {line}")
    except Exception as e:
        print(f"  [verify] container check failed: {e}")


def _export_monitor_db(ssh_target: str, remote_path: str, run_dir: str):
    """scp monitor.db from the SSH target into run_dir for offline analysis."""
    dest = os.path.join(run_dir, "monitor.db")
    print(f"\n[export] Copying {ssh_target}:{remote_path} → {dest}")
    try:
        result = subprocess.run(
            ["scp", "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes",
             f"{ssh_target}:{remote_path}", dest],
            capture_output=True, text=True, timeout=60,
        )
        if result.returncode == 0:
            print(f"  [export] monitor.db saved → {dest}")
        else:
            print(f"  [export] scp failed (rc={result.returncode}): {result.stderr.strip()}")
    except Exception as e:
        print(f"  [export] scp exception: {e}")


def _save_results(run_dir: str, stats: Stats):
    """Write a JSON summary of the run to run_dir/results.json."""
    path = os.path.join(run_dir, "results.json")
    with open(path, "w") as f:
        json.dump({
            "finished": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "submissions": stats.submissions,
            "correct_solves": stats.correct_solves,
            "sharing_attempts": stats.sharing_attempts,
            "errors": stats.errors,
        }, f, indent=2)
    print(f"  [results] {path}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="NervCTF CTFd stress tester",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--ctfd-url", default="http://ctf-landing.lan.xstf.pt",
                        help="CTFd base URL")
    parser.add_argument("--admin-key", required=True,
                        help="CTFd admin API key (ctfd_...)")
    parser.add_argument("--monitor-url", default="http://ctf-landing.lan.xstf.pt:33133",
                        help="Remote-monitor base URL (used for --cleanup)")
    parser.add_argument("--monitor-token", default="",
                        help="Monitor token (used for --cleanup)")
    parser.add_argument("--ssh-target", required=True,
                        help="SSH target for flag retrieval, e.g. docker@192.168.1.1")
    parser.add_argument("--flag-path", default="/flag.txt",
                        help="Path to flag file inside containers")
    parser.add_argument("--users", type=int, default=5,
                        help="Number of simulated users/teams to create")
    parser.add_argument("--workers", type=int, default=5,
                        help="Thread pool size for parallel user creation/login (keep low to avoid overwhelming CTFd)")
    parser.add_argument("--delay", type=float, default=0.05,
                        help="Seconds between submissions per (user, challenge) thread")
    parser.add_argument("--correct-chance", type=float, default=1/10000,
                        help="Probability of submitting the correct flag per attempt")
    parser.add_argument("--sharing-chance", type=float, default=1/10000,
                        help="Probability of submitting another team's flag per attempt")
    parser.add_argument("--provision-stagger", type=float, default=1.0,
                        help="Seconds between each user's provision request (avoids hammering CTFd)")
    parser.add_argument("--provision-timeout", type=int, default=180,
                        help="Seconds to wait for each instance to reach 'running' state")
    parser.add_argument("--cleanup", action="store_true",
                        help="Stop all running instances before starting workers")
    parser.add_argument("--verbose", action="store_true",
                        help="Print SSH commands and their output during flag retrieval")
    parser.add_argument("--users-file", default="stress_users.json",
                        help="JSON file to persist user credentials across runs")
    parser.add_argument("--force-create", action="store_true",
                        help="Ignore saved users file and always create fresh CTFd users. "
                             "Use this when CTFd was reset or the saved users no longer exist.")
    parser.add_argument("--auto-start", action="store_true",
                        help="Skip the interactive 'Press Enter' prompt — release workers "
                             "automatically once all have provisioned. Required for scripted loops.")
    parser.add_argument("--run-dir", default="",
                        help="Directory for per-run artefacts (results.json, monitor.db). "
                             "Default: logs/stress-test-<timestamp>/ under the script directory.")
    parser.add_argument("--monitor-db-remote", default="",
                        help="Remote path to monitor.db on --ssh-target "
                             "(e.g. /home/admin/remote-monitor/data/monitor.db). "
                             "When set, the DB is scp'd to --run-dir after the run.")
    args = parser.parse_args()

    global _verbose
    _verbose = args.verbose

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    script_dir = os.path.dirname(os.path.abspath(__file__))
    run_dir = args.run_dir or os.path.join(script_dir, "logs", f"stress-test-{stamp}")
    os.makedirs(run_dir, exist_ok=True)
    print(f"[*] run dir: {run_dir}")

    base_url = args.ctfd_url.rstrip("/")
    monitor_url = args.monitor_url.rstrip("/")

    # ── Challenges ────────────────────────────────────────────────────────────
    print("Fetching instance challenges...")
    challenges = get_instance_challenges(base_url, args.admin_key)
    if not challenges:
        print("No instance challenges found (visible, type=instance). Aborting.")
        sys.exit(1)
    print(f"Found {len(challenges)} challenge(s): {[c['name'] for c in challenges]}")

    if args.cleanup:
        print("\nStopping all running instances (--cleanup)...")
        stop_all_instances(monitor_url, args.monitor_token, challenges, args.ssh_target)

    # ── Load or create users ──────────────────────────────────────────────────
    saved: List[dict] = []
    if args.force_create:
        print(f"--force-create: ignoring {args.users_file}, creating fresh users")
    elif os.path.exists(args.users_file):
        saved = load_users(args.users_file)
        print(f"Loaded {len(saved)} existing user(s) from {args.users_file}")

    credentials: List[dict] = saved[:args.users]
    to_create = max(0, args.users - len(credentials))

    if to_create:
        print(f"\nCreating {to_create} new user(s) (up to {args.workers} parallel)...")

        def _create(idx: int) -> Optional[dict]:
            result = create_user_and_team(base_url, args.admin_key,
                                          len(credentials) + idx, args.users)
            if result is None:
                return None
            user_id, team_id, username, password = result
            return {"user_id": user_id, "team_id": team_id,
                    "username": username, "password": password}

        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for fut in as_completed([pool.submit(_create, i) for i in range(to_create)]):
                rec = fut.result()
                if rec:
                    credentials.append(rec)

        save_users(args.users_file, credentials)
        print(f"  Saved {len(credentials)} user(s) to {args.users_file}")
    else:
        print(f"Using {len(credentials)} existing user(s) — skipping creation")

    print(f"\nLogging in {len(credentials)} user(s)...")
    users: List[UserContext] = []

    def _login(rec: dict) -> Optional[UserContext]:
        try:
            session, nonce = login(base_url, rec["username"], rec["password"])
            return UserContext(rec["user_id"], rec["team_id"],
                               rec["username"], session, nonce)
        except Exception as e:
            print(f"  login failed for {rec['username']}: {e}")
            return None

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for fut in as_completed([pool.submit(_login, rec) for rec in credentials]):
            ctx = fut.result()
            if ctx:
                users.append(ctx)

    if not users:
        print("No users available. Aborting.")
        sys.exit(1)

    # ── Spawn per-user workers ─────────────────────────────────────────────
    flags_pool: Dict[int, List[Tuple[int, str]]] = {}
    pool_lock = threading.Lock()
    stats = Stats()
    barrier = threading.Barrier(len(users) + 1)  # +1: main thread holds the start gate

    threading.Thread(target=stats_printer, args=(stats,), daemon=True).start()

    print(
        f"\nStarting {len(users)} user workers\n"
        f"  correct_chance={args.correct_chance:.2e}  "
        f"sharing_chance={args.sharing_chance:.2e}  "
        f"delay={args.delay}s  "
        f"provision_stagger={args.provision_stagger}s\n"
        f"  Phase 1: all users provision instances simultaneously\n"
        f"  Phase 2: all users start submitting once every instance is up\n"
    )

    threads = [
        threading.Thread(
            target=user_worker,
            args=(ctx, challenges, args.ssh_target, args.flag_path,
                  monitor_url, args.monitor_token,
                  flags_pool, pool_lock, base_url,
                  args.correct_chance, args.sharing_chance, args.delay,
                  i * args.provision_stagger, stats, barrier,
                  args.provision_timeout),
            daemon=True,
        )
        for i, ctx in enumerate(users)
    ]
    for t in threads:
        t.start()

    try:
        if args.auto_start:
            print("\n[*] --auto-start: releasing workers once all have provisioned...")
            barrier.wait()
        else:
            input("\n[*] Waiting for all instances to provision...\n"
                  "    Press Enter to release all workers and start submissions: ")
            print("[*] Releasing workers...")
            barrier.wait()

        for t in threads:
            t.join()
    except KeyboardInterrupt:
        pass

    print(f"\nDone. {stats.report()}")

    if args.ssh_target:
        _verify_containers(args.ssh_target)
    if args.monitor_db_remote and args.ssh_target:
        _export_monitor_db(args.ssh_target, args.monitor_db_remote, run_dir)
    _save_results(run_dir, stats)


if __name__ == "__main__":
    main()
