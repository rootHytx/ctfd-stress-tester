# Full-stack path: drives load through CTFd's HTTP API (CTFd + plugin + monitor).
# For monitor-isolated heavy-duty load with logs + metrics, use command-monitor.sh.
~/.venv/bin/python stress_test.py \
    --ctfd-url http://ctf-landing.xstf.lan \
    --admin-key ctfd_39e693a68edbbd8216d59c3fb3dff16d712933970e23f6b35d4dfadddc36be17  \
    --users 30 \
    --workers 10 \
    --monitor-url http://ctf-landing.xstf.lan:33133 \
    --monitor-token ${MONITOR_TOKEN:-REPLACE_WITH_MONITOR_TOKEN} \
    --ssh-target root@ctf-landing.xstf.lan \
    --cleanup \
    --correct-chance 0.5 \
    --sharing-chance 0.5 \
    --provision-stagger 5