#!/usr/bin/env bash
set -euo pipefail

profile='AI server direct'
iface=${1:-}
repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
[[ ! -f "$repo/.env" || -n "${STEELBLOOM_DIRECT_ADDRESS:-}" ]] || source "$repo/.env"
address=${STEELBLOOM_DIRECT_ADDRESS:-192.168.253.1/24}

if [[ -z "$iface" || "$iface" == -* ]] ||
   [[ "$(nmcli -g GENERAL.TYPE device show "$iface" 2>/dev/null)" != ethernet ]]; then
  printf 'Usage: %s ETHERNET_INTERFACE\n' "$0" >&2
  exit 2
fi

profile_uuid=$(nmcli -g connection.uuid connection show id "$profile" 2>/dev/null || true)
if [[ "$profile_uuid" == *$'\n'* ]]; then
  printf 'Several NetworkManager profiles have the name %s.\n' "$profile" >&2
  exit 2
fi

if [[ -n "$profile_uuid" ]]; then
  bound_iface=$(nmcli -g connection.interface-name connection show uuid "$profile_uuid")
  if [[ "$bound_iface" != "$iface" ]]; then
    printf 'Profile %s is already bound to %s.\n' "$profile" "$bound_iface" >&2
    exit 2
  fi
else
  nmcli connection add type ethernet ifname "$iface" con-name "$profile" connection.autoconnect no
  profile_uuid=$(nmcli -g connection.uuid connection show id "$profile")
fi

nmcli connection modify uuid "$profile_uuid" \
  connection.autoconnect yes connection.autoconnect-priority 90 \
  ipv4.method shared ipv4.addresses "$address" ipv6.method disabled

if [[ "$(nmcli -g GENERAL.CONNECTION device show "$iface")" != "$profile" ]]; then
  nmcli -w 15 connection up uuid "$profile_uuid" ifname "$iface"
fi
nmcli -g connection.interface-name,connection.autoconnect,ipv4.method,ipv4.addresses connection show uuid "$profile_uuid"
