#!/bin/bash
# Pack an OTS bundle folder made by MANET/share/manet/ots/build-bundle.sh as
# the release file manet-ots-arm64.tar, with its checksum beside it.
set -euo pipefail
bundle=${1:?usage: pack-ots-bundle.sh BUNDLE-FOLDER [OUTPUT-FOLDER]}
output=${2:-$(dirname "$(readlink -f "$0")")/../install_packages}
name=manet-ots-arm64.tar
(cd "$bundle" && sha256sum -c --strict --quiet SHA256SUMS)
if [[ $(cat "$bundle/VERSION") != *:arm64 ]]; then
    echo 'The release carries the arm64 bundle.' >&2
    exit 1
fi
mkdir -p "$output"
# The same bundle always gives the same archive.
{ echo SHA256SUMS; cut -c67- "$bundle/SHA256SUMS"; } |
    tar --owner=0 --group=0 --numeric-owner --mode=0644 --mtime=@0 \
        -C "$bundle" --files-from=- -cf "$output/$name.partial"
mv -T "$output/$name.partial" "$output/$name"
(cd "$output" && sha256sum "$name" > "$name.sha256")
echo "$output/$name"
