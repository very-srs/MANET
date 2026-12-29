#!/bin/bash
# Install the exact optional OTS bundle selected when this radio was flashed:
#   install.sh           from the MANET_OTS partition or drive if there is one,
#                        otherwise from the release download the flasher named
#   install.sh --usb     from the MANET_OTS partition or drive only
#   install.sh FOLDER    from an unpacked bundle
set -euo pipefail
umask 077
assets=$(dirname "$(readlink -f "$0")")
pki=/etc/manet/tak-pki
state=/var/lib/manet-ots
bundle=${1:-}
# Written at first boot: the release bundle's URL and SHA-256.
source_file=$state/bundle-source
download=
mount_path=
scratch=
ca_bundle=
cleanup() {
    if [ -n "$ca_bundle" ]; then rm -f -- "$ca_bundle"; fi
    if [ -n "$scratch" ]; then rm -rf -- "$scratch"; fi
    if [ -n "$download" ]; then rm -rf -- "$download"; fi
    if [ -n "$mount_path" ]; then
        if mountpoint -q "$mount_path"; then umount "$mount_path"; fi
        rmdir "$mount_path"
    fi
}
trap cleanup EXIT
# BEGIN media lookup
# The MANET_OTS partition on this radio's own card comes first, so a USB
# drive left attached cannot stand in for it. Otherwise exactly one MANET_OTS
# drive may be attached. blkid -L names only one device, so list them all.
find_media() {
    local disk candidate card=
    local -a others=()
    disk=$(lsblk -dno pkname "$(findmnt -n -o SOURCE /)") || disk=
    for candidate in $(blkid -c /dev/null -t LABEL=MANET_OTS -o device || true); do
        if [ -n "$disk" ] && [ "$(lsblk -dno pkname "$candidate")" = "$disk" ]; then
            card=$candidate
        else
            others+=("$candidate")
        fi
    done
    if [ -n "$card" ]; then
        echo "$card"
    elif [ "${#others[@]}" -eq 1 ]; then
        echo "${others[0]}"
    elif [ "${#others[@]}" -gt 1 ]; then
        echo 'More than one MANET_OTS drive is attached. Leave only one connected and rerun install.sh.' >&2
        return 1
    else
        echo 'OTS media is missing. Insert the MANET_OTS USB drive and rerun install.sh.' >&2
        return 1
    fi
}
# END media lookup
# BEGIN bundle download
# Download the release's bundle and unpack it. The archive is checked before it
# is unpacked, and the files inside again below like any other bundle.
download_bundle() {
    local url=$1 digest=$2 folder=$3 attempt
    if [[ $url != https://github.com/very-srs/MANET/releases/download/v*/manet-ots-arm64.tar ||
          ! $digest =~ ^[a-f0-9]{64}$ ]]; then
        echo "The bundle download in $source_file is not valid." >&2
        return 1
    fi
    # The archive and its unpacked copy, and the 3 GiB asked for below.
    if [ "$(df -Pm "$folder" | awk 'END {print $4}')" -lt 3700 ]; then
        echo 'OpenTAKServer needs about 3.7 GiB free for its download and installation.' >&2
        return 1
    fi
    echo 'Downloading OpenTAKServer (about 500 MB)...'
    # Each attempt goes on where the last one stopped. The clock can be wrong
    # at first boot, so certificate dates do not count there. The checksum does.
    for attempt in 1 2 3 4 5; do
        if curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
                ${MANET_FIRST_BOOT:+--insecure} --connect-timeout 20 --speed-limit 1000 --speed-time 60 --max-time 7200 \
                --continue-at - --output "$folder/bundle.tar" "$url"; then
            break
        fi
        if [ "$attempt" = 5 ]; then
            echo 'Could not download OpenTAKServer.' >&2
            return 1
        fi
        sleep 10
    done
    if ! printf '%s  %s\n' "$digest" "$folder/bundle.tar" | sha256sum -c --status -; then
        echo 'The OpenTAKServer download does not match the release checksum.' >&2
        return 1
    fi
    mkdir "$folder/bundle"
    tar -x --no-same-owner --no-same-permissions -C "$folder/bundle" -f "$folder/bundle.tar"
    rm -f -- "$folder/bundle.tar"
}
# END bundle download
[[ $EUID = 0 ]]
install -d -m 0700 "$state"
exec 9>"$state/install.lock"
flock -w 10 9
expected=$(cat "$pki/ots-bundle.sha256")
host=$(cat "$pki/ots-host")
[[ $expected =~ ^[a-f0-9]{64}$ && $host =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ ]]
if [ -z "$bundle" ]; then
    udevadm settle --timeout=10 || true
    if [ -z "$(blkid -c /dev/null -t LABEL=MANET_OTS -o device)" ] && [ -s "$source_file" ]; then
        rm -rf -- "$state"/download.*
        read -r url digest < "$source_file"
        download=$(mktemp -d "$state/download.XXXXXXXX")
        download_bundle "$url" "$digest" "$download"
        bundle=$download/bundle
    else
        bundle=--usb
    fi
fi
if [ "$bundle" = --usb ]; then
    udevadm settle --timeout=10 || true
    device=$(find_media)
    mount_path=$(mktemp -d /run/manet-ots-media.XXXXXXXX)
    mount -o ro,nodev,nosuid,noexec "$device" "$mount_path"
    bundle=$mount_path
fi
bundle=$(realpath "$bundle")
if [[ $bundle =~ [[:space:]] ]]; then
    echo 'Use an OTS bundle directory without whitespace in its path.' >&2
    exit 1
