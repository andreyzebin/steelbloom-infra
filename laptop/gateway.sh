#!/bin/sh
set -eu
systemctl --user start steelbloom-gateway.service
[ "${1:-}" = --start-only ] && exit 0
for unused in 1 2 3 4 5; do
    if curl --noproxy '*' -fsS --max-time 2 http://127.0.0.1:18197/local/status >/dev/null; then
        exec xdg-open http://localhost:18197/
    fi
    sleep 1
done
exit 1
