#!/usr/bin/env bash
set -euo pipefail

if [[ "$(uname -m)" != x86_64 ]]; then
  printf 'These releases require x86_64 Linux.\n' >&2
  exit 2
fi

destination="$HOME/gpu-check"
stage=$(mktemp -d)
trap 'python3 -c "import shutil,sys; shutil.rmtree(sys.argv[1])" "$stage"' EXIT

memtest=memtest_vulkan-v0.5.0_DesktopLinux_X86_64.tar.xz
vkpeak=vkpeak-20260527-linux.zip
cd "$stage"
curl -fsSL --connect-timeout 8 --max-time 60 --retry 2 -o "$memtest" \
  "https://github.com/GpuZelenograd/memtest_vulkan/releases/download/v0.5.0/$memtest"
curl -fsSL --connect-timeout 8 --max-time 60 --retry 2 -o "$vkpeak" \
  "https://github.com/nihui/vkpeak/releases/download/20260527/$vkpeak"
printf '%s  %s\n' '0e058c28b9d0d6eb04f5edeebce73e8106f88c4ea307d46e98c715da61117d52' "$memtest" \
  '2c0970b8805726d841f39d03f8c9ec58f55925167b55ed578a3b0385937992c2' "$vkpeak" | sha256sum -c -

tar -xJf "$memtest" memtest_vulkan
python3 -m zipfile -e "$vkpeak" .
mkdir -p "$destination/bin" "$destination/lib" "$destination/logs"
install -m 0755 memtest_vulkan vkpeak-20260527-linux/vkpeak "$destination/bin/"
if ! ldconfig -p | grep 'libvulkan.so.1 ' >/dev/null; then
  apt-get download libvulkan1
  dpkg-deb -x ./libvulkan1_*_amd64.deb ./loader
  install -m 0644 ./loader/usr/lib/x86_64-linux-gnu/libvulkan.so.1 "$destination/lib/"
fi

printf 'Benchmarks installed in %s/bin\n' "$destination"
