#!/bin/sh
set -eu

local_port=${STEELBLOOM_LOCAL_PORT:-18198}
control_socket="${XDG_RUNTIME_DIR:?}/steelbloom-gpu-ssh.sock"
if [ "$local_port" != 18198 ]; then
    control_socket="${XDG_RUNTIME_DIR}/steelbloom-gpu-ssh-$local_port.sock"
fi
repo=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
if [ -z "${STEELBLOOM_SSH_HOST:-}" ] && [ -f "$repo/.env" ]; then
    . "$repo/.env"
fi
target=${STEELBLOOM_SSH_HOST:?Set STEELBLOOM_SSH_HOST in .env or in the environment}

# A desktop launcher may already own this forward. Leave it up for current clients.
while ssh -S "$control_socket" -O check "$target" >/dev/null 2>&1; do
    sleep 5
done

set --
if [ "${STEELBLOOM_SSH_DISCOVER:-0}" = 1 ]; then
    discovered=$("$repo/laptop/cudy-host.sh" || true)
    if [ -n "$discovered" ]; then
        set -- -o "HostName=$discovered"
    fi
fi
exec ssh -M -S "$control_socket" -NT -o BatchMode=yes -o StrictHostKeyChecking=yes \
    -o ExitOnForwardFailure=yes -o ConnectTimeout=4 -o ServerAliveInterval=10 \
    -o ServerAliveCountMax=2 -o IdentitiesOnly=yes -i "${STEELBLOOM_SSH_KEY:-$HOME/.ssh/id_ed25519}" \
    -L "127.0.0.1:$local_port:127.0.0.1:18198" "$@" "$target"
