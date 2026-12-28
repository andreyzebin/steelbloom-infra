#!/usr/bin/env bash
set -euo pipefail

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
[[ ! -f "$repo/.env" || -n "${STEELBLOOM_SSH_HOST:-}" ]] || source "$repo/.env"
host=${STEELBLOOM_SSH_HOST:?Set STEELBLOOM_SSH_HOST in .env or in the environment}
key=${STEELBLOOM_SSH_KEY:-$HOME/.ssh/id_ed25519}
port=${STEELBLOOM_CHAT_PORT:-18091}
ssh_options=(-i "$key" -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes)

case ${1:-open} in
  open)
    printf 'Chat: http://127.0.0.1:%s/\nKeep this terminal open while using the chat.\n' "$port"
    exec ssh "${ssh_options[@]}" -NT -o ExitOnForwardFailure=yes \
      -o ServerAliveInterval=20 -L "127.0.0.1:$port:127.0.0.1:18091" -- "$host"
    ;;
  setup)
    ssh "${ssh_options[@]}" -- "$host" 'bash -s' < "$repo/server/install-cpu-chat.sh"
    ssh "${ssh_options[@]}" -- "$host" \
      'set -e
       install -d ~/.config/systemd/user
       install -m 644 /dev/stdin ~/.config/systemd/user/steelbloom-chat.service
       loginctl enable-linger "$USER"
       systemctl --user daemon-reload
       systemctl --user enable steelbloom-chat.service
       systemctl --user restart steelbloom-chat.service
       systemctl --user is-active steelbloom-chat.service' \
      < "$repo/server/steelbloom-chat.service"
    ;;
  *)
    printf 'Usage: %s [open|setup]\n' "$0" >&2
    exit 2
    ;;
esac
