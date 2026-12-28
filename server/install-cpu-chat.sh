#!/usr/bin/env bash
set -euo pipefail

root="$HOME/llm-eval"
engine=llama-b13368
archive="$engine-bin-ubuntu-x64.tar.gz"
model=Qwen3.5-0.8B-Artemis-Q4_K_M.gguf
mkdir -p "$root/engine" "$root/deps"
cd "$root"

fetch_verified() (
  local file=$1 url=$2 sha256=$3 temporary
  if [[ -f "$file" ]] && printf '%s  %s\n' "$sha256" "$file" | sha256sum --check --status; then
    return
  fi
  temporary=$(mktemp "./$file.XXXXXX")
  trap 'rm -f -- "$temporary"' EXIT
  curl -fL --retry 3 --connect-timeout 15 --output "$temporary" "$url"
  printf '%s  %s\n' "$sha256" "$temporary" | sha256sum --check
  chmod 644 "$temporary"
  mv -f -- "$temporary" "$file"
)

fetch_verified "$archive" "https://github.com/ggml-org/llama.cpp/releases/download/$engine/$archive" \
  20bc773e5520fd593df1cd7f51d9845f4b7e565296fbda940db739727358ba83
fetch_verified "$model" "https://huggingface.co/turintech/Qwen3.5-0.8B-Artemis-GGUF/resolve/main/$model" \
  01e0651f0fc5d0f9a3d1a68166fbdf12ab4d3bb135b3d725d694f42becfaa5a4

if [[ ! -x "$root/engine/$engine/llama-server" ]]; then
  tar -xzf "$archive" -C "$root/engine"
fi
if [[ ! -r "$root/deps/usr/lib/x86_64-linux-gnu/libgomp.so.1" ]]; then
  temporary=$(mktemp -d)
  trap 'rm -rf -- "$temporary"' EXIT
  (
    cd "$temporary"
    apt-get download libgomp1
    dpkg-deb -x libgomp1_*.deb "$root/deps"
  )
fi

export LD_LIBRARY_PATH="$root/engine/$engine:$root/deps/usr/lib/x86_64-linux-gnu"
"$root/engine/$engine/llama-server" --version
