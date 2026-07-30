# Full-stack path: drives load through CTFd's HTTP API (CTFd + plugin + monitor).
# For monitor-isolated heavy-duty load with logs + metrics, use command-monitor.sh.
~/.venv/bin/python stress_test.py \
    --ctfd-url http://ctf-landing.lan.xstf.pt \
    --admin-key $MONITOR_TOKEN  \
    --users 30 \
    --workers 10 \
    --monitor-url http://ctf-landing.lan.xstf.pt:33133 \
    --monitor-token ${MONITOR_TOKEN:-REPLACE_WITH_MONITOR_TOKEN} \
    --ssh-target root@remote-instances.lan.xstf.pt \
    --cleanup \
    --correct-chance 0.5 \
    --sharing-chance 0.5 \
    --provision-stagger 5