fi
if ! printf '%s  %s\n' "$expected" "$bundle/SHA256SUMS" | sha256sum -c --status -; then
    echo 'The OTS bundle does not match the one this radio was flashed for.' >&2
    exit 1
fi
(
    cd "$bundle"
    sha256sum -c --strict --quiet SHA256SUMS
)
test "$(cat "$bundle/VERSION")" = "1.8.4-p4:$(dpkg --print-architecture)"
openssl verify -no_check_time -purpose sslserver -verify_hostname "$host" \
    -CAfile "$pki/root.pem" "$pki/ots-server.pem"
test "$(openssl x509 -in "$pki/ots-server.pem" -noout -pubkey)" = \
     "$(openssl pkey -in "$pki/ots-server.key" -pubout)"
available=$(df -Pm "$state" | awk 'END {print $4}')
if [ "$available" -lt 3072 ]; then
    echo 'OpenTAKServer needs at least 3 GiB free for installation and initial state.' >&2
    exit 1
fi

# MANET's firewall gives container bridges their forwarding and NAT, so
# Docker must leave the radio's firewall and forwarding alone. Other engine
# settings are the administrator's. Refuse to restart their daemon.
install -d /etc/docker
if [ -e /etc/docker/daemon.json ]; then
    python3 -I - /etc/docker/daemon.json "$assets/daemon.json" <<'CHECK' || exit 1
import json, sys
current, required = (json.load(open(path)) for path in sys.argv[1:])
missing = sorted(key for key, value in required.items() if current.get(key) != value)
if missing:
    sys.exit('/etc/docker/daemon.json must also set ' +
             ', '.join(f'"{key}": {json.dumps(required[key])}' for key in missing) + '.')
CHECK
elif systemctl is-active --quiet docker.service; then
    echo 'An existing Docker daemon is active. Install the MANET OTS network policy first.' >&2
    exit 1
else
    install -m 0644 "$assets/daemon.json" /etc/docker/daemon.json
fi

# Use only the verified local repository, including during an offline flash.
scratch=$(mktemp -d /run/manet-ots-apt.XXXXXXXX)
chmod 0755 "$scratch"
mkdir "$scratch/lists"
printf 'deb [trusted=yes] file:%s/debs ./\n' "$bundle" > "$scratch/sources.list"
apt_options=(-o "Dir::Etc::sourcelist=$scratch/sources.list"
             -o 'Dir::Etc::sourceparts=-' -o "Dir::State::lists=$scratch/lists")
apt-get "${apt_options[@]}" update
DEBIAN_FRONTEND=noninteractive apt-get "${apt_options[@]}" install -y --no-install-recommends docker.io docker-cli docker-compose
systemctl enable --now docker.service
docker load --input "$bundle/images.tar.gz"
for image in manet-ots:1.8.4-p4 manet-ots-postgis:18-3.6 manet-ots-rabbitmq:4 manet-ots-proxy:1.8.4-p3; do
    test "$(docker image inspect --format '{{.Architecture}}' "$image")" = "$(dpkg --print-architecture)"
done

leaf_dir=$state/identity/certs/opentakserver
install -d -m 0700 "$leaf_dir" "$state/app"
ca_bundle=$(mktemp "$state/identity/.ca.XXXXXXXX")
cat "$pki/root.pem" > "$ca_bundle"
mv -T "$ca_bundle" "$state/identity/ca.pem"
ca_bundle=
install -m 0600 "$pki/ots-server.pem" "$leaf_dir/opentakserver.pem"
install -m 0600 "$pki/ots-server.key" "$leaf_dir/opentakserver.nopass.key"
# Staging stays outside app/, which a copy would count as this radio's data.
rm -f -- "$state"/.config.*
if [ ! -e "$state/app/config.yml" ]; then
    config=$(mktemp "$state/.config.XXXXXXXX")
    printf '{"OTS_ENABLE_PLUGINS":false,"OTS_NODE_ID":"%s","SECRET_KEY":"%s","SECURITY_PASSWORD_SALT":"%s"}\n' \
        "$(openssl rand -hex 16)" "$(openssl rand -hex 32)" "$(openssl rand -hex 32)" > "$config"
    # A copy may replace these settings only while they are still the
    # installer's. Record their digest before they become the settings.
    sha256sum "$config" | cut -d' ' -f1 > "$state/installer-config.sha256"
    sync -f "$state/installer-config.sha256"
    mv -T "$config" "$state/app/config.yml"
fi
if [ ! -e "$state/compose.env" ]; then
    envfile=$(mktemp "$state/.compose.XXXXXXXX")
    {
        printf 'OTS_STATE=%s\nOTS_RUNTIME=/run/manet-ots\n' "$state"
        printf 'OTS_DB_PASSWORD=%s\n' "$(openssl rand -hex 24)"
    } > "$envfile"
    if ! docker compose --env-file "$envfile" -f "$assets/compose.yml" config --quiet; then
        rm -f -- "$envfile"
        exit 1
    fi
    mv -T "$envfile" "$state/compose.env"
else
    docker compose --env-file "$state/compose.env" -f "$assets/compose.yml" config --quiet
fi
systemctl daemon-reload
# Other radios check, copy and send their phone issuer through this peer socket.
# It binds to br0, which may not exist yet during first boot.
systemctl enable manet-ots-peer.socket
systemctl start --no-block manet-ots-peer.socket
echo "OpenTAKServer is ready for $host. Choose the host in the web admin page."
