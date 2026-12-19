#!/bin/sh
# An agentdj exec sensor (poll mode): the machine's 1-minute load average and running tasks, and a
# wake when the machine is very busy. Configure it with:
#
#   [sensors]
#   enabled = ["input", "window", "loadavg"]
#
#   [sensors.loadavg]
#   command = ["/path/to/examples/sensors/loadavg.sh"]
#   mode = "poll"
#   interval_s = 10
#
# See docs/exec-sensors.md for the protocol.

printf '%s\n' '{"hello": {"name": "loadavg", "fields": {"load1": {"type": "number", "retention": "raw"}, "running": {"type": "number", "retention": "aggregated"}}}}'

read -r load1 _ _ tasks _ < /proc/loadavg
now=$(date +%s)
printf '{"t": %s, "fields": {"load1": %s, "running": %s}}\n' "$now" "$load1" "${tasks%/*}"

threshold=${LOADAVG_BUSY:-16}
if [ "${load1%.*}" -ge "$threshold" ]; then
    printf '{"t": %s, "wake": {"kind": "busy_machine", "text": "load average %s; something heavy is running"}}\n' "$now" "$load1"
fi
