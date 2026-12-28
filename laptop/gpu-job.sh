#!/usr/bin/env bash
set -euo pipefail

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)

[[ ! -f "$repo/.env" || -n "${STEELBLOOM_SSH_HOST:-}" ]] || source "$repo/.env"
host=${STEELBLOOM_SSH_HOST:?Set STEELBLOOM_SSH_HOST in .env or in the environment}
key=${STEELBLOOM_SSH_KEY:-$HOME/.ssh/id_ed25519}

case ${1:-} in
  submit|wait|status|artifact) ;;
  *) printf 'Usage: %s {submit|wait|status|artifact} JOB_ID [options]\n' "$0" >&2; exit 2 ;;
esac

# Quote each argument for the login shell on the server. Prompt text travels on stdin.
remote='exec /usr/bin/python3 "$HOME/.local/lib/steelbloom/gpu/current/worker.py"'
for arg in "$@"; do
  printf -v escaped '%q' "$arg"
  remote+=" $escaped"
done

exec ssh -T -i "$key" -o BatchMode=yes -o ConnectTimeout=5 \
  -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes "$host" "$remote"
