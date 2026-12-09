#!/usr/bin/env bash
# Build the sample grading-plugin ELF builds.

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
# Incompatible build: valid ELF, but no qc_callback export.
build "$dir/plugin_nocb.c" "$dir/libqc_grader-nocb.so"

build_id() { readelf -n "$1" | awk '/Build ID/ {print $3}'; }
echo "v1 build id:   $(build_id "$dir/libqc_grader-v1.so")"
echo "v2 build id:   $(build_id "$dir/libqc_grader-v2.so")"
echo "nocb build id: $(build_id "$dir/libqc_grader-nocb.so")"
