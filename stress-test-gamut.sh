source ./.env
for c in 1 2 4 8 16 32 64 128 256; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" --submit-only \
    --challenges stress-a,stress-b,stress-c --teams 200 \
    --submit-concurrency $c --submit-duration 60 \
    --run-dir suite/A1-conc$c
done
sleep 60
for t in 50 200 500 1000 2000; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" --submit-only \
    --challenges $CH --teams $t --submit-concurrency 32 --submit-duration 60 \
    --run-dir suite/A2-teams$t
done
sleep 60
for d in 60 300 900; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" --submit-only \
    --challenges $CH --teams 500 --submit-concurrency 32 --submit-duration $d \
    --run-dir suite/A3-dur$d
done
sleep 60
for s in 0.0 0.25 0.5 0.75 1.0; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" \
    --challenges $CH --teams 8 --provision-concurrency 8 --poll-timeout 180 \
    --submit-concurrency 32 --submit-duration 60 --correct-chance 0.2 --sharing-chance $s \
    --run-dir suite/A4-share$s --cleanup
done
sleep 60
for k in 0.0 0.5 1.0; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" --submit-only \
    --challenges $CH --teams 200 --submit-concurrency 32 --submit-duration 60 \
    --correct-chance $k --sharing-chance 0.0 --run-dir suite/A5-correct$k
done
sleep 60
for c in 8 16 32 50 100; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" --provision-no-wait --no-submit \
    --challenges $CH --teams 500 --provision-concurrency $c \
    --run-dir suite/B1-conc$c --cleanup
done
sleep 60
for t in 1 2 5 10 20 40; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" \
    --challenges $CH --teams $t --provision-concurrency 16 --poll-timeout 180 \
    --no-submit --run-dir suite/B2-teams$t --cleanup
done
sleep 60
# replace names with one docker-, one compose-, one lxc-backed challenge
for ch in "Short Circuit OP" "NoteTaker 1" "NoteTaker 2" "Speed Racer" "cetified-bbs" "legacy-bbs" "ritica" "Noodle2526" "Sigma Notes" "notebook" "Vault volt"; do
  python monitor_stress.py --monitor-token "$MONITOR_TOKEN" \
    --challenges "$ch" --teams 10 --provision-concurrency 8 --poll-timeout 180 \
    --no-submit --run-dir "suite/B3-$ch" --cleanup
done
sleep 60
for u in 5 10 20 30; do
  python stress_test.py --ctfd-url http://ctf-landing.xstf.lan --admin-key "$CTFD_TOKEN" \
    --monitor-url http://ctf-landing.xstf.lan:33133 --monitor-token "$MONITOR_TOKEN" \
    --ssh-target root@ctf-landing.xstf.lan --users $u --workers 8 \
    --correct-chance 0.3 --sharing-chance 0.0 --cleanup --provision-stagger 2 \
    | tee suite/C1-users$u.log
  # then: scp the monitor.db to suite/C1-users$u-monitor.db
done
sleep 60
python stress_test.py --ctfd-url http://ctf-landing.xstf.lan --admin-key "$CTFD_TOKEN" \
  --monitor-url http://ctf-landing.xstf.lan:33133 --monitor-token "$MONITOR_TOKEN" \
  --ssh-target root@ctf-landing.xstf.lan --users 10 --workers 6 \
  --correct-chance 0.4 --sharing-chance 0.5 --cleanup --provision-stagger 2 \
  | tee suite/C2-sharing.log
sleep 60
# export monitor.db → suite/C2-sharing-monitor.db (inspect flag_attempts.is_flag_sharing)
python stress_test.py --ctfd-url http://ctf-landing.xstf.lan --admin-key "$CTFD_TOKEN" \
  --monitor-url http://ctf-landing.xstf.lan:33133 --monitor-token "$MONITOR_TOKEN" \
  --ssh-target root@ctf-landing.xstf.lan --users 20 --workers 16 \
  --correct-chance 0.0 --sharing-chance 0.0 --cleanup --provision-stagger 0 \
  | tee suite/C3-storm.log
sleep 60
python stress_test.py … --users 5 --provision-stagger 2 --correct-chance 0.0 | tee suite/C4-lifecycle.log
sleep 60
# wait past timeout_minutes, then capture:
ssh root@ctf-landing.xstf.lan 'docker ps --format "{{.Names}}" | grep ctf- | wc -l'  # expect 0
# export monitor.db → suite/C4-lifecycle-monitor.db (instances should be gone/expired)
# bad token → preflight 401
sleep 60
python monitor_stress.py --monitor-token WRONG --submit-only --challenges stress-a --teams 1 \
  --run-dir suite/D1-badtoken || true
# unregistered challenge → 404 per request
sleep 60
python monitor_stress.py --monitor-token "$MONITOR_TOKEN" --challenges "does-not-exist" \
  --teams 2 --no-submit --poll-timeout 10 --run-dir suite/D1-unregistered || true
sleep 60
python monitor_stress.py --monitor-token "$MONITOR_TOKEN" --challenges $CH \
  --teams 20 --provision-concurrency 8 --poll-timeout 180 \
  --submit-concurrency 32 --submit-duration 600 --correct-chance 0.2 --sharing-chance 0.3 \
  --run-dir suite/D4-soak --cleanup
sleep 60
ssh root@ctf-landing.xstf.lan 'docker ps -a --format "{{.Names}}" | grep ctf- | wc -l'  # after cleanup, expect ~0
# export monitor.db → suite/D4-soak-monitor.db