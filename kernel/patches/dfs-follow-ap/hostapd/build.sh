#!/usr/bin/env bash
# Build a separate hostapd 2.10 candidate, never install on a node.
set -euo pipefail
patches=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
source_dir=$(realpath "${1:?Usage: build.sh HOSTAPD_2_10_SOURCE OUTPUT}")
output=$(realpath -m "${2:?Usage: build.sh HOSTAPD_2_10_SOURCE OUTPUT}")
if ! grep -q '^#define VERSION_STR "2.10"' "$source_dir/src/common/version.h"; then
    echo 'A pristine hostapd 2.10 source directory is required' >&2
    exit 1
fi
mkdir -p "$output"
if [ -e "$output/source" ]; then
    echo 'Use a new output directory' >&2
    exit 1
fi
cp -a "$source_dir" "$output/source"
while IFS= read -r name; do
    GIT_CEILING_DIRECTORIES="$output" git -C "$output/source" apply "$patches/$name"
done < "$patches/series"
cp "$patches/build.config" "$output/source/hostapd/.config"
{
    printf 'CC=%s\n' "${CC:-cc}"
    printf 'PKG_CONFIG=%s\n' "${PKG_CONFIG:-pkg-config}"
    printf 'CFLAGS += %s\n' "${CFLAGS_EXTRA:-}"
    printf 'LIBS += %s\n' "${LIBS_EXTRA:-}"
} >> "$output/source/hostapd/.config"
make -C "$output/source/hostapd" -j "${JOBS:-8}" hostapd
install -m 0755 "$output/source/hostapd/hostapd" "$output/hostapd"
sha256sum "$output/hostapd"
