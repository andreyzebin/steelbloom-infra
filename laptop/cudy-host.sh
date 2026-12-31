#!/bin/sh
set -eu

response=$(curl --silent --fail --max-time 10 --unix-socket "${XDG_RUNTIME_DIR:?}/steelbloom-power.sock" \
    http://localhost/api/v1/power/target)
printf '%s\n' "$response" |
    /usr/bin/python3 -c 'import json, sys; host = json.load(sys.stdin)["host"]; print(host or "")'
