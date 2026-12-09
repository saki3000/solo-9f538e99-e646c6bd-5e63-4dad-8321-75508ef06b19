#!/usr/bin/env bash
# Build the two sample grading-plugin ELF builds.

set -euo pipefail

dir="${1:-$(cd "$(dirname "$0")/../samples" && pwd)}"

build() {
  local src="$1" out="$2"
  gcc -shared -fPIC -O2 \
    -Wl,--build-id=sha1 \
    -Wl,-soname,libqc_grader.so \
    -o "$out" "$src"
}

build "$dir/plugin_v1.c" "$dir/libqc_grader-v1.so"
build "$dir/plugin_v2.c" "$dir/libqc_grader-v2.so"

build_id() { readelf -n "$1" | awk '/Build ID/ {print $3}'; }
echo "v1 build id: $(build_id "$dir/libqc_grader-v1.so")"
echo "v2 build id: $(build_id "$dir/libqc_grader-v2.so")"
