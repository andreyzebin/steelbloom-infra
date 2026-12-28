#!/usr/bin/env bash
set -euo pipefail

mode=${1:---check}
case "$mode" in
  --check|--apply) ;;
  *) printf 'Usage: %s [--check|--apply]\n' "$0" >&2; exit 2 ;;
esac

if [[ ! -r /etc/os-release ]] || ! grep -qx 'ID=ubuntu' /etc/os-release; then
  printf 'This bootstrap is for Ubuntu Server.\n' >&2
  exit 2
fi

packages=(ca-certificates curl git openssh-server unattended-upgrades)
units=(systemd-networkd.service ssh.socket apt-daily.timer apt-daily-upgrade.timer)
periodic=/etc/apt/apt.conf.d/90-steelbloom-periodic

package_installed() {
  [[ "$(dpkg-query -W -f='${db:Status-Status}' "$1" 2>/dev/null)" == installed ]]
}

automatic_updates_enabled() {
  local config
  config=$(apt-config shell lists APT::Periodic::Update-Package-Lists upgrades APT::Periodic::Unattended-Upgrade)
  grep -Fqx "lists='1'" <<< "$config" && grep -Fqx "upgrades='1'" <<< "$config"
}

if [[ "$mode" == --apply ]]; then
  if (( EUID != 0 )); then
    printf 'Run --apply as root, for example with sudo.\n' >&2
    exit 2
  fi
  missing=()
  for package in "${packages[@]}"; do
    if ! package_installed "$package"; then missing+=("$package"); fi
  done
  if (( ${#missing[@]} )); then
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${missing[@]}"
  fi
  # The installer owns Netplan. This baseline expects its systemd-networkd renderer.
  systemctl enable --now "${units[@]}"
  if ! automatic_updates_enabled; then
    (
      umask 022
      cat > "$periodic" <<'APT'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
APT
    )
  fi
fi

result=0
for package in "${packages[@]}"; do
  if package_installed "$package"; then
    printf '%-28s installed\n' "$package"
  else
    printf '%-28s missing\n' "$package" >&2
    result=1
  fi
done
for unit in "${units[@]}"; do
  printf '%-28s ' "$unit"
  if systemctl is-enabled --quiet "$unit" && systemctl is-active --quiet "$unit"; then
    printf 'enabled, active\n'
  else
    printf 'not enabled or not active\n'
    result=1
  fi
done
if automatic_updates_enabled; then
  printf '%-28s enabled\n' 'Unattended security updates'
else
  printf '%-28s not enabled\n' 'Unattended security updates'
  result=1
fi
exit "$result"
