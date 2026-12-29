#!/bin/bash
# Build the optional first-boot payload. Output can be copied to a MANET_OTS USB drive.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
output=${1:?usage: build-bundle.sh /absolute/new/output-directory [arm64|amd64]}
arch=${2:-arm64}
if [[ $output != /* || -e $output || ( $arch != arm64 && $arch != amd64 ) ]]; then
    echo 'Use a new absolute output directory and the arm64 or amd64 architecture.' >&2
    exit 1
fi
platform=linux/$arch
debian=debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0
if [ "$arch" = arm64 ]; then
    pg=233a16b341b0f4f56702067f3aca58c196bdba9040f950b30f9c12502a8d0694
    rabbit=c2e83ba9da1ac465258f1da0a8e74a335b6e33a31d6c1e94c78ac13f6008a545
    nginx=0479a5870f142f22fef1c11983253f4dee7fb63ed3e5483e751950493cd7812d
else
    pg=c906ec3c70e9b0b718f8073ec997ea469158c64c38e6528ddcacfe087aaf9b55
    rabbit=3d0c32a14c641313aef673cbc6fa8b3fd88ba60936a807dbc21d2c328049c48c
    nginx=54845972134f849c623fe5cfbedee7e1d35a5708c84a4f36bf9471a9b7aa673d
fi
mkdir "$output"
mkdir "$output/debs"
docker run --rm -v "$output/debs:/out" "$debian" sh -eu -c '
    apt-get update
    apt-get install -y --no-install-recommends apt-utils
    touch /tmp/empty-status
    apt-get -o "APT::Architecture=$1" -o "APT::Architectures=$1" update
    apt-get -o "APT::Architecture=$1" -o "APT::Architectures=$1" \
        -o Dir::State::status=/tmp/empty-status -o Dir::Cache::archives=/out \
        --download-only install -y --no-install-recommends docker.io docker-cli docker-compose
    cd /out
    apt-ftparchive packages . > Packages
    chown "$2:$3" Packages ./*.deb
    rm -rf partial lock
' sh "$arch" "$(id -u)" "$(id -g)"
docker build --platform "$platform" --target ots --tag manet-ots:1.8.4-p4 .
docker build --platform "$platform" --target proxy --build-arg "PROXY_BASE=nginx:alpine@sha256:$nginx" \
    --tag manet-ots-proxy:1.8.4-p3 .
pull() {
    docker pull --platform "$platform" "$1"
    docker tag "$1" "$2"
    test "$(docker image inspect --format '{{.Architecture}}' "$2")" = "$arch"
}
pull "ghcr.io/cargosense/postgis:18-3.6-alpine@sha256:$pg" manet-ots-postgis:18-3.6
pull "rabbitmq:4-alpine@sha256:$rabbit" manet-ots-rabbitmq:4
for image in manet-ots:1.8.4-p4 manet-ots-proxy:1.8.4-p3; do
    test "$(docker image inspect --format '{{.Architecture}}' "$image")" = "$arch"
done
docker save manet-ots:1.8.4-p4 manet-ots-postgis:18-3.6 manet-ots-rabbitmq:4 manet-ots-proxy:1.8.4-p3 |
    gzip -1 > "$output/images.tar.gz"
(
    cd "$output"
    printf '%s\n' "1.8.4-p4:$arch" > VERSION
    sha256sum VERSION images.tar.gz debs/Packages debs/*.deb > SHA256SUMS.partial
    mv -T SHA256SUMS.partial SHA256SUMS
    printf 'Provisioning digest (SHA-256 of SHA256SUMS)\n'
    sha256sum SHA256SUMS
)
