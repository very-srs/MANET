#!/bin/bash
#
#  A script to image new mesh radio nodes
set -e

# --- Configuration ---
TEMPLATE_FILE="firstrun.sh.template"  # these template files are the device setup scripts to be written/modified
ROCK3A_TEMPLATE="rock3a-provision.sh.template"
TEMP_SCRIPT_FILE=$(mktemp)

# Armbian imgage source, does need to be updated from time to time as it ages out
ARMBIAN_IMAGE_URL="https://fi.mirror.armbian.de/dl/rock-3a/archive/Armbian_26.2.1_Rock-3a_trixie_vendor_6.1.115_minimal.img.xz"
ARMBIAN_IMAGE_FILENAME="Armbian_26.2.1_Rock-3a_trixie_vendor_6.1.115_minimal.img"
ARMBIAN_IMAGE=""  # Will be set by acquire_armbian_image function
CONFIG_DIR=".mesh-configs"  # legacy settings beside the flasher
MESH_PROFILE_DIR="${MANET_MESH_PROFILE_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/manet/meshes}"
MESH_PROFILE=
MESH_PROFILE_STAGE=
MESH_CA_PASSWORD=
OTS_HOST=
OTS_BUNDLE_HASH=
TEMP_PROVISION_SCRIPT=

# Operator-supplied setup scripts. Anything dropped in here is baked into the
# generated firstrun.sh and runs once on the node after radio-setup finishes.
# See additional-scripts/README.md.
ADDITIONAL_SCRIPTS_DIR="additional-scripts"
ADDITIONAL_SCRIPTS=()          # filled by validate_additional_scripts
ADDITIONAL_SCRIPTS_BYTES=0
# Warn above the first, refuse above the second. Neither is a limit imposed by
# rpi-imager or by FAT32 -- the boot partition has ~512 MB and bash parses a
# multi-MB script without complaint. They exist because the whole generated
# file is held in memory as one string by both flashers, and because a payload
# this large almost always wants to be fetched by the script at run time
# instead: the node has proven internet before these ever run.
# The line both templates carry, which the block replaces. An anchor rather
# than a plain append because neither template runs off the end: firstrun.sh
# has trailing completion echoes and rock3a-provision.sh ends with `reboot`, so
# anything tacked on after the last line would never execute.
ADDITIONAL_SCRIPTS_ANCHOR="# >>> MANET_ADDITIONAL_SCRIPTS <<<"
# Interpreters present on a stock provisioned node (Debian 13). A script whose
# shebang names anything else is still embedded -- an earlier script may well
# install it -- but the operator is told, because the alternative is a script
# that fails at first boot with a bare exit 127.
ADDITIONAL_SCRIPTS_NODE_INTERPRETERS="sh bash dash python python3 perl lua awk mawk"
ADDITIONAL_SCRIPTS_WARN_BYTES=262144      # 256 KB
ADDITIONAL_SCRIPTS_MAX_BYTES=2097152      # 2 MB

# RPI OS image URL. rpi-imager will download and cache this.
PI_OS_IMAGE_URL="https://downloads.raspberrypi.com/raspios_lite_arm64/images/raspios_lite_arm64-2025-10-02/2025-10-01-raspios-trixie-arm64-lite.img.xz"

# The launcher supplies a verified release manifest and keeps user files here.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
declare -A FLASH_TARGET_IDS=()
: "${MANET_RELEASE_FILE:?Start this through flash-a-radio.sh}"
: "${MANET_FLASHER_WORK:?Start this through flash-a-radio.sh}"
TEMPLATE_FILE="$SCRIPT_DIR/firstrun.sh.template"
ROCK3A_TEMPLATE="$SCRIPT_DIR/rock3a-provision.sh.template"
cd "$MANET_FLASHER_WORK"

# An offline kit carries the same image file, verified by the launcher.
if [ -n "${MANET_OS_IMAGE:-}" ]; then
    if [ "${MANET_OS_IMAGE##*/}" != "${PI_OS_IMAGE_URL##*/}" ]; then
        echo "ERROR: The offline kit holds a different Raspberry Pi OS image than this flasher writes." >&2
        exit 1
    fi
    PI_OS_IMAGE_URL="$MANET_OS_IMAGE"
fi

fetch_url() {
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL --connect-timeout 15 --max-time 120 -o "$2" "$1"
    else
        wget -q --timeout=30 --tries=2 -O "$2" "$1"
    fi
}

prepare_release() {
    local board="$HARDWARE_MODEL" values
    [ "$board" != rpi4 ] || board=cm4
    values=$(python3 "$SCRIPT_DIR/prepare-release.py" "$MANET_RELEASE_FILE" "$board") || return 1
    mapfile -t release_values <<< "$values"
    RELEASE_VERSION="${release_values[0]}"
    INSTALL_URL="${release_values[1]}"
    INSTALL_SHA256="${release_values[2]}"
    OFFLINE_URL="${release_values[3]:-}"
    OFFLINE_SHA256="${release_values[4]:-}"
    OTS_URL="${release_values[5]:-}"
    OTS_SHA256="${release_values[6]:-}"
    OTS_SUMS_SHA256="${release_values[7]:-}"
    OTS_VERSION="${release_values[8]:-}"
}

# --- Offline setup ---------------------------------------------------------
# With --offline, or when run from an offline kit, every card carries the
# pinned install package and the release's offline bundle (Debian packages,
# yq, and MediaMTX), so the radio sets itself up without internet. A connected
# run keeps one verified copy of each in packages/ and reuses it until the
# release changes. A kit run takes both from the kit and uses no network.
# Without the option nothing here runs and first boot downloads as before.
OFFLINE="${MANET_OFFLINE:-0}"
KIT_DIR="${MANET_KIT_DIR:-}"
OFFLINE_FILE_DIR="packages"
OFFLINE_FILES=()
# The templates' __OFFLINE_SHA256__: empty unless this run is offline.
OFFLINE_TOKEN=""

# Find or download one release file and check its digest. Sets RELEASE_FILE.
fetch_release_file() {
    local url="$1" digest="$2" name="${1##*/}" file
    RELEASE_FILE=""
    if [ -n "$KIT_DIR" ]; then
        file="$KIT_DIR/$name"
        if ! printf '%s  %s\n' "$digest" "$file" | sha256sum -c --status - 2>/dev/null; then
            echo "ERROR: $name in the offline kit is missing or damaged. Make the kit again." >&2
            return 1
        fi
        RELEASE_FILE="$file"
        return 0
    fi
    file="$OFFLINE_FILE_DIR/$name"
    if [ -f "$file" ] && printf '%s  %s\n' "$digest" "$file" | sha256sum -c --status -; then
        echo "$name for release $RELEASE_VERSION is already in $OFFLINE_FILE_DIR/."
        RELEASE_FILE="$PWD/$file"
        return 0
    fi
    mkdir -p "$OFFLINE_FILE_DIR" || return 1
    echo "Downloading $name for release $RELEASE_VERSION..."
    if ! curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
            --connect-timeout 15 --max-time 1800 --retry 2 \
            --output "$file.partial" "$url"; then
        rm -f "$file.partial"
        echo "ERROR: Could not download $url" >&2
        return 1
    fi
    if ! printf '%s  %s\n' "$digest" "$file.partial" | sha256sum -c --status -; then
        rm -f "$file.partial"
        echo "ERROR: The downloaded $name does not match the release checksum." >&2
        return 1
    fi
    mv -f "$file.partial" "$file" || return 1
    RELEASE_FILE="$PWD/$file"
}

# Gather the install package and the offline bundle. Sets OFFLINE_FILES, each
# entry "<sha256> <path>", and OFFLINE_TOKEN.
prepare_offline_files() {
    if [ -z "$OFFLINE_URL" ]; then
        echo "ERROR: Release $RELEASE_VERSION has no offline bundle for this board." >&2
        return 1
    fi
    OFFLINE_FILES=()
    fetch_release_file "$INSTALL_URL" "$INSTALL_SHA256" || return 1
    OFFLINE_FILES+=("$INSTALL_SHA256 $RELEASE_FILE")
    fetch_release_file "$OFFLINE_URL" "$OFFLINE_SHA256" || return 1
    OFFLINE_FILES+=("$OFFLINE_SHA256 $RELEASE_FILE")
    OFFLINE_TOKEN="$OFFLINE_SHA256"
}

# Copy files to the boot partition of a card rpi-imager has just written. Each
# argument after the device is "<sha256> <path>", and each copy is checked
# against its digest on the card. The automount hold keeps the desktop off the
# card meanwhile. Either every file lands or none is left behind. On failure
# the reason goes to stderr.
copy_files_to_card() {
    local target="$1" part mnt need avail entry file name i rc=0
    local -a files=() digests=()
    shift
    for entry in "$@"; do
        digests+=("${entry%% *}")
        files+=("${entry#* }")
    done
    sudo blockdev --rereadpt "$target" 2>/dev/null || true
    sudo udevadm settle --timeout=10 2>/dev/null || true
    part=$(lsblk -lnpo NAME,TYPE "$target" 2>/dev/null | awk '$2 == "part" { print $1; exit }')
    if [ -z "$part" ] || [ "$(sudo blkid -o value -s TYPE "$part" 2>/dev/null)" != vfat ]; then
        echo "The card's boot partition is not available. rpi-imager may have ejected it." >&2
        return 1
    fi
    mnt=$(mktemp -d) || return 1
    if ! sudo mount -t vfat -o nosuid,nodev,noexec "$part" "$mnt"; then
        rmdir "$mnt"
        echo "Could not mount the card's boot partition $part." >&2
        return 1
    fi
    # Room for the files, plus the kernel files first boot adds beside them.
    need=$(( 32 * 1024 * 1024 ))
    for file in "${files[@]}"; do
        need=$(( need + $(stat -c %s "$file") ))
    done
    avail=$(df -B1 --output=avail "$mnt" | tail -1 | tr -d ' ')
    if [ "${avail:-0}" -lt "$need" ]; then
        echo "The card's boot partition has too little free space for the offline files." >&2
        rc=1
    else
        for i in "${!files[@]}"; do
            name="${files[$i]##*/}"
            if ! sudo cp "${files[$i]}" "$mnt/$name.partial" ||
               ! sudo mv -f "$mnt/$name.partial" "$mnt/$name"; then
                echo "Could not copy $name to the card." >&2
                rc=1
                break
            fi
            # Catches a source replaced since it was checked, such as by
            # another flasher sharing packages/.
            if ! printf '%s  %s\n' "${digests[$i]}" "$mnt/$name" | sudo sha256sum -c --status -; then
                echo "$name on the card does not match the release checksum." >&2
                rc=1
                break
            fi
        done
        if [ "$rc" -ne 0 ]; then
            for file in "${files[@]}"; do
                sudo rm -f "$mnt/${file##*/}.partial" "$mnt/${file##*/}"
            done
        fi
    fi
    sudo umount "$mnt" || rc=1
    rmdir "$mnt" 2>/dev/null || true
    return $rc
}

# --- OpenTAKServer on an offline card --------------------------------------
# The release carries the OTS bundle (about 500 MB). An ordinary flash has the
# radio download it at first boot. It does not fit in the boot partition, so
# an offline flash puts it in a FAT32 partition labelled MANET_OTS at the end
# of the card. First boot grows root up to it, installs OTS from it, then
# deletes it and grows root to the end of the card. See "card root growth" in
# firstrun.sh.template. An offline flash takes the bundle from the folder
# MANET_OTS_BUNDLE names, from ots-bundle in the offline kit, or downloads the
# release's once and keeps it unpacked in packages/.
OTS_BUNDLE_DIR="${MANET_OTS_BUNDLE:-}"
OTS_BUNDLE_CHECKED=""
# Root keeps at least 8 GiB in front of the partition: the system, MANET, and
# the 3 GiB the OTS installer asks for.
OTS_ROOT_MIN_SECTORS=$(( 8 * 1024 * 1024 * 2 ))
# The pinned Raspberry Pi OS image starts root at 520 MiB.
PI_OS_ROOT_START_SECTORS=$(( 520 * 2048 ))

# Check the bundle once per run and set OTS_BUNDLE_HASH to its digest, the
# SHA-256 of its SHA256SUMS, which the radio checks again before installing.
check_ots_bundle() {
    local dir="$OTS_BUNDLE_DIR" file version
    if [ -n "$OTS_BUNDLE_CHECKED" ]; then
        OTS_BUNDLE_HASH="$OTS_BUNDLE_CHECKED"
        return 0
    fi
    if [ -z "$dir" ] || [ ! -f "$dir/SHA256SUMS" ]; then
        echo "ERROR: Offline setup with OpenTAKServer needs an OTS bundle with SHA256SUMS, in the kit's ots-bundle folder or the folder MANET_OTS_BUNDLE names." >&2
        return 1
    fi
    if [ ! -s "$dir/SHA256SUMS" ]; then
        echo "ERROR: The OTS bundle's SHA256SUMS is empty." >&2
        return 1
    fi
    for file in VERSION images.tar.gz debs/Packages; do
        if ! awk -v file="$file" 'substr($0, 67) == file { found = 1 } END { exit !found }' "$dir/SHA256SUMS"; then
            echo "ERROR: The OTS bundle's SHA256SUMS does not list $file." >&2
            return 1
        fi
    done
    if ! sudo sh -c 'command -v sfdisk && command -v partx && command -v mkfs.vfat' >/dev/null; then
        echo "ERROR: Putting OpenTAKServer on the card needs sfdisk, partx and mkfs.vfat (util-linux, fdisk and dosfstools)." >&2
        return 1
    fi
    echo "Checking the OTS bundle in $dir..."
    if ! (cd "$dir" && sha256sum -c --strict --quiet SHA256SUMS); then
        echo "ERROR: The OTS bundle in $dir is damaged. Build or copy it again." >&2
        return 1
    fi
    if ! version=$(cat "$dir/VERSION") || [[ ! $version =~ ^[A-Za-z0-9][A-Za-z0-9._+~-]*:arm64$ ]]; then
        echo "ERROR: The OTS bundle's VERSION must have the form <version>:arm64." >&2
        return 1
    fi
    # The installer on the radio takes only the version it was made for.
    if [ -n "${OTS_VERSION:-}" ] && [ "$version" != "$OTS_VERSION:arm64" ]; then
        echo "ERROR: The OTS bundle in $dir is version ${version%:arm64}. MANET $RELEASE_VERSION needs $OTS_VERSION." >&2
        return 1
    fi
    OTS_BUNDLE_CHECKED=$(sha256sum "$dir/SHA256SUMS" | cut -d' ' -f1)
    OTS_BUNDLE_HASH="$OTS_BUNDLE_CHECKED"
}

# Download the release's bundle and unpack it, unless it is already there.
fetch_ots_bundle() {
    local dir="$PWD/$OFFLINE_FILE_DIR/ots-bundle"
    if [ -n "$KIT_DIR" ]; then
        # A kit folder used for several releases can hold an older bundle.
        if ! printf '%s  %s\n' "$OTS_SUMS_SHA256" "$KIT_DIR/ots-bundle/SHA256SUMS" |
                sha256sum -c --status - 2>/dev/null; then
            echo "ERROR: The offline kit does not hold the OpenTAKServer bundle of release $RELEASE_VERSION. Make the kit again." >&2
            return 1
        fi
        OTS_BUNDLE_DIR="$KIT_DIR/ots-bundle"
        return 0
    fi
    if ! printf '%s  %s\n' "$OTS_SUMS_SHA256" "$dir/SHA256SUMS" | sha256sum -c --status - 2>/dev/null ||
       ! (cd "$dir" && sha256sum -c --strict --status SHA256SUMS); then
        fetch_release_file "$OTS_URL" "$OTS_SHA256" || return 1
        echo "Unpacking the OpenTAKServer bundle..."
        rm -rf -- "$dir" "$dir.partial"
        mkdir "$dir.partial" && tar -x -C "$dir.partial" -f "$RELEASE_FILE" &&
            mv -T "$dir.partial" "$dir" || return 1
        rm -f -- "$RELEASE_FILE"
    fi
    OTS_BUNDLE_DIR="$dir"
}

# Set OTS_BUNDLE_HASH, which the radio's certificates name, for the bundle this
# radio gets. An offline flash also gathers and checks that bundle.
prepare_ots_bundle() {
    [ -n "$OTS_HOST" ] || return 0
    if [ "$OFFLINE" = 1 ] && [ -n "$OTS_BUNDLE_DIR" ]; then
        check_ots_bundle
        return
    fi
    if [ -z "$OTS_URL" ] || [ -z "$OTS_SUMS_SHA256" ]; then
        echo "ERROR: Release $RELEASE_VERSION does not include OpenTAKServer. Use a newer release, or answer no to it." >&2
        return 1
    fi
    if [ "$OFFLINE" = 1 ]; then
        fetch_ots_bundle && check_ots_bundle
        return
    fi
    OTS_BUNDLE_HASH="$OTS_SUMS_SHA256"
}

# Print a value of the release's download, unless this radio gets another
# bundle. The radio could not use the download in its place.
ots_download() {
    [ "$OTS_BUNDLE_HASH" != "$OTS_SUMS_SHA256" ] || printf '%s' "$1"
}

ots_bundle_files() {
    printf '%s\n' SHA256SUMS
    cut -c67- -- "$OTS_BUNDLE_DIR/SHA256SUMS"
}

ots_partition_size_sectors() {
    local file file_bytes bytes=0
    while IFS= read -r file; do
        file_bytes=$(stat -c %s -- "$OTS_BUNDLE_DIR/$file") || return 1
        bytes=$(( bytes + file_bytes ))
    done <<< "$1"
    # FAT32 overhead and cluster slack, rounded up to whole MiB.
    echo $(( (bytes + bytes / 20 + 33 * 1024 * 1024 - 1) / (1024 * 1024) * 2048 ))
}

check_ots_card_size() {
    local target="$1" files size sectors
    files=$(ots_bundle_files) && size=$(ots_partition_size_sectors "$files") &&
        sectors=$(sudo blockdev --getsz "$target") || return 1
    if [ "$sectors" -lt $(( PI_OS_ROOT_START_SECTORS + OTS_ROOT_MIN_SECTORS + size )) ]; then
        echo "The card is too small for OpenTAKServer. Use one of 16 GB or more." >&2
        return 1
    fi
}

# Add the MANET_OTS partition to a card rpi-imager has just written and copy
# the checked bundle onto it. On failure the partition is deleted again and
# the reason goes to stderr.
add_ots_partition() {
    local target="$1" dir="$OTS_BUNDLE_DIR" file files size sectors start root_start table
    local part="" candidate mnt rc=0 prefix="$1"
    [[ $prefix =~ [0-9]$ ]] && prefix+=p
    if ! table=$(sudo sfdisk -d "$target") || ! root_start=$(awk -F'[=,]' -v prefix="$prefix" '
        /^[^[:space:]]+[[:space:]]+:[[:space:]]+start=/ {
            count++
            split($1, fields, /[[:space:]]+/)
            if (fields[1] == prefix "1") boot = 1
            if (fields[1] == prefix "2") root = $2 + 0
        }
        END { if (count != 2 || !boot || !root) exit 1; print root }
    ' <<< "$table"); then
        echo "Could not add MANET_OTS: the imaged card must have exactly two partitions, boot and root." >&2
        return 1
    fi
    files=$(ots_bundle_files) && size=$(ots_partition_size_sectors "$files") || return 1
    sectors=$(sudo blockdev --getsz "$target") || return 1
    start=$(( (sectors - size) / 2048 * 2048 ))
    if [ $(( start - root_start )) -lt "$OTS_ROOT_MIN_SECTORS" ]; then
        echo "The card is too small for OpenTAKServer. Use one of 16 GB or more." >&2
        return 1
    fi
    if ! printf 'start=%s, size=%s, type=c\n' "$start" "$size" | sudo sfdisk --append --quiet "$target"; then
        echo "Could not add the MANET_OTS partition to the card." >&2
        return 1
    fi
    sudo udevadm settle --timeout=10 2>/dev/null || true
    for candidate in $(lsblk -lnpo NAME,TYPE "$target" | awk '$2 == "part" { print $1 }'); do
        [ "$(cat "/sys/class/block/${candidate##*/}/partition" 2>/dev/null)" = 3 ] && part="$candidate"
    done
    mnt=$(mktemp -d) || rc=1
    if [ "$rc" -eq 0 ] && { [ -z "$part" ] || ! sudo mkfs.vfat -F 32 -n MANET_OTS "$part" >/dev/null ||
            ! sudo mount -t vfat -o nosuid,nodev,noexec "$part" "$mnt"; }; then
        echo "Could not format the MANET_OTS partition." >&2
        rc=1
    elif [ "$rc" -eq 0 ]; then
        echo "Copying the OTS bundle to the card..."
        while IFS= read -r file; do
            if ! sudo install -D -m 0644 "$dir/$file" "$mnt/$file"; then
                echo "Could not copy $file to the card." >&2
                rc=1
                break
            fi
        done <<< "$files"
        sudo umount "$mnt" || rc=1
        # Remounting reads the copy back from the card, not the page cache.
        if [ "$rc" -eq 0 ]; then
            if ! sudo mount -t vfat -o ro,nosuid,nodev,noexec,umask=0022 "$part" "$mnt"; then
                rc=1
            else
                if ! (cd "$mnt" && sha256sum -c --strict --quiet SHA256SUMS) ||
                   [ "$(sha256sum "$mnt/SHA256SUMS" | cut -d' ' -f1)" != "$OTS_BUNDLE_CHECKED" ]; then
                    echo "The OTS bundle on the card does not match its checksums." >&2
                    rc=1
                fi
                sudo umount "$mnt" || rc=1
            fi
        fi
    fi
    rmdir "$mnt" 2>/dev/null || true
    if [ "$rc" -ne 0 ]; then
        sudo sfdisk --delete --quiet "$target" 3 2>/dev/null || true
    fi
    return $rc
}

# --- Dependencies ----------------------------------------------------------
# One place that knows what this script needs, which package provides it, and
# how to install it here. The checks used to be scattered through the file, so
# a missing tool surfaced halfway through the questions, after the operator had
# already typed a mesh key.

PKG_MGR=""          # apt | dnf | pacman | zypper | apk | ""

# --- rpi-imager ------------------------------------------------------------
# The flasher passes --first-run-script, which is how the mesh setup script
# reaches the card. Builds older than 1.8 do not have that option and fail with
# "Unknown option 'first-run-script'" *after* writing the image, leaving a card
# that boots stock Raspberry Pi OS and never becomes a mesh node. Ubuntu 22.04
# still ships 1.7.2.
#
# Offline setup also copies files onto the card after the imager has written
# it. The imager ejects the card when it finishes unless it is given
# --disable-eject, which 1.9.0 added, so offline setup needs 1.9 or later.
#
# Rather than install over whatever the system has, a usable copy is found in
# this order and the first match wins:
#
#   1. a copy this flasher unpacked earlier, if it is newer than the system one
#   2. the system rpi-imager, if it works for this run
#   3. the package manager, when it offers a new enough version
#   4. the AppImage pinned in flasher-tools.json, from the offline kit when
#      there is one and downloaded otherwise, checked and unpacked for this
#      flasher
#
# Nothing here replaces a working system install. That is deliberate: doing so
# once cost a working machine its imager.
RPI_IMAGER_MIN_VERSION="1.8.0"
RPI_IMAGER_OFFLINE_MIN_VERSION="1.9.0"
FLASHER_TOOLS_FILE="$SCRIPT_DIR/flasher-tools.json"
# An unpacked imager holds symbolic links, which a FAT32 USB stick cannot
# store, so a kit run unpacks into this computer's cache instead of the kit.
if [ -n "$KIT_DIR" ]; then
    RPI_IMAGER_LOCAL_DIR="${XDG_CACHE_HOME:-$HOME/.cache}/manet-flasher/imager"
else
    RPI_IMAGER_LOCAL_DIR="$PWD/imager"
fi
RPI_IMAGER_CMD=""

local_imager_path() { printf '%s' "$RPI_IMAGER_LOCAL_DIR/squashfs-root/AppRun"; }

# The oldest rpi-imager this run can use.
imager_need() {
    if [ "$OFFLINE" = 1 ]; then echo "$RPI_IMAGER_OFFLINE_MIN_VERSION"; else echo "$RPI_IMAGER_MIN_VERSION"; fi
}

# Run an imager to ask it something, never to write: no device is given. Its
# output goes to stdout whatever it exits with. 2.x registers a URL handler
# naming whichever copy answered, so it gets a throwaway data folder for that.
imager_ask() {
    local data
    data=$(mktemp -d 2>/dev/null) || data=""
    QT_QPA_PLATFORM=offscreen XDG_DATA_HOME="${data:-${XDG_DATA_HOME:-}}" "$@" 2>&1 || true
    [ -z "$data" ] || rm -rf "$data"
}

# Two formats are in the wild and both print on stderr:
#   rpi-imager version 1.7.2        (1.x)
#   Raspberry Pi Imager v2.0.11.1   (2.x)
imager_version_of() {
    [ -x "$1" ] || return 1
    imager_ask "$1" --version \
        | sed -n -E 's/.*[Vv]ersion[[:space:]]+([0-9][0-9.]*).*/\1/p;s/.*[[:space:]]v([0-9]+\.[0-9][0-9.]*).*/\1/p' \
        | head -1
}

# Whether the imager takes --disable-eject. Older builds reject it as an
# unknown option.
imager_keeps_card() {
    ! imager_ask "$1" --cli --disable-eject --first-run-script /dev/null \
        | grep -qi "unknown option.*disable-eject"
}

# usable | too-old | ejects | broken, for this run. Asks the binary instead of
# trusting a version, because a package built for a newer distribution than
# the host dies in the dynamic loader before parsing arguments, which a
# version check reads as fine. "ejects" is an imager that would do for a
# normal flash but not for offline setup.
imager_state_of() {
    local bin="$1" out
    [ -n "$bin" ] && [ -x "$bin" ] || { echo broken; return; }
    out=$(imager_ask "$bin" --cli --first-run-script /dev/null)
    if printf '%s' "$out" | grep -qi "unknown option.*first-run-script"; then echo too-old; return; fi
    if printf '%s' "$out" | grep -qiE 'error while loading shared|cannot open shared object|not found \(required by|version .GLIBC'; then
        echo broken; return
    fi
    if [ "$OFFLINE" = 1 ] && ! imager_keeps_card "$bin"; then echo ejects; return; fi
    echo usable
}

# Offline setup copies the offline files onto the card after the imager
# finishes, so the imager is told to leave the card attached. Sets
# RPI_IMAGER_ARGS.
RPI_IMAGER_ARGS=()
choose_imager_eject_args() {
    RPI_IMAGER_ARGS=()
    if imager_keeps_card "$RPI_IMAGER_CMD"; then RPI_IMAGER_ARGS=(--disable-eject); fi
}

version_ge() { [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -1)" = "$2" ]; }

pkg_candidate_version() {
    case "$PKG_MGR" in
        apt) apt-cache policy "$1" 2>/dev/null \
                 | sed -n 's/^[[:space:]]*Candidate:[[:space:]]*\([0-9][0-9.]*\).*/\1/p' | head -1 ;;
        dnf) dnf -q info "$1" 2>/dev/null \
                 | sed -n 's/^Version[[:space:]]*:[[:space:]]*\([0-9][0-9.]*\).*/\1/p' | head -1 ;;
        *)   echo "" ;;
    esac
}

# One file from flasher-tools.json, as "name url sha256 version", for a tool
# and platform such as "rpi-imager linux-x86_64". Prints nothing if there is
# none.
tool_pin() {
    python3 -I - "$FLASHER_TOOLS_FILE" "$1" "$2" 2>/dev/null <<'PY'
import json, sys
for item in json.load(open(sys.argv[1]))["files"]:
    if item["tool"] == sys.argv[2] and item["platform"] == sys.argv[3]:
        print(item["name"], item["url"], item["sha256"], item["version"])
        break
PY
}

imager_platform() {
    case "$(uname -m)" in
        x86_64|amd64)  echo linux-x86_64 ;;
        aarch64|arm64) echo linux-aarch64 ;;
    esac
}

# Put the pinned AppImage in RPI_IMAGER_LOCAL_DIR: the copy in the offline kit,
# or a download. Either way it must match flasher-tools.json. Unpacking costs
# about 110 MB once and means every later flash starts immediately, with no
# FUSE and no root needed to set it up.
install_imager() {
    local pin name url sha version dest tmp
    pin=$(tool_pin rpi-imager "$(imager_platform)")
    if [ -z "$pin" ]; then
        echo "  Raspberry Pi publishes rpi-imager AppImages for x86_64 and aarch64 only, and this is $(uname -m)."
        echo "  Install rpi-imager $(imager_need) or newer from your distribution,"
        echo "  or from Flathub: flatpak install flathub org.raspberrypi.rpi-imager"
        return 1
    fi
    read -r name url sha version <<< "$pin"

    dest="$RPI_IMAGER_LOCAL_DIR"
    rm -rf "$dest"
    mkdir -p "$dest" || { echo "  Could not create $dest"; return 1; }

    tmp="$dest/imager.AppImage"
    if [ -n "$KIT_DIR" ]; then
        if ! cp "$KIT_DIR/tools/$name" "$tmp" 2>/dev/null; then
            echo "  The offline kit has no tools/$name. Make the kit again."
            rm -rf "$dest"; return 1
        fi
    else
        echo "  Downloading rpi-imager $version from GitHub (about 35 MB)..."
        if ! fetch_url "$url" "$tmp"; then
            echo "  Download failed. Check the network, or install rpi-imager yourself."
            rm -rf "$dest"; return 1
        fi
    fi
    if ! printf '%s  %s\n' "$sha" "$tmp" | sha256sum -c --status - 2>/dev/null; then
        echo "  $name does not match its checksum.$([ -z "$KIT_DIR" ] || echo ' Make the kit again.')"
        rm -rf "$dest"; return 1
    fi
    chmod +x "$tmp"

    echo "  Unpacking rpi-imager $version into $dest..."
    ( cd "$dest" && ./imager.AppImage --appimage-extract >/dev/null 2>&1 ) || {
        echo "  Could not unpack it."
        rm -rf "$dest"; return 1
    }
    rm -f "$tmp"

    if [ "$(imager_state_of "$(local_imager_path)")" != usable ]; then
        echo "  rpi-imager $version does not work on this computer."
        rm -rf "$dest"; return 1
    fi
    echo "  rpi-imager $version is ready."
    return 0
}

# Decide which rpi-imager this run will use. Sets RPI_IMAGER_CMD.
resolve_rpi_imager() {
    local sys_bin sys_state="" sys_ver="" loc_bin loc_state="" loc_ver="" cand need

    need=$(imager_need)
    sys_bin="$(command -v rpi-imager 2>/dev/null || true)"
    [ -n "$sys_bin" ] && { sys_state="$(imager_state_of "$sys_bin")"; sys_ver="$(imager_version_of "$sys_bin")"; }

    loc_bin="$(local_imager_path)"
    [ -x "$loc_bin" ] && { loc_state="$(imager_state_of "$loc_bin")"; loc_ver="$(imager_version_of "$loc_bin")"; }

    # A copy this flasher unpacked that is newer than the system one is
    # assumed to be there on purpose, so it wins.
    if [ "$loc_state" = usable ]; then
        # Strictly newer. On a tie there is no reason to prefer our copy over
        # the one the system maintains.
        if [ "$sys_state" != usable ] || \
           { [ "${loc_ver:-0}" != "${sys_ver:-0}" ] && version_ge "${loc_ver:-0}" "${sys_ver:-0}"; }; then
            RPI_IMAGER_CMD="$loc_bin"
            echo "Using rpi-imager ${loc_ver:-unknown} from $RPI_IMAGER_LOCAL_DIR."
            return 0
        fi
    fi

    if [ "$sys_state" = usable ]; then
        RPI_IMAGER_CMD="$sys_bin"
        echo "Using the system rpi-imager ${sys_ver:-unknown}."
        return 0
    fi

    case "$sys_state" in
        too-old) echo "rpi-imager $sys_ver is installed but does not support --first-run-script." ;;
        ejects)  echo "rpi-imager ${sys_ver:-unknown} is installed, but it ejects the card when it finishes."
                 echo "Offline setup copies files onto the card after that, so it needs"
                 echo "rpi-imager $RPI_IMAGER_OFFLINE_MIN_VERSION or newer." ;;
        broken)  echo "rpi-imager is installed but will not run on this machine." ;;
        *)       echo "rpi-imager is not installed." ;;
    esac
    if [ "$sys_state" != ejects ]; then
        echo "Without it a card gets written and then fails at the last step, leaving a"
        echo "node that boots stock Raspberry Pi OS and never sets itself up."
    fi
    echo

    # The kit carries its own copy, and unpacking it changes nothing else on
    # this computer, so there is nothing to ask.
    if [ -n "$KIT_DIR" ]; then
        echo "Using the rpi-imager that came with the offline kit."
        if ! install_imager; then
            echo
            echo "Install rpi-imager $need or newer on this computer, then run this again."
            return 1
        fi
        RPI_IMAGER_CMD="$(local_imager_path)"
        return 0
    fi

    cand="$(pkg_candidate_version rpi-imager)"
    if [ -n "$cand" ] && version_ge "$cand" "$need"; then
        echo "$PKG_MGR offers $cand, which is new enough:"
        echo
        echo "  $PKG_INSTALL rpi-imager"
        echo
        echo "Install that and run this again, or let this script fetch its own copy below."
        echo
    elif [ -n "$cand" ]; then
        echo "The $PKG_MGR package is $cand, which is too old to use."
    else
        echo "${PKG_MGR:-This system} has no rpi-imager package to fall back on."
    fi

    if [ ! -t 0 ]; then
        echo "Not running interactively, so nothing will be downloaded here."
        return 1
    fi
    echo "Download rpi-imager into $RPI_IMAGER_LOCAL_DIR instead? Nothing outside it is touched. [Y/n]: "
    read -r ans
    if [[ "$ans" =~ ^[Nn] ]]; then
        echo "Install rpi-imager $need or newer yourself, then run this again."
        return 1
    fi
    echo
    install_imager || return 1
    RPI_IMAGER_CMD="$(local_imager_path)"
    return 0
}

detect_pkg_manager() {
    if   command -v apt-get >/dev/null 2>&1; then PKG_MGR=apt;    PKG_INSTALL="sudo apt-get install -y"
    elif command -v dnf     >/dev/null 2>&1; then PKG_MGR=dnf;    PKG_INSTALL="sudo dnf install -y"
    elif command -v pacman  >/dev/null 2>&1; then PKG_MGR=pacman; PKG_INSTALL="sudo pacman -S --needed"
    elif command -v zypper  >/dev/null 2>&1; then PKG_MGR=zypper; PKG_INSTALL="sudo zypper install -y"
    elif command -v apk     >/dev/null 2>&1; then PKG_MGR=apk;    PKG_INSTALL="sudo apk add"
    fi
}

# Package that provides a tool, for the manager we found. An empty answer means
# this distro does not package it and the operator is told where to get it.
pkg_for_tool() {
    local tool="$1"
    case "$tool:$PKG_MGR" in
        openssl:*)                      echo openssl ;;
        bc:*)                           echo bc ;;
        curl:*)                         echo curl ;;
        lsblk:*|findmnt:*)              echo util-linux ;;
        sha256sum:apk)                  echo coreutils ;;
        sha256sum:*)                    echo coreutils ;;
        xz:apt)                         echo xz-utils ;;
        xz:*)                           echo xz ;;
        losetup:*)                      echo util-linux ;;
        python3:pacman)                 echo python ;;
        python3:*)                      echo python3 ;;
        iconv:apt)                      echo libc-bin ;;
        iconv:dnf)                      echo glibc-common ;;
        iconv:*)                        echo glibc ;;
        rpi-imager:apt)                 echo rpi-imager ;;
        rpiboot:apt)                    echo rpiboot ;;
        *)                              echo "" ;;
    esac
}

# What to say when a tool has no package here.
hint_for_tool() {
    case "$1" in
        rpi-imager)
            echo "not packaged for this distro. Flatpak: flatpak install flathub org.raspberrypi.rpi-imager"
            echo "               or download it from https://www.raspberrypi.com/software/" ;;
        rpiboot)
            echo "not packaged for this distro. Build it from https://github.com/raspberrypi/usbboot" ;;
        *)  echo "install it with your distribution's package manager" ;;
    esac
}

why_tool_is_needed() {
    case "$1" in
        openssl)    echo "generating the mesh SAE key" ;;
        bc)         echo "network range arithmetic" ;;
        curl|wget)  echo "downloading images and templates" ;;
        lsblk)      echo "listing the storage devices to write to" ;;
        findmnt)    echo "refusing to write to the disk you booted from" ;;
        sha256sum)  echo "verifying a downloaded image" ;;
        xz)         echo "decompressing the Armbian image" ;;
        losetup)    echo "mounting the Armbian image to edit it" ;;
        rpi-imager) echo "writing the Raspberry Pi image to the card" ;;
        rpiboot)    echo "exposing the CM4 eMMC as a USB disk" ;;
        python3)    echo "syntax-checking your own Python setup scripts" ;;
        iconv)      echo "converting setup scripts saved as UTF-16" ;;
        *)          echo "" ;;
    esac
}

# Tools this run actually needs, given the board. Optional ones are checked
# separately and never block a flash.
required_tools_for_board() {
    local board="$1"
    echo "openssl bc lsblk findmnt sha256sum"
    case "$board" in
        r3a) echo "xz losetup" ;;
        cm4) echo "rpiboot" ;;
    esac
}

preflight_dependencies() {
    local board="$1"
    local tool missing=() optional_missing=() pkgs=() unpackaged=()

    detect_pkg_manager

    for tool in $(required_tools_for_board "$board"); do
        command -v "$tool" >/dev/null 2>&1 || missing+=("$tool")
    done
    # curl or wget, either will do. A run from an offline kit downloads nothing.
    if [ -z "$KIT_DIR" ] && ! command -v curl >/dev/null 2>&1 && ! command -v wget >/dev/null 2>&1; then
        missing+=("curl")
    fi
    for tool in python3 iconv; do
        command -v "$tool" >/dev/null 2>&1 || optional_missing+=("$tool")
    done

    if [ ${#missing[@]} -eq 0 ]; then
        echo "All required tools are present."
        if [ ${#optional_missing[@]} -gt 0 ]; then
            echo
            echo "Optional, and only used if you supply your own setup scripts:"
            for tool in "${optional_missing[@]}"; do
                printf '  %-12s %s\n' "$tool" "$(why_tool_is_needed "$tool")"
            done
        fi
        echo
        return 0
    fi

    echo "These are missing:"
    echo
    for tool in "${missing[@]}"; do
        printf '  %-12s %s\n' "$tool" "$(why_tool_is_needed "$tool")"
    done
    echo

    for tool in "${missing[@]}"; do
        local pkg
        pkg="$(pkg_for_tool "$tool")"
        if [ -n "$pkg" ]; then pkgs+=("$pkg"); else unpackaged+=("$tool"); fi
    done

    # Nothing we can install: say what to do and stop. A computer running an
    # offline kit has no network to install from.
    if [ -n "$KIT_DIR" ]; then
        echo "Running from an offline kit, so nothing can be installed here. Install these"
        echo "on this computer first:"
        echo
        for tool in "${missing[@]}"; do
            printf '  %-12s %s\n' "$tool" "$(hint_for_tool "$tool")"
        done
        echo
        return 1
    fi
    if [ -z "$PKG_MGR" ]; then
        echo "No package manager this script knows was found, so install these yourself:"
        echo
        for tool in "${missing[@]}"; do
            printf '  %-12s %s\n' "$tool" "$(hint_for_tool "$tool")"
        done
        echo
        return 1
    fi

    # What this distro cannot supply is said before the install offer, so the
    # whole picture arrives in one pass. Reporting it afterwards meant a Fedora
    # or Arch operator ran the install, saw it succeed, and only then found out
    # that rpi-imager was never in it.
    if [ ${#unpackaged[@]} -gt 0 ]; then
        echo "Not available from $PKG_MGR, so get these yourself:"
        echo
        for tool in "${unpackaged[@]}"; do
            printf '  %-12s %s\n' "$tool" "$(hint_for_tool "$tool")"
        done
        echo
    fi

    if [ ${#pkgs[@]} -gt 0 ]; then
        # Deduplicate: util-linux covers several of these on its own.
        local uniq_pkgs
        uniq_pkgs=$(printf '%s\n' "${pkgs[@]}" | sort -u | tr '\n' ' ')
        uniq_pkgs=${uniq_pkgs% }
        if [ ${#unpackaged[@]} -gt 0 ]; then
            echo "The rest this system can install:"
        else
            echo "On this system that is:"
        fi
        echo
        echo "  $PKG_INSTALL $uniq_pkgs"
        echo
        case "$PKG_MGR" in
            apt|dnf)
                # Without a terminal there is nobody to answer, and an empty
                # read would be taken as the [Y/n] default and install packages
                # nobody agreed to.
                if [ ! -t 0 ]; then
                    echo "Not running interactively, so nothing will be installed here."
                    echo "Run the command above, then start this script again."
                    return 1
                fi
                read -p "Run that now? [Y/n]: " ans
                if [[ ! "$ans" =~ ^[Nn] ]]; then
                    echo
                    if [ "$PKG_MGR" = apt ]; then sudo apt-get update || true; fi
                    # shellcheck disable=SC2086
                    if ! $PKG_INSTALL $uniq_pkgs; then
                        echo
                        echo "That did not complete. Fix the errors above and run this script again."
                        return 1
                    fi
                    echo
                else
                    echo "Run it yourself, then start this script again."
                    return 1
                fi
                ;;
            *)
                # pacman, zypper and apk are recognised but not driven. The
                # command above is the whole answer, and running someone's
                # package manager for them on a distro this is not tested on
                # is not a favour.
                echo "Run that, then start this script again."
                return 1
                ;;
        esac
    fi

    if [ ${#unpackaged[@]} -gt 0 ]; then
        echo "Install the tools above, then run this script again."
        echo
        return 1
    fi

    # Re-check, because a package can install and still not put the tool on PATH.
    local still=()
    for tool in "${missing[@]}"; do
        command -v "$tool" >/dev/null 2>&1 || still+=("$tool")
    done
    if [ ${#still[@]} -gt 0 ]; then
        echo "Installed, but these are still not on PATH: ${still[*]}"
        echo "Open a new shell and try again."
        return 1
    fi

    echo "All required tools are present."
    echo
    return 0
}


# Subnet math, done here rather than by shelling out to ipcalc. Debian's
# ipcalc and Fedora's are different programs: the Debian one prints the
# HostMin:/HostMax: lines parsed below, the Fedora one prints NETWORK=/NETMASK=
# and nothing this understands. Installing "ipcalc" on the wrong distro would
# therefore satisfy the dependency check and still produce no usable output.
# Same math as node_tools/manet-ipcalc.sh, which exists on the node for the
# same reason.
ipcalc_fields() {
    local cidr="$1" ip prefix a b c d ip_int mask net bcast

    ip=${cidr%/*}
    prefix=${cidr#*/}
    [[ "$ip" =~ ^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$ ]] || return 1
    [[ "$prefix" =~ ^[0-9]+$ ]] || return 1
    [ "$prefix" -ge 1 ] && [ "$prefix" -le 30 ] || return 1

    IFS=. read -r a b c d <<< "$ip"
    [ "$a" -le 255 ] && [ "$b" -le 255 ] && [ "$c" -le 255 ] && [ "$d" -le 255 ] || return 1

    _int_to_ip() {
        echo "$(( ($1 >> 24) & 255 )).$(( ($1 >> 16) & 255 )).$(( ($1 >> 8) & 255 )).$(( $1 & 255 ))"
    }

    ip_int=$(( (a << 24) + (b << 16) + (c << 8) + d ))
    mask=$(( (0xFFFFFFFF << (32 - prefix)) & 0xFFFFFFFF ))
    net=$(( ip_int & mask ))
    bcast=$(( net | (~mask & 0xFFFFFFFF) ))

    echo "Address:   $ip"
    echo "Netmask:   $(_int_to_ip "$mask") = $prefix"
    echo "Network:   $(_int_to_ip "$net")/$prefix"
    echo "HostMin:   $(_int_to_ip $((net + 1)))"
    echo "HostMax:   $(_int_to_ip $((bcast - 1)))"
    echo "Broadcast: $(_int_to_ip "$bcast")"
    echo "Hosts/Net: $(( bcast - net - 1 ))"
}

# --- Helper Functions ---
# Function to validate regulatory domain
validate_regulatory_domain() {
    local domain=$1

    # List of valid regulatory domains (common ones)
    local valid_domains=(
        "US" "CA" "GB" "DE" "FR" "IT" "ES" "NL" "BE" "AT" "CH" "SE" "NO" "DK" "FI"
        "PL" "CZ" "HU" "GR" "PT" "IE" "RO" "BG" "HR" "SI" "SK" "LT" "LV" "EE" "CY"
        "MT" "LU" "AU" "NZ" "JP" "KR" "TW" "SG" "MY" "TH" "PH" "ID" "VN" "IN" "CN"
        "BR" "AR" "MX" "CL" "CO" "PE" "ZA" "IL" "AE" "SA" "RU" "UA" "TR" "EG"
    )

    # Convert to uppercase for comparison
    domain=$(echo "$domain" | tr '[:lower:]' '[:upper:]')

    for valid in "${valid_domains[@]}"; do
        if [ "$domain" == "$valid" ]; then
            echo "$domain"
            return 0
        fi
    done

    return 1
}

# This pair of functions are for setting "eu" as the reg domain for only halow config files
uses_eu_halow_region() {
    local domain
    domain=$(echo "$1" | tr '[:lower:]' '[:upper:]')

    local eu_halow_domains=(
        "AT" "BE" "BG" "HR" "CY" "CZ" "DK" "EE" "FI" "FR" "DE" "GR" "HU" "IE"
        "IT" "LV" "LT" "LU" "MT" "NL" "PL" "PT" "RO" "SK" "SI" "ES" "SE"
        "GB" "CH" "NO"
    )

    for eu_halow_domain in "${eu_halow_domains[@]}"; do
        if [ "$domain" == "$eu_halow_domain" ]; then
            return 0
        fi
    done

    return 1
}

halow_regulatory_domain_for_wifi_domain() {
    local domain
    domain=$(echo "$1" | tr '[:lower:]' '[:upper:]')

    if uses_eu_halow_region "$domain"; then
        echo "EU"
    else
        echo "$domain"
    fi
}

# Function to calculate network capacity (number of nodes per CIDR range)
calculate_capacity() {
        local cidr=$1
        local max_euds=$2

        # Calculate total usable IPs
        local CALC_OUTPUT=$(ipcalc_fields "$cidr" 2>/dev/null)
        if [ -z "$CALC_OUTPUT" ]; then
                echo "0"
                return 1
        fi

        local HOST_MIN=$(echo "$CALC_OUTPUT" | awk '/HostMin/ {print $2}')
        local HOST_MAX=$(echo "$CALC_OUTPUT" | awk '/HostMax/ {print $2}')

        if [ -z "$HOST_MIN" ] || [ -z "$HOST_MAX" ]; then
                echo "0"
                return 1
        fi

        # Convert to integers for calculation
        local MIN_INT=$(echo $HOST_MIN | awk -F. '{print ($1 * 256^3) + ($2 * 256^2) + ($3 * 256) + $4}')
        local MAX_INT=$(echo $HOST_MAX | awk -F. '{print ($1 * 256^3) + ($2 * 256^2) + ($3 * 256) + $4}')

        local TOTAL_USABLE=$((MAX_INT - MIN_INT + 1))

        # Reserved IPs: 5 for services
        local RESERVED_SERVICES=5

        # Calculate based on max EUDs
        local AVAILABLE_FOR_NODES=$((TOTAL_USABLE - RESERVED_SERVICES))

        if [ "$max_euds" -gt 0 ]; then
                # Solve: nodes + (nodes * max_euds) = available
                # nodes * (1 + max_euds) = available
                # nodes = available / (1 + max_euds)
                local MAX_NODES=$((AVAILABLE_FOR_NODES / (1 + max_euds)))
                local EUD_POOL=$((MAX_NODES * max_euds))
                AVAILABLE_FOR_NODES=$((TOTAL_USABLE - RESERVED_SERVICES - EUD_POOL))
        else
                local MAX_NODES=$((AVAILABLE_FOR_NODES))
                local EUD_POOL=0
        fi

        echo "$TOTAL_USABLE $RESERVED_SERVICES $EUD_POOL $MAX_NODES"
}

# Function to ask for and validate the LAN CIDR block
ask_lan_cidr() {
        local max_euds=${1:-0}
        local DEFAULT_CIDR="10.30.2.0/24"
        local custom_cidr
        local confirm_default
        local ip_part
        local prefix_part

        while true; do
                read -p "Use default mesh network range ( $DEFAULT_CIDR )? (Y/n): " confirm_default
                confirm_default=${confirm_default:-y}

                if [ "$confirm_default" = "y" ] || [ "$confirm_default" = "Y" ]; then
                        LAN_CIDR_BLOCK="$DEFAULT_CIDR"
                else
                        # --- Custom CIDR Loop ---
                        while true; do
                               read -p "Enter custom CIDR block for the mesh (e.g., 10.10.0.0/16): " custom_cidr

                               # 1. Validate general format (IP/Prefix)
                               if ! [[ "$custom_cidr" =~ ^([0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3})\/([0-9]{1,2})$ ]]; then
                                echo "ERROR: Invalid format. Must be x.x.x.x/yy"
                                continue
                               fi

                               ip_part="${BASH_REMATCH[1]}"
                               prefix_part="${BASH_REMATCH[2]}"

                               # 2. Validate Prefix (16-28 is a reasonable range for a LAN)
                               if (( prefix_part < 16 || prefix_part > 26 )); then
                                echo "ERROR: Prefix /${prefix_part} is invalid. Must be between /16 and /26."
                                continue
                               fi

                               # 3. Validate IP as a private range
                               OIFS="$IFS"; IFS='.'; ip_octets=($ip_part); IFS="$OIFS"
                               local o1=${ip_octets[0]}
                               local o2=${ip_octets[1]}

                               local is_private=0
                               if [ "$o1" -eq 10 ]; then
                                is_private=1
                               elif [ "$o1" -eq 172 ] && [ "$o2" -ge 16 ] && [ "$o2" -le 31 ]; then
                                is_private=1
                               elif [ "$o1" -eq 192 ] && [ "$o2" -eq 168 ]; then
                                is_private=1
                               fi

                               if [ "$is_private" -eq 0 ]; then
                                echo "ERROR: IP $ip_part is not in a private range."
                                echo "Must be in 10.0.0.0/8, 172.16.0.0/12, or 192.168.0.0/16."
                                continue
                               fi

                               # 4. Check if it's a valid network address (e.g. not 192.168.1.1/24)
                               if [ "$prefix_part" -eq 24 ] && [ "${ip_octets[3]}" -ne 0 ]; then
                                echo "WARNING: For a /24 network, the IP should end in .0 (e.g., 192.168.1.0/24)."
                                echo "Your entry $custom_cidr may cause routing issues."
                                read -p "Use it anyway? (y/N): " use_anyway
                                use_anyway=${use_anyway:-n}
                                if [ "$use_anyway" != "y" ]; then
                                      continue
                                fi
                               fi

                               # All checks passed
                               LAN_CIDR_BLOCK="$custom_cidr"
                               break
                        done
                fi

                # Show capacity calculation if EUDs are configured (which is typical)
                if [ "$max_euds" -gt 0 ]; then
                        echo ""
                        echo "=== Network Capacity Analysis ==="
                        read TOTAL SERVICES EUD_POOL NODES <<< $(calculate_capacity "$LAN_CIDR_BLOCK" "$max_euds")

                        echo "Network: $LAN_CIDR_BLOCK"
                        echo "  Total usable IPs: $TOTAL"
                        echo "  Reserved for services: $SERVICES"
                        echo "  Reserved for EUD pool: $EUD_POOL (${max_euds} EUDs × ${NODES} nodes)"
                        echo "  Available for mesh nodes: $NODES"
                        echo "=================================="
                        echo ""

                        if [ "$NODES" -lt 5 ]; then
                               echo "WARNING: This configuration only supports $NODES mesh nodes."
                               echo "Consider using a larger network or reducing max EUDs per node."
                        fi

                        read -p "Accept this configuration? (Y/n): " accept
                        accept=${accept:-y}
                        if [ "$accept" = "y" ] || [ "$accept" = "Y" ]; then
                               break
                        fi
                        echo "Let's reconfigure..."
                else
                        echo "Using network: $LAN_CIDR_BLOCK"
                        break
                fi
        done
}


# This finds the top-level disk (e.g., nvme0n1) that hosts the / filesystem of the
# flashing computer
find_boot_disk() {
        local root_dev
        local physical_disk

        # Find the device hosting the root filesystem
        root_dev=$(findmnt -n -o SOURCE /)
        if [ -z "$root_dev" ]; then
                echo "ERROR: Could not find root filesystem." >&2
                return 1
        fi

        # Use lsblk with -s (inverse) to show all ancestor devices
        # Then filter for TYPE="disk" to get the physical disk
        physical_disk=$(lsblk -n -s -o NAME,TYPE "$root_dev" | awk '$2 == "disk" {print $1; exit}' | \
                sed 's/^[├└│─ ]*//')

        if [ -z "$physical_disk" ]; then
                echo "ERROR: Could not trace root device to physical disk." >&2
                return 1
        fi

        echo "$physical_disk"
}

# Function to generate a random alphanumeric password
generate_password() {
        local length=${1:-10}
        # Generate password with alphanumeric characters only (easier to type)
        openssl rand -base64 48 | tr -dc 'a-zA-Z0-9' | head -c "$length"
}

# Detect SD card devices: mmcblk (native readers) + USB-attached disks (external card readers).
# Excludes boot disk and eMMC internal storage.
# Returns array of "/dev/NAME (size)" strings in SD_DEVICES global.
detect_sd_cards() {
        local boot_disk="$1" inventory device fingerprint description
        SD_DEVICES=()
        FLASH_TARGET_IDS=()
        inventory=$(python3 "$SCRIPT_DIR/flash-target.py" list) || return 1
        while IFS=$'\t' read -r device fingerprint description; do
                [ -n "$device" ] || continue
                [ "${device##*/}" != "$boot_disk" ] || continue
                SD_DEVICES+=("$device ($description)")
                FLASH_TARGET_IDS[$device]="$fingerprint"
        done <<< "$inventory"
}

# flash-target.py stops the desktop automounting the destination while the
# flasher runs. The hold is a udev rule in /run; lift it on any exit.
AUTOMOUNT_HELD=""
release_automount_hold() {
        [ -n "$AUTOMOUNT_HELD" ] || return 0
        sudo python3 "$SCRIPT_DIR/flash-target.py" release || \
                echo "WARNING: could not lift the automount hold; it ends at the next reboot." >&2
}
cleanup_flash() {
        release_automount_hold
        rm -f -- "$TEMP_SCRIPT_FILE"
        [ -z "$TEMP_PROVISION_SCRIPT" ] || rm -f -- "$TEMP_PROVISION_SCRIPT"
        [ -z "$MESH_PROFILE_STAGE" ] || rm -rf -- "$MESH_PROFILE_STAGE"
}
trap cleanup_flash EXIT

prepare_flash_target() {
        local device="$1"
        [ -n "${FLASH_TARGET_IDS[$device]:-}" ] || {
                echo "ERROR: Target has not been confirmed." >&2
                return 1
        }
        AUTOMOUNT_HELD=1
        sudo python3 "$SCRIPT_DIR/flash-target.py" prepare "$device" "${FLASH_TARGET_IDS[$device]}"
}

# Function to ask all setup questions
valid_ssh_username() {
        [[ "$1" =~ ^[a-z_][a-z0-9_-]{0,31}$ && "$1" != root && "$1" != nobody ]]
}

validate_ssh_username() {
        if ! valid_ssh_username "${RADIO_USER:-}"; then
                echo 'ERROR: SSH username must use 1-32 lowercase letters, digits, underscores or hyphens, starting with a letter or underscore. The names root and nobody are reserved.' >&2
                return 1
        fi
}

ask_questions() {
        echo "--- Starting New Configuration ---"

        echo "Select EUD (client) connection type:"
        select eud_choice in "Wired" "Wireless" "Auto"; do
                case $eud_choice in
                        "Wired" ) EUD_CONNECTION="wired"; break;;
                        "Wireless" ) EUD_CONNECTION="wireless"; break;;
                        "Auto" ) EUD_CONNECTION="auto"; break;;
                esac
        done

        # If Wireless or Auto, ask for LAN AP configuration
        if [ "$EUD_CONNECTION" = "wireless" ] || [ "$EUD_CONNECTION" = "auto" ]; then
                echo "EUD wifi network name.  This name will have the last 4 of the ethernet MAC address appended to it for node identification"
                read -p "Enter EUD access point SSID name: " LAN_AP_SSID

                while true; do
                        read -p "Enter EUD AP WPA2 Key (8-63 chars) [or press Enter to generate]: " LAN_AP_KEY
                        echo
                        if [ -z "$LAN_AP_KEY" ]; then
                               # Letters and digits, not base64: ten random bytes
                               # encode to sixteen base64 characters of which the
                               # last two are always '==' padding, and this is the
                               # key somebody types into a phone by hand.
                               LAN_AP_KEY=$(generate_password 16)
                               echo "Generated LAN AP Key: $LAN_AP_KEY"
                               break
                        fi

                        key_len=${#LAN_AP_KEY}
                        if (( key_len < 8 || key_len > 63 )); then
                               echo "ERROR: Key must be between 8 and 63 characters. You entered $key_len characters."
                        else
                               break # Valid key
                        fi
                done
        else
                LAN_AP_SSID=""
                LAN_AP_KEY=""
                MAX_EUDS_PER_NODE=0
        fi

        # Optional Software
        read -p "Install MediaMTX Server? (y/N): " INSTALL_MEDIAMTX
        INSTALL_MEDIAMTX=${INSTALL_MEDIAMTX:-n}
        if [ "$INSTALL_MEDIAMTX" = "y" ] || [ "$INSTALL_MEDIAMTX" = "Y" ]; then INSTALL_MEDIAMTX="y"; else INSTALL_MEDIAMTX="n"; fi

        read -p "Install Mumble Server (murmur)? (y/N): " INSTALL_MUMBLE
        INSTALL_MUMBLE=${INSTALL_MUMBLE:-n}
        if [ "$INSTALL_MUMBLE" = "y" ] || [ "$INSTALL_MUMBLE" = "Y" ]; then INSTALL_MUMBLE="y"; else INSTALL_MUMBLE="n"; fi

        # Mesh PTT voice is on by default: a node that ships with the OpenVLM
        # board fitted is the normal build now. Without the board the daemon
        # simply has nothing to drive; turning it off later is a mesh.conf edit
        # and a service restart.
        read -p "Enable mesh PTT voice (needs an OpenVLM board)? (Y/n): " VOICE_ENABLED
        VOICE_ENABLED=${VOICE_ENABLED:-y}
        if [ "$VOICE_ENABLED" = "y" ] || [ "$VOICE_ENABLED" = "Y" ]; then VOICE_ENABLED="y"; else VOICE_ENABLED="n"; fi
        # Talk group is deliberately not asked here. Every node ships on group 1
        # and the operator changes it from the web UI (and, later, the enclosure
        # rotary switch): it is a per-radio setting like a channel knob, not a
        # fleet-build decision, and baking it into the image would mean
        # reflashing to change channel.

        # Mesh Configuration
        read -p "Enter global MESH SSID Name: " MESH_SSID

        while true; do
                read -p "Enter MESH SAE Key (WPA3 password, 8-63 chars) [or press Enter to generate, which is recommended]: " MESH_SAE_KEY
                echo
                if [ -z "$MESH_SAE_KEY" ]; then
                        MESH_SAE_KEY=$(openssl rand -base64 45  | tr -d '\n')
                        echo "Generated SAE Key: $MESH_SAE_KEY"
                        break
                fi

                key_len=${#MESH_SAE_KEY}
                if (( key_len < 8 || key_len > 63 )); then
                        echo "ERROR: Key must be between 8 and 63 characters. You entered $key_len characters."
                else
                        break # Valid key
                fi
        done

        # WiFi Regulatory Domain
    while true; do
        read -p "Enter WiFi regulatory domain (2-letter country code, default: US): " REGULATORY_DOMAIN
        REGULATORY_DOMAIN=${REGULATORY_DOMAIN:-US}

        if validated_domain=$(validate_regulatory_domain "$REGULATORY_DOMAIN"); then
            REGULATORY_DOMAIN="$validated_domain"
            echo "Using regulatory domain: $REGULATORY_DOMAIN"
            HALOW_REGULATORY_DOMAIN=$(halow_regulatory_domain_for_wifi_domain "$REGULATORY_DOMAIN")
            if [ "$HALOW_REGULATORY_DOMAIN" != "$REGULATORY_DOMAIN" ]; then
                echo "Using HaLow regulatory region: $HALOW_REGULATORY_DOMAIN"
            fi
            break
        else
            echo "ERROR: Invalid regulatory domain code: $REGULATORY_DOMAIN"
            echo "Please enter a valid 2-letter ISO country code (e.g., US, GB, DE, FR, JP)"
            echo "Common codes: US (United States), GB (UK), DE (Germany), FR (France), JP (Japan)"
            echo "              CA (Canada), AU (Australia), NZ (New Zealand), CN (China)"
			echo "NOTE: EU is not a country code, use your actual country"
        fi
    done

        while true; do
                read -r -p 'SSH username [radio]: ' RADIO_USER
                RADIO_USER=${RADIO_USER:-radio}
                validate_ssh_username && break
        done
        read -r -p "SSH password for '$RADIO_USER' [radio]: " RADIO_PW
        echo

        if [ -z "$RADIO_PW" ]; then
                RADIO_PW="radio"
                echo "Setting default password"
        fi
        echo "SSH password set to: $RADIO_PW"

        # Network administrator password
        echo ""
        echo "The network administrator password is used to access the mesh admin interface to modify a working mesh."
        read -p "Enter network admin password [or press Enter to generate 10-char random]: " ADMIN_PW
        echo
        if [ -z "$ADMIN_PW" ]; then
                ADMIN_PW=$(generate_password 10)
                echo "Generated network admin password: $ADMIN_PW"
        else
                echo "Network admin password set."
        fi

        # Automatic updates for MANET tools
        echo ""
        read -p "Enable automatic updates for MANET tools? (Y/n): " AUTO_UPDATE
        AUTO_UPDATE=${AUTO_UPDATE:-y}
        if [ "$AUTO_UPDATE" = "y" ] || [ "$AUTO_UPDATE" = "Y" ]; then
                AUTO_UPDATE="y"
                echo "Automatic updates enabled."
        else
                AUTO_UPDATE="n"
                echo "Automatic updates disabled."
        fi

        # Ask for max EUDs before CIDR selection
        if [ "$EUD_CONNECTION" = "wireless" ] || [ "$EUD_CONNECTION" = "auto" ]; then
                while true; do
                        read -p "Maximum EUDs per radio (via wifi) (1-20): " MAX_EUDS_PER_NODE
                        if [[ "$MAX_EUDS_PER_NODE" =~ ^[0-9]+$ ]] && [ "$MAX_EUDS_PER_NODE" -ge 1 ] && [ "$MAX_EUDS_PER_NODE" -le 20 ]; then
                               break
                        else
                               echo "ERROR: Please enter a number between 1 and 20."
                        fi
                done
        fi

        # CIDR selection
        ask_lan_cidr "$MAX_EUDS_PER_NODE"

        # Auto Channel Selection (skip if wireless). In auto mode with ACS,
        # the AP serves wireless EUDs only while this radio is a gateway.
        if [ "$EUD_CONNECTION" = "wireless" ]; then
                AUTO_CHANNEL="n"
                echo "Automatic WiFi Channel Selection disabled (not compatible with Wireless EUD mode)"
        else
                read -p "Use Automatic WiFi Channel Selection? (Y/n): " AUTO_CHANNEL
                AUTO_CHANNEL=${AUTO_CHANNEL:-y}
                if [ "$AUTO_CHANNEL" = "y" ] || [ "$AUTO_CHANNEL" = "Y" ]; then AUTO_CHANNEL="y"; else AUTO_CHANNEL="n"; fi
        fi

        echo "----------------------------------"
}

# Function to save the current variables to a config file
save_config() {
        local CONFIG_FILE="${1:-}" config_name
        if [ -z "$CONFIG_FILE" ]; then
                local save_choice
                read -rp "Save this configuration? (Y/n): " save_choice
                [[ "${save_choice:-y}" =~ ^[Yy]$ ]] || return 0
                read -rp "Enter a name for this config: " config_name
                [ -n "$config_name" ] || return 0
                CONFIG_FILE="$CONFIG_DIR/$config_name.conf"
        else
                config_name=$(basename "$(dirname "$CONFIG_FILE")")
        fi
        (
                umask 077
                cat << EOF > "$CONFIG_FILE"
# Mesh Config: $config_name
EUD_CONNECTION="$EUD_CONNECTION"
LAN_AP_SSID="$LAN_AP_SSID"
LAN_AP_KEY="$LAN_AP_KEY"
MAX_EUDS_PER_NODE="$MAX_EUDS_PER_NODE"
INSTALL_MEDIAMTX="$INSTALL_MEDIAMTX"
INSTALL_MUMBLE="$INSTALL_MUMBLE"
INSTALL_OTS="$([ -n "$OTS_HOST" ] && echo y || echo n)"
VOICE_ENABLED="$VOICE_ENABLED"
REGULATORY_DOMAIN="$REGULATORY_DOMAIN"
HALOW_REGULATORY_DOMAIN="$HALOW_REGULATORY_DOMAIN"
MESH_SSID="$MESH_SSID"
MESH_SAE_KEY="$MESH_SAE_KEY"
LAN_CIDR_BLOCK="$LAN_CIDR_BLOCK"
AUTO_CHANNEL="$AUTO_CHANNEL"
RADIO_USER="$RADIO_USER"
RADIO_PW="$RADIO_PW"
ADMIN_PW="$ADMIN_PW"
AUTO_UPDATE="$AUTO_UPDATE"
EOF

        ) || return 1
        echo "Configuration saved to $CONFIG_FILE"
}

# Function to load variables from a config file
load_config() {
        local CONFIG_FILE="$1"
        local line key entry='^([A-Z_]+)="(.*)"[[:space:]]*$'
        echo "Loading config from $CONFIG_FILE..."
        RADIO_USER=radio
        OTS_HOST=
        INSTALL_OTS=
        # Load backed-up and legacy profiles as data, including literal passwords.
        while IFS= read -r line || [ -n "$line" ]; do
                [[ "$line" =~ $entry ]] || continue
                key=${BASH_REMATCH[1]}
                case "$key" in
                        EUD_CONNECTION|LAN_AP_SSID|LAN_AP_KEY|MAX_EUDS_PER_NODE|INSTALL_MEDIAMTX|INSTALL_MUMBLE|INSTALL_OTS|OTS_BUNDLE_HASH|VOICE_ENABLED|REGULATORY_DOMAIN|HALOW_REGULATORY_DOMAIN|MESH_SSID|MESH_SAE_KEY|LAN_CIDR_BLOCK|AUTO_CHANNEL|RADIO_USER|RADIO_PW|ADMIN_PW|AUTO_UPDATE)
                                printf -v "$key" '%s' "${BASH_REMATCH[2]}" ;;
                esac
        done < "$CONFIG_FILE" || return 1
        # Profiles saved before 0.589 have a bundle digest instead.
        if [ "$INSTALL_OTS" = y ] || [ -n "$OTS_BUNDLE_HASH" ]; then OTS_HOST=tak.mesh.local; fi
        OTS_BUNDLE_HASH=
        validate_ssh_username || exit 1
        HALOW_REGULATORY_DOMAIN=${HALOW_REGULATORY_DOMAIN:-$(halow_regulatory_domain_for_wifi_domain "$REGULATORY_DOMAIN")}
        # Config files saved before voice existed have neither key. Default them
        # rather than substituting an empty string into mesh.conf.
        VOICE_ENABLED=${VOICE_ENABLED:-n}

        # Display the loaded settings
        echo "--- Loaded Configuration ---"
        head -n 1 "$CONFIG_FILE" | sed 's/\#//'
        echo "  EUD Connection: $EUD_CONNECTION"
        if [ "$EUD_CONNECTION" = "wireless" ] || [ "$EUD_CONNECTION" = "auto" ]; then
                echo "  LAN AP SSID: $LAN_AP_SSID"
                echo "  LAN AP Key: $LAN_AP_KEY"
                echo "  Max EUDs per node: $MAX_EUDS_PER_NODE"
        fi
        echo "  Install MediaMTX: $INSTALL_MEDIAMTX"
        echo "  Install Mumble: $INSTALL_MUMBLE"
        echo "  OpenTAKServer mesh endpoint: ${OTS_HOST:-off}"
        echo "  Mesh PTT voice: $VOICE_ENABLED"
        echo "  Regulatory Domain: $REGULATORY_DOMAIN"
        echo "  HaLow Regulatory Region: $HALOW_REGULATORY_DOMAIN"
        echo "  Mesh SSID: $MESH_SSID"
        echo "  Mesh SAE Key: $MESH_SAE_KEY"
        echo "  LAN CIDR Block: $LAN_CIDR_BLOCK"
        echo "  Auto Channel: $AUTO_CHANNEL"
        echo "  SSH username: $RADIO_USER"
        echo "  SSH password: $RADIO_PW"
        echo "  Network admin password: ${ADMIN_PW:-(not set)}"
        echo "  Auto Update: ${AUTO_UPDATE:-n}"
        echo "----------------------------"
}

# Function to acquire Armbian image for Rock 3A
# Sets ARMBIAN_IMAGE to the path of a usable .img file
# Verifies SHA256 checksum if a .sha256 sidecar exists; saves checksum after first download.
acquire_armbian_image() {
        echo ""
        echo "--- Armbian Image Setup for Rock 3A ---"

        local checksum_file="${ARMBIAN_IMAGE_FILENAME}.sha256"

        verify_armbian_checksum() {
                local img="$1"
                if [ ! -f "$checksum_file" ]; then
                        return 0  # No checksum on file, skip verification
                fi
                echo "Verifying image checksum..."
                local expected
                expected=$(awk '{print $1}' "$checksum_file")
                local actual
                actual=$(sha256sum "$img" | awk '{print $1}')
                if [ "$expected" = "$actual" ]; then
                        echo "Checksum OK."
                        return 0
                else
                        echo "ERROR: Checksum mismatch!"
                        echo "  Expected: $expected"
                        echo "  Actual:   $actual"
                        return 1
                fi
        }

        save_armbian_checksum() {
                local img="$1"
                echo "Saving checksum to $checksum_file..."
                sha256sum "$img" | awk '{print $1}' > "$checksum_file"
        }

        # Check if default image exists locally (uncompressed)
        if [ -f "$ARMBIAN_IMAGE_FILENAME" ]; then
                echo "Found local Armbian image: $ARMBIAN_IMAGE_FILENAME"
                if verify_armbian_checksum "$ARMBIAN_IMAGE_FILENAME"; then
                        ARMBIAN_IMAGE="$ARMBIAN_IMAGE_FILENAME"
                        return 0
                else
                        echo "Local image failed checksum: re-downloading."
                        rm -f "$ARMBIAN_IMAGE_FILENAME"
                fi
        fi

        # Check for compressed version
        if [ -f "${ARMBIAN_IMAGE_FILENAME}.xz" ]; then
                echo "Found compressed Armbian image: ${ARMBIAN_IMAGE_FILENAME}.xz"
                echo "Decompressing (this may take a moment)..."
                xz -dk "${ARMBIAN_IMAGE_FILENAME}.xz"
                if [ $? -eq 0 ]; then
                        if verify_armbian_checksum "$ARMBIAN_IMAGE_FILENAME"; then
                                ARMBIAN_IMAGE="$ARMBIAN_IMAGE_FILENAME"
                                echo "Decompression complete."
                                return 0
                        else
                                echo "Decompressed image failed checksum: re-downloading."
                                rm -f "$ARMBIAN_IMAGE_FILENAME" "${ARMBIAN_IMAGE_FILENAME}.xz"
                        fi
                else
                        echo "ERROR: Decompression failed."
                        return 1
                fi
        fi

        echo "Armbian image not found locally."
        echo ""
        echo "Options:"
        echo "  1. Download from Armbian mirror (recommended)"
        echo "     URL: $ARMBIAN_IMAGE_URL"
        echo "  2. Provide path to an existing Armbian Trixie image"
        echo ""

        while true; do
                read -p "Select option (1 or 2): " img_choice
                case $img_choice in
                        1)
                               download_armbian_image
                               if [ $? -eq 0 ]; then
                                       save_armbian_checksum "$ARMBIAN_IMAGE"
                               fi
                               return $?
                               ;;
                        2)
                               select_custom_armbian_image
                               if [ $? -eq 0 ]; then
                                       save_armbian_checksum "$ARMBIAN_IMAGE"
                               fi
                               return $?
                               ;;
                        *)
                               echo "Invalid selection. Please enter 1 or 2."
                               ;;
                esac
        done
}

# Function to download Armbian image from mirror
download_armbian_image() {
        local compressed_file="${ARMBIAN_IMAGE_FILENAME}.xz"

        echo ""
        echo "Downloading Armbian image..."
        echo "Source: $ARMBIAN_IMAGE_URL"
        echo ""

        # Check for wget or curl
        if command -v wget &> /dev/null; then
                wget --progress=bar:force -O "$compressed_file" "$ARMBIAN_IMAGE_URL"
        elif command -v curl &> /dev/null; then
                curl -L --progress-bar -o "$compressed_file" "$ARMBIAN_IMAGE_URL"
        else
                echo "ERROR: Neither wget nor curl found. Please install one to download."
                return 1
        fi

        if [ $? -ne 0 ]; then
                echo "ERROR: Download failed."
                rm -f "$compressed_file" 2>/dev/null
                return 1
        fi

        echo ""
        echo "Download complete. Decompressing..."
        xz -dk "$compressed_file"

        if [ $? -ne 0 ]; then
                echo "ERROR: Decompression failed."
                return 1
        fi

        ARMBIAN_IMAGE="$ARMBIAN_IMAGE_FILENAME"
        echo "Image ready: $ARMBIAN_IMAGE"
        return 0
}

# Function to select a custom Armbian image path
select_custom_armbian_image() {
        echo ""
        echo "=============================================="
        echo "  IMPORTANT: Armbian Image Selection"
        echo "=============================================="
        echo "Please ensure you are selecting an Armbian image"
        echo "that is compatible with the Radxa Rock 3A board."
        echo ""
        echo "       The expected environment is:"
        echo "    minimal/IoT Armbian Trixie ( Debian 13)"
        echo ""
        echo "The image should be an uncompressed .img file."
        echo "If you have a .img.xz file, it will be decompressed."
        echo "=============================================="
        echo ""

        while true; do
                read -p "Enter path to Armbian image: " custom_path

                # Expand ~ if present
                custom_path="${custom_path/#\~/$HOME}"

                if [ -z "$custom_path" ]; then
                        echo "No path entered. Please try again or press Ctrl+C to cancel."
                        continue
                fi

                # Check if it's a compressed file
                if [ -f "$custom_path" ] && [[ "$custom_path" == *.xz ]]; then
                        echo "Compressed image detected. Decompressing..."
                        local decompressed_path="${custom_path%.xz}"
                        xz -dk "$custom_path"
                        if [ $? -eq 0 ]; then
                               ARMBIAN_IMAGE="$decompressed_path"
                               echo "Image ready: $ARMBIAN_IMAGE"
                               return 0
                        else
                               echo "ERROR: Decompression failed."
                               return 1
                        fi
                elif [ -f "$custom_path" ] && [[ "$custom_path" == *.img ]]; then
                        ARMBIAN_IMAGE="$custom_path"
                        echo "Using image: $ARMBIAN_IMAGE"
                        return 0
                elif [ -f "$custom_path" ]; then
                        echo "WARNING: File exists but doesn't have .img or .img.xz extension."
                        read -p "Use this file anyway? (y/N): " use_anyway
                        if [ "$use_anyway" = "y" ] || [ "$use_anyway" = "Y" ]; then
                               ARMBIAN_IMAGE="$custom_path"
                               echo "Using image: $ARMBIAN_IMAGE"
                               return 0
                        fi
                else
                        echo "ERROR: File not found: $custom_path"
                        echo "Please check the path and try again."
                fi
        done
}

# Selects hardware model. Sets HARDWARE_MODEL global.
select_hardware() {
        echo ""
        echo "--- 1. Select Hardware ---"

        echo "Select hardware model:"
        select hw_choice in "Raxda Rock 3A" "Raspberry Pi 5" "Raspberry Pi 4B" "Compute Module 4 (CM4)"; do
                case $hw_choice in
                        "Raxda Rock 3A" )
                               HARDWARE_MODEL="r3a"
                               break
                               ;;
                        "Raspberry Pi 5" )
                               HARDWARE_MODEL="rpi5"
                               break
                               ;;
                        "Raspberry Pi 4B" )
                               HARDWARE_MODEL="rpi4"
                               break
                               ;;
                        "Compute Module 4 (CM4)" )
                               echo "Compute Module 4 selected."
                               HARDWARE_MODEL="cm4"
                               break
                               ;;
                esac
        done
}

# Wait for one new, writable disk with a usable size. Require two observations
# so a just-created USB block device has time to finish enumerating. Never pick
# an arbitrary disk if more than one appears during rpiboot.
wait_for_cm4_disk() {
        local before="$1" deadline=$((SECONDS + ${2:-60}))
        local snapshot name kind size readonly previous="" ready="" count remaining
        local -a candidates
        while (( SECONDS < deadline )); do
                remaining=$((deadline - SECONDS))
                (( remaining <= 3 )) || remaining=3
                snapshot=$(timeout "$remaining" lsblk -dnb -o NAME,TYPE,SIZE,RO) || return 3
                (( SECONDS < deadline )) || break
                candidates=()
                count=0
                ready=""
                while read -r name kind size readonly; do
                        [[ "$kind" = disk ]] || continue
                        grep -Fxq -- "$name" <<< "$before" && continue
                        count=$((count + 1))
                        [[ "$size" =~ ^[0-9]+$ && "$readonly" = 0 ]] || continue
                        (( size > 0 )) || continue
                        candidates+=("$name")
                        ready="$name:$size"
                done <<< "$snapshot"
                if (( count > 1 )); then
                        echo "More than one new disk appeared; disconnect unrelated storage and retry." >&2
                        return 2
                fi
                if (( ${#candidates[@]} == 1 )); then
                        if [[ "$previous" = "$ready" ]]; then
                                printf '%s\n' "${candidates[0]}"
                                return 0
                        fi
                        previous="$ready"
                else
                        previous=""
                fi
                sleep 1
        done
        echo "No new writable CM4 disk became ready within ${2:-60} seconds." >&2
        return 1
}

# Selects a single SD card target. Sets TARGET_DEVICE global.
# For CM4 uses rpiboot before/after detection.
select_target_device() {
        echo ""
        echo "--- Select Target SD Card ---"

        # CM4: use rpiboot before/after detection
        if [ "$HARDWARE_MODEL" = "cm4" ]; then
                local DISKS_BEFORE
                DISKS_BEFORE=$(lsblk -d -n -o NAME)
                echo "Please connect your CM4 to this computer in USB-boot mode."
                read -p "Press Enter to run 'sudo rpiboot' and mount the eMMC..."
                echo
                # Before the eMMC appears, so the desktop never mounts it.
                AUTOMOUNT_HELD=1
                sudo python3 "$SCRIPT_DIR/flash-target.py" hold-cm4
                sudo rpiboot
                local NEW_DISK
                echo "'rpiboot' finished. Waiting up to 60 seconds for the eMMC..."
                if ! NEW_DISK=$(wait_for_cm4_disk "$DISKS_BEFORE"); then
                        echo "ERROR: Could not identify a ready CM4 eMMC disk."
                        echo "Please check connections and try again."
                        exit 1
                fi

                local NEW_DISK_SIZE
                NEW_DISK_SIZE=$(lsblk -d -n -o SIZE "/dev/$NEW_DISK")
                TARGET_DEVICE="/dev/$NEW_DISK"
                echo "Detected CM4 device: $TARGET_DEVICE ($NEW_DISK_SIZE)"
                HARDWARE_MODEL="rpi4"  # Use rpi4 template for CM4
                return
        fi

        echo "Detecting SD cards..."
        local BOOT_DISK
        BOOT_DISK=$(find_boot_disk)
        echo "(Excluding boot disk: $BOOT_DISK)"

        detect_sd_cards "$BOOT_DISK"

        if [ ${#SD_DEVICES[@]} -eq 0 ]; then
                echo "ERROR: No SD cards detected."
                echo "Please insert an SD card and try again."
                exit 1
        fi

        echo "Please select the target SD card:"
        PS3="Enter number (or 'q' to quit): "
        select device_choice in "${SD_DEVICES[@]}" "Quit"; do
                if [[ "$REPLY" =~ ^[Qq]$ ]] || [ "$device_choice" = "Quit" ]; then
                        echo "Aborting."
                        rm -f "$TEMP_SCRIPT_FILE"
                        exit 0
                fi
                if [ -n "$device_choice" ]; then
                        TARGET_DEVICE=$(echo "$device_choice" | awk '{print $1}')
                        echo "Selected: $TARGET_DEVICE"
                        break
                else
                        echo "Invalid selection."
                fi
        done
}

# Function to display final confirmation before flashing
confirm_flash() {
        local device="$1"
        local device_size=$(lsblk -d -n -o SIZE "$device" 2>/dev/null || echo "unknown")
        local fingerprint
        fingerprint=$(python3 "$SCRIPT_DIR/flash-target.py" fingerprint "$device") || return 1
        if [[ -n "${FLASH_TARGET_IDS[$device]:-}" && "${FLASH_TARGET_IDS[$device]}" != "$fingerprint" ]]; then
                echo "ERROR: Target changed since selection. Rescan before flashing." >&2
                return 1
        fi
        FLASH_TARGET_IDS[$device]="$fingerprint"

        echo ""
        echo "=============================================="
        echo "         ⚠️  FINAL CONFIRMATION  ⚠️"
        echo "=============================================="
        echo ""
        echo "You are about to ERASE and FLASH:"
        echo ""
        echo "  Device: $device"
        echo "  Size:   $device_size"
        python3 "$SCRIPT_DIR/flash-target.py" describe "$device" || return 1
        echo ""
        echo "  Hardware: $HARDWARE_MODEL"
        echo "  Mesh SSID: $MESH_SSID"
        echo "  Network CIDR: $LAN_CIDR_BLOCK"
        echo "  SSH username: $RADIO_USER"
        echo ""
        echo "⚠️  ALL DATA ON $device WILL BE DESTROYED! ⚠️"
        echo ""
        echo "=============================================="
        echo ""

        read -p "Type 'yes' to proceed, anything else to abort: " confirm
        if [ "$confirm" != "yes" ]; then
                echo ""
                echo "Aborted by user."
                exit 0
        fi

        echo ""
        echo "Proceeding with flash..."
}

# Populate the mounted Rock 3A image. The caller owns mount cleanup.
create_rock3a_ssh_account() {
        local ROOT_MOUNT="$1"
        # Pre-create the selected SSH account with its hashed password.
        validate_ssh_username || return 1
        echo "Creating SSH user '$RADIO_USER'..."
        local RADIO_PW_HASH
        RADIO_PW_HASH=$(openssl passwd -6 "$RADIO_PW") || return 1

        # A stock image must not already have this name or UID/GID 1000.
        if awk -F: -v name="$RADIO_USER" '$1 == name || $3 == 1000 {found=1} END {exit !found}' "$ROOT_MOUNT/etc/passwd" ||
           awk -F: -v name="$RADIO_USER" '$1 == name || $3 == 1000 {found=1} END {exit !found}' "$ROOT_MOUNT/etc/group"; then
                echo "ERROR: The image already contains the SSH account name or UID/GID 1000." >&2
                return 1
        fi
        echo "$RADIO_USER:x:1000:1000:$RADIO_USER:/home/$RADIO_USER:/bin/bash" | sudo tee -a "$ROOT_MOUNT/etc/passwd" > /dev/null || return 1

        # Add the account's primary group.
        echo "$RADIO_USER:x:1000:" | sudo tee -a "$ROOT_MOUNT/etc/group" > /dev/null || return 1

        # Add the selected account to shadow with its hashed password.
        echo "$RADIO_USER:${RADIO_PW_HASH}:19700:0:99999:7:::" | sudo tee -a "$ROOT_MOUNT/etc/shadow" > /dev/null || return 1

        # Preserve existing sudo group members.
        sudo sed -i "/^sudo:/s/\$/,$RADIO_USER/; /^sudo:/s/:,/:/" "$ROOT_MOUNT/etc/group" || return 1

        # Create home directory
        sudo mkdir -p "$ROOT_MOUNT/home/$RADIO_USER" "$ROOT_MOUNT/etc/sudoers.d" || return 1
        sudo chown 1000:1000 "$ROOT_MOUNT/home/$RADIO_USER" || return 1
        sudo chmod 755 "$ROOT_MOUNT/home/$RADIO_USER" || return 1

        # Retain the Rock 3A image's passwordless sudo policy for this account.
        echo "$RADIO_USER ALL=(ALL) NOPASSWD: ALL" | sudo tee "$ROOT_MOUNT/etc/sudoers.d/manet-login" > /dev/null || return 1
        sudo chmod 440 "$ROOT_MOUNT/etc/sudoers.d/manet-login"

}

# Flash one SD card: Rock3A path (dd)
flash_r3a() {
        local target="$1"
        validate_ssh_username || return 1

        # Create temp copy of image to avoid modifying original
        local TEMP_IMAGE
        TEMP_IMAGE=$(mktemp --suffix=.img)
        echo "Creating temporary copy of $ARMBIAN_IMAGE..."
        cp "$ARMBIAN_IMAGE" "$TEMP_IMAGE"

        # Loop mount the temp image
        local LOOP_DEV
        LOOP_DEV=$(sudo losetup -fP --show "$TEMP_IMAGE")
        echo "Mounted image as: $LOOP_DEV"

        # Find the ext4 rootfs partition: auto-detects single or split layout
        local ROOT_PART=""
        for part in "${LOOP_DEV}p"*; do
                local fstype
                fstype=$(sudo blkid -s TYPE -o value "$part" 2>/dev/null)
                if [ "$fstype" = "ext4" ]; then
                        ROOT_PART="$part"
                        break
                fi
        done
        if [ -z "$ROOT_PART" ]; then
                echo "ERROR: No ext4 partition found in $TEMP_IMAGE"
                sudo losetup -d "$LOOP_DEV"
                rm -f "$TEMP_IMAGE"
                exit 1
        fi
        echo "Found rootfs partition: $ROOT_PART"

        local ROOT_MOUNT="/tmp/armbian-root"
        sudo mkdir -p "$ROOT_MOUNT"
        sudo mount "$ROOT_PART" "$ROOT_MOUNT"

        # Write mesh configuration to /etc/mesh.conf
        echo "Writing /etc/mesh.conf..."
        if ! sudo install -m 0600 /dev/null "$ROOT_MOUNT/etc/mesh.conf"; then
            sudo umount "$ROOT_MOUNT"
            sudo losetup -d "$LOOP_DEV"
            rm -f "$TEMP_IMAGE"
            return 1
        fi
        sudo tee "$ROOT_MOUNT/etc/mesh.conf" > /dev/null << EOF
# Mesh Network Configuration
# Generated by provisioning script on $(date)
hardware_model=${HARDWARE_MODEL}
ssh_user=${RADIO_USER}
eud=${EUD_CONNECTION}
lan_ap_ssid=${LAN_AP_SSID}
lan_ap_key=${LAN_AP_KEY}
max_euds_per_node=${MAX_EUDS_PER_NODE}
mtx=${INSTALL_MEDIAMTX}
mumble=${INSTALL_MUMBLE}
# ATAK runs by default; set atak=n to opt out on this node.
atak=y
voice=${VOICE_ENABLED}
# Every node ships on talk group 1; changed from the web UI, not at flash time.
voice_channel=1
mesh_ssid=${MESH_SSID}
mesh_key=${MESH_SAE_KEY}
ipv4_network=${LAN_CIDR_BLOCK}
acs=${AUTO_CHANNEL}
regulatory_domain=${REGULATORY_DOMAIN}
halow_regulatory_domain=${HALOW_REGULATORY_DOMAIN}
admin_password=${ADMIN_PW}
auto_update=${AUTO_UPDATE}
EOF

        # BYPASS ARMBIAN-FIRSTLOGIN - Headless auto-provisioning

        # Remove .not_logged_in_yet to prevent armbian-firstlogin from running
        echo "Removing .not_logged_in_yet to bypass interactive setup..."
        sudo rm -f "$ROOT_MOUNT/root/.not_logged_in_yet"

        if ! create_rock3a_ssh_account "$ROOT_MOUNT"; then
                sudo umount "$ROOT_MOUNT" 2>/dev/null || true
                sudo losetup -d "$LOOP_DEV" 2>/dev/null || true
                rm -f "$TEMP_IMAGE"
                return 1
        fi

        # Generate and install the provisioning script

        echo "Generating provisioning script from Rock3A template..."
        TEMP_PROVISION_SCRIPT=$(mktemp)

        if [ ! -f "$ROCK3A_TEMPLATE" ]; then
                echo "ERROR: Rock3A template '$ROCK3A_TEMPLATE' not found."
                sudo umount "$ROOT_MOUNT" 2>/dev/null; sudo losetup -d "$LOOP_DEV" 2>/dev/null
                rm -f "$TEMP_IMAGE"
                exit 1
        fi

        prepare_release
        prepare_ots_bundle
        cp "$ROCK3A_TEMPLATE" "$TEMP_PROVISION_SCRIPT"
        sed -i "s|__RELEASE_VERSION__|${RELEASE_VERSION}|g; s|__INSTALL_URL__|${INSTALL_URL}|g; s|__INSTALL_SHA256__|${INSTALL_SHA256}|g" "$TEMP_PROVISION_SCRIPT"
        sed -i "s|__OTS_URL__|$(ots_download "$OTS_URL")|g; s|__OTS_SHA256__|$(ots_download "$OTS_SHA256")|g" "$TEMP_PROVISION_SCRIPT"
        # Rock 3A has no offline bundle.
        sed -i "s|__OFFLINE_SHA256__||g" "$TEMP_PROVISION_SCRIPT"

        sed -i "s|__HARDWARE_MODEL__|${HARDWARE_MODEL}|g" "$TEMP_PROVISION_SCRIPT"
        sed -i "s|__EUD_CONNECTION__|${EUD_CONNECTION}|g" "$TEMP_PROVISION_SCRIPT"
        sed -i "s|__LAN_AP_SSID__|${LAN_AP_SSID}|g" "$TEMP_PROVISION_SCRIPT"
        sed -i "s|__LAN_AP_KEY__|${LAN_AP_KEY}|g" "$TEMP_PROVISION_SCRIPT"
        sed -i "s|__MAX_EUDS_PER_NODE__|${MAX_EUDS_PER_NODE}|g" "$TEMP_PROVISION_SCRIPT"
        sed -i "s|__INSTALL_MEDIAMTX__|${INSTALL_MEDIAMTX}|g" "$TEMP_PROVISION_SCRIPT"
        sed -i "s|__INSTALL_MUMBLE__|${INSTALL_MUMBLE}|g" "$TEMP_PROVISION_SCRIPT"
        sed -i "s|__VOICE_ENABLED__|${VOICE_ENABLED}|g" "$TEMP_PROVISION_SCRIPT"
        sed -i "s|__MESH_SSID__|${MESH_SSID}|g" "$TEMP_PROVISION_SCRIPT"
        sed -i "s|__MESH_SAE_KEY__|${MESH_SAE_KEY}|g" "$TEMP_PROVISION_SCRIPT"
        sed -i "s|__LAN_CIDR_BLOCK__|${LAN_CIDR_BLOCK}|g" "$TEMP_PROVISION_SCRIPT"
        sed -i "s|__AUTO_CHANNEL__|${AUTO_CHANNEL}|g" "$TEMP_PROVISION_SCRIPT"
        sed -i "s|__RADIO_USER__|${RADIO_USER}|g" "$TEMP_PROVISION_SCRIPT"
        sed -i "s|__RADIO_PW__|${RADIO_PW}|g" "$TEMP_PROVISION_SCRIPT"
        sed -i "s|__REGULATORY_DOMAIN__|${REGULATORY_DOMAIN}|g" "$TEMP_PROVISION_SCRIPT"
        sed -i "s|__HALOW_REGULATORY_DOMAIN__|${HALOW_REGULATORY_DOMAIN}|g" "$TEMP_PROVISION_SCRIPT"
        sed -i "s|__ADMIN_PW__|${ADMIN_PW}|g" "$TEMP_PROVISION_SCRIPT"
        sed -i "s|__AUTO_UPDATE__|${AUTO_UPDATE}|g" "$TEMP_PROVISION_SCRIPT"

        # Same embedding as the Pi path, and for the same reason it goes after
        # the substitutions above rather than before.
        if [ -n "${MESH_PROFILE:-}" ] &&
           ! printf '%s\n' "$MESH_CA_PASSWORD" | python3 "$SCRIPT_DIR/mesh-pki.py" issue "$MESH_PROFILE" "$TEMP_PROVISION_SCRIPT" \
               --ots-bundle-hash="$OTS_BUNDLE_HASH"; then
                sudo umount "$ROOT_MOUNT"
                sudo losetup -d "$LOOP_DEV"
                rm -f "$TEMP_IMAGE"
                return 1
        fi
        append_additional_scripts "$TEMP_PROVISION_SCRIPT"

        echo "Installing provisioning script to /usr/local/bin/provision-mesh.sh..."
        sudo install -m 700 "$TEMP_PROVISION_SCRIPT" "$ROOT_MOUNT/usr/local/bin/provision-mesh.sh"
        rm -f "$TEMP_PROVISION_SCRIPT"

        # Create systemd service for auto-provisioning on first boot

        echo "Creating mesh-provision systemd service..."
        sudo tee "$ROOT_MOUNT/etc/systemd/system/mesh-provision.service" > /dev/null << 'SERVICE_EOF'
[Unit]
Description=Mesh Network First Boot Provisioning
ConditionPathExists=/root/.mesh-not-provisioned
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/provision-mesh.sh
ExecStartPost=/bin/rm -f /root/.mesh-not-provisioned
RemainAfterExit=yes
StandardOutput=journal+console
StandardError=journal+console

[Install]
WantedBy=multi-user.target
SERVICE_EOF

        echo "Creating provisioning trigger flag..."
        sudo touch "$ROOT_MOUNT/root/.mesh-not-provisioned"

        echo "Enabling mesh-provision service..."
        sudo mkdir -p "$ROOT_MOUNT/etc/systemd/system/multi-user.target.wants"
        sudo ln -sf /etc/systemd/system/mesh-provision.service \
                "$ROOT_MOUNT/etc/systemd/system/multi-user.target.wants/mesh-provision.service"

        # Unmount and flash

        echo "Unmounting image..."
        sudo sync
        sudo umount "$ROOT_MOUNT"
        sudo rmdir "$ROOT_MOUNT"
        sudo losetup -d "$LOOP_DEV"

        echo "Wiping target device..."
        prepare_flash_target "$target"
        sudo wipefs -a "$target"

        echo "Flashing image to $target..."
        prepare_flash_target "$target"
        sudo dd if="$TEMP_IMAGE" of="$target" bs=4M status=progress conv=fsync
        sudo sync

        rm -f "$TEMP_IMAGE"

        echo ""
        echo "=============================================="
        echo "           ✅ Flash complete: $target"
        echo "=============================================="
        echo ""
        echo "You can now remove the SD card and boot your"
        echo "Rock 3A. First boot provisioning will run"
        echo "automatically when connected to the internet."
        echo ""
        echo "  - Root password: 1234 (Armbian default)"
        echo "  - SSH username: $RADIO_USER"
        echo "  - SSH password: $RADIO_PW"
        echo ""
        echo " ONCE BOOTED, THE MESH NODE WILL AUTOMATICALLY START"
        echo " SETTING ITSELF UP AND WILL REBOOT MULTIPLE TIMES"
        echo " Just leave it alone, this process takes about ten"
        echo " minutes"
}

# Flash one SD card: Raspberry Pi path (rpi-imager)
# ---------------------------------------------------------------------------
# Operator setup scripts
# ---------------------------------------------------------------------------
# These are embedded in the generated firstrun.sh as one quoted heredoc per
# file, and written out to /var/lib/manet-user-scripts on the node's first
# boot. manet-user-scripts.service runs them once, after radio-setup has
# finished (radio-setup.sh starts it as its last act).
#
# Validation happens BEFORE any card is touched. Baking a syntactically broken
# script into an image is a wasted flash and a node that silently does not do
# what the operator asked; failing here costs nothing.

# Is this file safe to embed in a quoted heredoc, and does it look like a
# script? Echoes a verdict word plus a reason. Never modifies the file.
# Read an operator script and put right the things a Windows editor does to a
# file without telling anyone. Writes the corrected text to $2 and echoes the
# list of corrections, comma separated, so they can be reported. Returns 1 with
# the reason on stdout for the things that cannot be guessed at.
#
# The corrections happen on a copy. The operator's file is never rewritten:
# they wrote it, and a flasher that silently edits the input is worse than one
# that explains itself.
#
# Must stay in step with Read-AdditionalScriptContent in windows.ps1, which
# does exactly this. The two flashers are meant to produce the same image.
normalize_additional_script() {
    local src="$1" dst="$2"
    local fixes=() head3

    if [ ! -s "$src" ]; then
        echo "empty file"; return 1
    fi

    # Encoding, decided by the byte order mark the editor left behind. Notepad
    # writes one for "UTF-8 with BOM" and for "Unicode", which is UTF-16 LE.
    head3=$(head -c 3 "$src" | od -An -tx1 | tr -d ' \n')

    case "$head3" in
        efbbbf*)
            # A BOM sits in front of the shebang, where the kernel does not
            # look, so the node would run nothing at all.
            tail -c +4 "$src" > "$dst"
            fixes+=("byte order mark removed")
            ;;
        fffe*|feff*)
            if ! command -v iconv >/dev/null 2>&1; then
                echo "UTF-16 text and no iconv here to convert it - save it as UTF-8"; return 1
            fi
            if ! iconv -f UTF-16 -t UTF-8 "$src" > "$dst" 2>/dev/null; then
                echo "not valid UTF-16 text"; return 1
            fi
            fixes+=("converted from UTF-16")
            ;;
        *)
            cat "$src" > "$dst"
            ;;
    esac

    # After decoding, not before: a UTF-16 file is full of zero bytes that are
    # not NULs in the text at all. A heredoc is a byte stream through bash, and
    # bash cannot carry a real NUL. This is the one hard technical limit.
    #
    # Detected by size comparison rather than `grep -P '\x00'`, which needs a
    # PCRE-capable grep that is not guaranteed on every host. `tr -d` is POSIX.
    # This cannot be left to the UTF-8 check below: U+0000 is perfectly valid
    # UTF-8, so iconv accepts it happily.
    local raw_bytes text_bytes nul_at
    raw_bytes=$(wc -c < "$dst")
    text_bytes=$(tr -d '\000' < "$dst" | wc -c)
    if [ "$raw_bytes" -ne "$text_bytes" ]; then
        nul_at=$(LC_ALL=C grep -aobUP '\x00' "$dst" 2>/dev/null | head -1 | cut -d: -f1)
        echo "binary content${nul_at:+ (NUL byte at offset $nul_at)} - fetch binaries at run time"
        return 1
    fi

    # Nothing is guessed here. An encoding with no mark could be any of a dozen
    # code pages and picking wrong corrupts the script quietly.
    if command -v iconv >/dev/null 2>&1; then
        if ! iconv -f UTF-8 -t UTF-8 "$dst" >/dev/null 2>&1; then
            echo "not valid UTF-8 text"; return 1
        fi
    fi

    # A shebang with a trailing CR makes the kernel look for an interpreter
    # whose name ends in CR, and the script dies with a bare "not found" that
    # names the right path. The second expression catches a lone CR, which is
    # what windows.ps1's second -replace does.
    if LC_ALL=C grep -q $'\r' "$dst" 2>/dev/null; then
        sed -e 's/\r$//' -e 's/\r/\n/g' "$dst" > "$dst.lf" && mv "$dst.lf" "$dst"
        fixes+=("line endings fixed")
    fi

    # A file with no trailing newline would glue the heredoc delimiter onto its
    # last line, and the delimiter would not be recognised.
    if [ -n "$(tail -c 1 "$dst")" ]; then
        printf '\n' >> "$dst"
        fixes+=("final newline added")
    fi

    local IFS=,
    echo "${fixes[*]}"
    return 0
}

classify_additional_script() {
    local f="$1" name shebang tmp fixes fixed interp note
    name=$(basename "$f")

    # Filename becomes a path on the node and appears in a shell heredoc
    # header, so keep it boring.
    if ! [[ "$name" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
        echo "FAIL filename must match [A-Za-z0-9][A-Za-z0-9._-]*"; return
    fi

    tmp=$(mktemp) || { echo "FAIL could not create a temporary file"; return; }

    # Everything below is judged on the corrected copy, never the original.
    # A UTF-16 file would choke bash -n before it got as far as the syntax.
    if ! fixes=$(normalize_additional_script "$f" "$tmp"); then
        rm -f "$tmp"
        echo "FAIL $fixes"; return
    fi
    fixed=""
    [ -n "$fixes" ] && fixed=" [${fixes//,/, }]"

    # Shebang decides whether this is a script at all. No shebang is a skip,
    # not an error: a README or a notes file living in the directory is
    # perfectly reasonable and must not be executed as root on a mesh node.
    shebang=$(head -1 "$tmp")
    if [[ "$shebang" != '#!'* ]]; then
        rm -f "$tmp"; echo "SKIP no #! on line 1"; return
    fi

    # The interpreter, as a bare name: "#!/usr/bin/env python3" -> python3,
    # "#!/usr/bin/perl -w" -> perl. Used for the syntax check below and for the
    # availability note.
    interp=$(echo "${shebang#\#!}" | awk '{ if ($1 ~ /\/env$/) print $2; else print $1 }')
    interp=$(basename "${interp:-sh}")

    note=""
    case " $ADDITIONAL_SCRIPTS_NODE_INTERPRETERS " in
        *" $interp "*) ;;
        *) note=" - $interp is not installed on a stock node" ;;
    esac

    # Any interpreter is accepted. Only some can be syntax-checked, and only
    # those that can be checked without executing the script:
    #
    #   shell  - bash -n parses without running.
    #   python - ast.parse is a pure parse; imports are not executed.
    #
    # perl is deliberately not checked. `perl -c` executes BEGIN blocks, which
    # would run operator code on the flashing host, and it resolves `use`
    # statements against the host's module path, so a script using a module
    # present on the node but not here would be failed wrongly. A wrong FAIL
    # blocks a flash, which is worse than an unchecked script.
    case "$interp" in
        sh|bash|dash)
            local errs
            if ! errs=$(bash -n "$tmp" 2>&1); then
                rm -f "$tmp"
                echo "FAIL shell syntax error: $(echo "$errs" | head -1 | sed 's|^[^:]*: ||')"
                return
            fi
            rm -f "$tmp"; echo "OK bash -n clean$note$fixed"; return
            ;;
        python|python3|python2)
            if command -v python3 >/dev/null 2>&1; then
                local pycheck='import ast,sys
try:
    ast.parse(open(sys.argv[1], encoding="utf-8", errors="replace").read())
except SyntaxError as e:
    sys.stderr.write("line %s: %s" % (e.lineno, e.msg)); sys.exit(1)'
                local perrs
                if ! perrs=$(python3 -c "$pycheck" "$tmp" 2>&1); then
                    rm -f "$tmp"
                    echo "FAIL python syntax error: $perrs"
                    return
                fi
                rm -f "$tmp"; echo "OK python syntax clean$note$fixed"; return
            fi
            rm -f "$tmp"; echo "OK $interp, not checked (no python3 here)$note$fixed"; return
            ;;
    esac
    rm -f "$tmp"
    echo "OK $interp, not checked$note$fixed"
}

validate_additional_scripts() {
    ADDITIONAL_SCRIPTS=()
    ADDITIONAL_SCRIPTS_BYTES=0

    [ -d "$ADDITIONAL_SCRIPTS_DIR" ] || return 0

    local candidates=()
    while IFS= read -r f; do
        [ -n "$f" ] && candidates+=("$f")
    done < <(find "$ADDITIONAL_SCRIPTS_DIR" -maxdepth 1 -type f -printf '%f\n' 2>/dev/null \
        | grep -v -e '^\.' -e '\.disabled$' -e '\.bak$' -e '\.orig$' -e '~$' \
        | LC_ALL=C sort)

    [ ${#candidates[@]} -eq 0 ] && return 0

    echo ""
    echo "=============================================="
    echo " Additional setup scripts"
    echo "=============================================="
    echo " From: $ADDITIONAL_SCRIPTS_DIR/"
    echo ""

    local failed=0 name path verdict reason
    for name in "${candidates[@]}"; do
        path="$ADDITIONAL_SCRIPTS_DIR/$name"
        local result; result=$(classify_additional_script "$path")
        verdict="${result%% *}"
        reason="${result#* }"

        case "$verdict" in
            OK)
                ADDITIONAL_SCRIPTS+=("$name")
                ADDITIONAL_SCRIPTS_BYTES=$((ADDITIONAL_SCRIPTS_BYTES + $(stat -c %s "$path")))
                printf '   %-36s ok    %s\n' "$name" "$reason"
                ;;
            SKIP) printf '   %-36s SKIP  %s\n' "$name" "$reason" ;;
            FAIL) printf '   %-36s FAIL  %s\n' "$name" "$reason"; failed=1 ;;
        esac
    done

    if [ "$failed" -eq 1 ]; then
        echo ""
        echo " ERROR: one or more scripts did not pass validation."
        echo "        Nothing has been written to any card. Fix the files"
        echo "        above (or rename them to .disabled) and run again."
        exit 1
    fi

    if [ ${#ADDITIONAL_SCRIPTS[@]} -eq 0 ]; then
        echo ""
        echo " Nothing to embed."
        return 0
    fi

    if [ "$ADDITIONAL_SCRIPTS_BYTES" -gt "$ADDITIONAL_SCRIPTS_MAX_BYTES" ]; then
        echo ""
        echo " ERROR: embedded scripts total $ADDITIONAL_SCRIPTS_BYTES bytes," \
             "over the ${ADDITIONAL_SCRIPTS_MAX_BYTES}-byte limit."
        echo "        Have a script fetch the bulk at run time instead: the"
        echo "        node has confirmed internet before these are run."
        exit 1
    fi
    if [ "$ADDITIONAL_SCRIPTS_BYTES" -gt "$ADDITIONAL_SCRIPTS_WARN_BYTES" ]; then
        echo ""
        echo " NOTE: $ADDITIONAL_SCRIPTS_BYTES bytes of scripts is a lot to bake"
        echo "       into an image. Consider fetching large payloads at run time."
    fi

    echo ""
    echo " ${#ADDITIONAL_SCRIPTS[@]} script(s) will be embedded and run ONCE as"
    echo " root on each node, after setup completes."
    echo ""
    echo " Note: firstrun.sh is stored unencrypted on the boot partition and is"
    echo " not deleted. Anyone who reads the card reads these scripts. Do not"
    echo " put private keys or long-lived secrets in them."
    echo "=============================================="
    echo ""
}

# Pick a heredoc terminator that cannot appear in the file. A quoted heredoc
# ends at the first line consisting solely of the delimiter, so an operator
# script that legitimately contains our default -- one that embeds its own
# heredoc, say -- would truncate itself and leave the rest as loose shell.
heredoc_delimiter_for() {
    local f="$1" i=0 delim="MANET_USER_SCRIPT_EOF"
    while LC_ALL=C grep -qxF "$delim" "$f" 2>/dev/null; do
        i=$((i + 1))
        delim="MANET_USER_SCRIPT_EOF_$i"
        [ "$i" -gt 64 ] && { echo "" ; return 1; }
    done
    echo "$delim"
}

# Append the embedding block to an already-generated setup script.
#
# Called AFTER token substitution, deliberately. The flasher rewrites every
# __TOKEN__ in the template with sed; running that over operator content would
# silently rewrite a script that happens to mention __ADMIN_PW__ or any other
# token, which is both wrong and invisible.
append_additional_scripts() {
    local target="$1"
    local block; block=$(mktemp)
    : > "$block"

    # The block is built into a temp file first, then substituted for the
    # anchor line. Doing it in that order means a run with no scripts still
    # strips the marker out of the generated image.
    if [ ${#ADDITIONAL_SCRIPTS[@]} -gt 0 ]; then
        {
            echo ""
            echo "# ===================================================================="
            echo "# Operator setup scripts, embedded at flash time from"
            # Literal, not "$ADDITIONAL_SCRIPTS_DIR": that variable can hold an
            # absolute path, and this comment is baked into every flashed image
            # on a boot partition anyone can read. It should not carry the
            # operator's directory layout. Matches windows.ps1 verbatim.
            echo "# additional-scripts/. Written out here; run once by"
            echo "# manet-user-scripts.service, which radio-setup.sh starts after"
            echo "# provisioning completes."
            echo "# ===================================================================="
            echo 'echo "Writing operator setup scripts..."'
            echo 'mkdir -p /var/lib/manet-user-scripts'
        } > "$block"

        local name path delim tmp
        for name in "${ADDITIONAL_SCRIPTS[@]}"; do
            path="$ADDITIONAL_SCRIPTS_DIR/$name"
            tmp=$(mktemp)

            # The same corrections the validator applied, so what lands on the
            # card is exactly what was checked: byte order mark gone, UTF-16
            # decoded, LF line endings, and the trailing newline the heredoc
            # delimiter needs to be recognised.
            if ! normalize_additional_script "$path" "$tmp" >/dev/null; then
                echo "ERROR: $name could not be read" >&2
                rm -f "$tmp" "$block"
                exit 1
            fi

            # Chosen from the corrected text, not the original: a delimiter
            # that only collides once the CRs are gone would truncate the
            # heredoc on the node.
            delim=$(heredoc_delimiter_for "$tmp")
            if [ -z "$delim" ]; then
                echo "ERROR: could not find a safe heredoc delimiter for $name" >&2
                rm -f "$tmp" "$block"
                exit 1
            fi
            {
                echo ""
                echo "cat > '/var/lib/manet-user-scripts/$name' << '$delim'"
                cat "$tmp"
                echo "$delim"
                echo "chmod 0755 '/var/lib/manet-user-scripts/$name'"
            } >> "$block"
            rm -f "$tmp"
        done

        {
            echo ""
            echo "echo \"Operator setup scripts staged: \$(ls -1 /var/lib/manet-user-scripts | wc -l)\""
        } >> "$block"
    fi

    if grep -qxF "$ADDITIONAL_SCRIPTS_ANCHOR" "$target"; then
        local rendered
        rendered=$(mktemp "$target.XXXXXXXX") || return 1
        if ! awk -v anchor="$ADDITIONAL_SCRIPTS_ANCHOR" -v blockfile="$block" '
            $0 == anchor {
                while ((getline l < blockfile) > 0) print l
                close(blockfile)
                next
            }
            { print }
        ' "$target" > "$rendered" || ! mv -- "$rendered" "$target"; then
            rm -f -- "$rendered" "$block"
            return 1
        fi
    elif [ ${#ADDITIONAL_SCRIPTS[@]} -gt 0 ]; then
        # No anchor in an older or hand-edited template. Appending would be
        # worse than nothing on a script that ends in `reboot`, so refuse
        # rather than silently produce an image whose scripts never run.
        echo "ERROR: '$(basename "$target")' has no anchor line:" >&2
        echo "       $ADDITIONAL_SCRIPTS_ANCHOR" >&2
        echo "       Cannot place the operator setup scripts. Aborting." >&2
        rm -f "$block"
        exit 1
    fi

    rm -f "$block"
    if [ ${#ADDITIONAL_SCRIPTS[@]} -gt 0 ]; then
        echo "Embedded ${#ADDITIONAL_SCRIPTS[@]} operator setup script(s)."
    fi
    return 0
}

flash_rpi() {
        validate_ssh_username || return 1
        local target="$1"

        prepare_release || return 1
        # An offline card carries the OTS bundle, and the radio's certificates
        # name the digest of the bundle it carries.
        prepare_ots_bundle || return 1
        echo "Generating firstrun script from template..."
        sed -e "s|__RELEASE_VERSION__|${RELEASE_VERSION}|g" \
            -e "s|__INSTALL_URL__|${INSTALL_URL}|g" \
            -e "s|__INSTALL_SHA256__|${INSTALL_SHA256}|g" \
            -e "s|__OTS_URL__|$(ots_download "$OTS_URL")|g" \
            -e "s|__OTS_SHA256__|$(ots_download "$OTS_SHA256")|g" \
            -e "s|__OFFLINE_SHA256__|${OFFLINE_TOKEN}|g" \
            -e "s|__HARDWARE_MODEL__|${HARDWARE_MODEL}|g" \
            -e "s|__EUD_CONNECTION__|${EUD_CONNECTION}|g" \
            -e "s|__LAN_AP_SSID__|${LAN_AP_SSID}|g" \
            -e "s|__LAN_AP_KEY__|${LAN_AP_KEY}|g" \
            -e "s|__MAX_EUDS_PER_NODE__|${MAX_EUDS_PER_NODE}|g" \
            -e "s|__INSTALL_MEDIAMTX__|${INSTALL_MEDIAMTX}|g" \
            -e "s|__INSTALL_MUMBLE__|${INSTALL_MUMBLE}|g" \
            -e "s|__VOICE_ENABLED__|${VOICE_ENABLED}|g" \
            -e "s|__MESH_SSID__|${MESH_SSID}|g" \
            -e "s|__MESH_SAE_KEY__|${MESH_SAE_KEY}|g" \
            -e "s|__LAN_CIDR_BLOCK__|${LAN_CIDR_BLOCK}|g" \
            -e "s|__AUTO_CHANNEL__|${AUTO_CHANNEL}|g" \
            -e "s|__RADIO_USER__|${RADIO_USER}|g" \
            -e "s|__RADIO_PW__|${RADIO_PW}|g" \
            -e "s|__REGULATORY_DOMAIN__|${REGULATORY_DOMAIN}|g" \
            -e "s|__HALOW_REGULATORY_DOMAIN__|${HALOW_REGULATORY_DOMAIN}|g" \
            -e "s|__ADMIN_PW__|${ADMIN_PW}|g" \
            -e "s|__AUTO_UPDATE__|${AUTO_UPDATE}|g" \
            "$TEMPLATE_FILE" | tr -d '\r' > "$TEMP_SCRIPT_FILE"

        if [ "$OFFLINE" = 1 ] && [ -n "$OTS_HOST" ]; then
                check_ots_card_size "$target" || return 1
        fi

        # After substitution, never before: operator scripts must not have
        # their own __TOKEN__-looking text rewritten by the sed above.
        if [ -n "${MESH_PROFILE:-}" ]; then
                printf '%s\n' "$MESH_CA_PASSWORD" | python3 "$SCRIPT_DIR/mesh-pki.py" issue "$MESH_PROFILE" "$TEMP_SCRIPT_FILE" \
                    --ots-bundle-hash="$OTS_BUNDLE_HASH" || return 1
        fi
        append_additional_scripts "$TEMP_SCRIPT_FILE"

        prepare_flash_target "$target"
        sudo "$RPI_IMAGER_CMD" --cli "${RPI_IMAGER_ARGS[@]}" "$PI_OS_IMAGE_URL" "$target" --first-run-script "$TEMP_SCRIPT_FILE"

        if [ "$OFFLINE" = 1 ]; then
                echo "Copying the offline setup files to the card..."
                if ! copy_files_to_card "$target" "${OFFLINE_FILES[@]}"; then
                        echo "ERROR: $target was written but is NOT ready for offline setup." >&2
                        echo "       Without internet it cannot set itself up. Flash it again." >&2
                        exit 1
                fi
                if [ -n "$OTS_HOST" ]; then
                        echo "Adding the OpenTAKServer bundle to the card..."
                        if ! add_ots_partition "$target"; then
                                echo "ERROR: $target was written but does NOT carry OpenTAKServer." >&2
                                echo "       Flash it again." >&2
                                exit 1
                        fi
                fi
        fi

        echo ""
        echo "=============================================="
        echo "           ✅ Flash complete: $target"
        echo "=============================================="
        echo "  SSH username: $RADIO_USER"
        echo "  SSH password: $RADIO_PW"
        if [ "$OFFLINE" = 1 ]; then
                echo "  Offline setup: the card carries everything the radio needs,"
                echo "  so it sets itself up without internet."
        fi
        echo ""
        echo " ONCE BOOTED, THE MESH NODE WILL AUTOMATICALLY START"
        echo " SETTING ITSELF UP AND WILL REBOOT MULTIPLE TIMES"
        echo " Just leave it alone, this process takes about ten"
        echo " minutes"
}


ask_mesh_ots() {
        local answer
        OTS_HOST=
        read -rp 'Run OpenTAKServer on this mesh? (y/N): ' answer || return 1
        if [[ ! "$answer" =~ ^[Yy]$ ]]; then
                echo "You can install it later from a radio's web admin page."
                return 0
        fi
        OTS_HOST=tak.mesh.local
        echo 'Every radio gets OpenTAKServer, switched off. Start it on one radio later, in its web admin page.'
}

# Profiles stay on the flashing computer even when the release comes from USB.
select_mesh_profile() {
        local choice saved legacy name verify option
        local paths=() labels=() names=()
        if ! command -v openssl >/dev/null; then
                echo 'ERROR: Install OpenSSL on the flashing computer before using mesh profiles.' >&2
                return 1
        fi
        (umask 077; mkdir -p -- "$MESH_PROFILE_DIR")
        for saved in "$MESH_PROFILE_DIR"/*/config.conf; do
                [ -f "$saved" ] || continue
                name=$(basename "$(dirname "$saved")")
                paths+=("$saved")
                labels+=("$name")
                names+=("$name")
        done
        for legacy in "$CONFIG_DIR"/*.conf; do
                [ -f "$legacy" ] || continue
                name=$(basename "$legacy" .conf)
                local already_imported=false
                for saved in "${names[@]}"; do
                        if [[ "$saved" == "$name" ]]; then already_imported=true; break; fi
                done
                $already_imported && continue
                paths+=("$legacy")
                labels+=("$name (legacy settings)")
        done
        echo 'Are you setting up a new mesh or provisioning a radio on an existing mesh?'
        PS3='Select mesh setup: '
        select choice in 'Set up a new mesh' 'Provision a radio on an existing mesh' 'Cancel'; do
                case $choice in
                        'Set up a new mesh') break ;;
                        'Provision a radio on an existing mesh')
                                if [ "${#paths[@]}" -eq 0 ]; then
                                        echo "No existing profiles in $MESH_PROFILE_DIR. Restore the original profile or choose a new mesh."
                                        continue
                                fi
                                PS3='Select a mesh: '
                                select option in "${labels[@]}" 'Back'; do
                                        [ -n "$option" ] || continue
                                        if [ "$option" = Back ]; then break; fi
                                        saved="${paths[$((10#$REPLY-1))]}"
                                        load_config "$saved"
                                        if [[ "$saved" == "$MESH_PROFILE_DIR/"* ]]; then
                                                MESH_PROFILE=$(dirname "$saved")
                                                read -rsp 'Mesh CA password: ' MESH_CA_PASSWORD
                                                echo
                                                printf '%s\n' "$MESH_CA_PASSWORD" | python3 "$SCRIPT_DIR/mesh-pki.py" check "$MESH_PROFILE"
                                                return $?
                                        fi
                                        echo 'This legacy profile has settings only. If a CA already exists, restore its mesh folder.'
                                        read -rp 'Initialize the first CA for this legacy mesh? (y/N): ' verify
                                        [[ "$verify" =~ ^[Yy]$ ]] || return 1
                                        break
                                done
                                PS3='Select mesh setup: '
                                [ "$option" != Back ] || continue
                                break ;;
                        Cancel) exit 0 ;;
                esac
        done
        while true; do
                read -rp 'Name for the mesh profile: ' name || return 1
                if [[ "$name" =~ ^[A-Za-z0-9][A-Za-z0-9_\ -]{0,62}$ && "$name" != *' ' &&
                      ! "${name^^}" =~ ^(CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])$ &&
                      ! -e "$MESH_PROFILE_DIR/$name" && ! -L "$MESH_PROFILE_DIR/$name" ]]; then break; fi
                echo 'Use a new name with letters, numbers, spaces, hyphens or underscores.'
        done
        if [ "$choice" = 'Set up a new mesh' ]; then ask_questions; fi
        ask_mesh_ots || return 1
        read -rsp 'Set a mesh CA password (at least 12 characters): ' MESH_CA_PASSWORD
        echo
        read -rsp 'Repeat mesh CA password: ' verify
        echo
        if [ "$MESH_CA_PASSWORD" != "$verify" ]; then
                echo 'ERROR: CA passwords do not match.' >&2
                return 1
        fi
        MESH_PROFILE_STAGE=$(mktemp -d "$MESH_PROFILE_DIR/.new-mesh.XXXXXXXX") || return 1
        save_config "$MESH_PROFILE_STAGE/config.conf" || return 1
        printf '%s\n' "$MESH_CA_PASSWORD" | python3 "$SCRIPT_DIR/mesh-pki.py" create "$MESH_PROFILE_STAGE" || return 1
        MESH_PROFILE="$MESH_PROFILE_DIR/$name"
        mv -T -n -- "$MESH_PROFILE_STAGE" "$MESH_PROFILE" || return 1
        if [ -d "$MESH_PROFILE_STAGE" ]; then
                echo 'ERROR: A mesh profile with that name already exists.' >&2
                return 1
        fi
        MESH_PROFILE_STAGE=
        echo "Mesh profile saved in $MESH_PROFILE"
}

# --- Main Script ---

select_mesh_profile || exit 1
select_hardware

# Offline bundles are built for the CM4's Raspberry Pi OS image only.
if [ "$OFFLINE" = 1 ] && [ "$HARDWARE_MODEL" != cm4 ] && [ "$HARDWARE_MODEL" != rpi4 ]; then
        echo "ERROR: Offline setup is available for the Compute Module 4 and Raspberry Pi 4B only." >&2
        exit 1
fi

# --- 1. Check Dependencies ---
echo
echo "--- Checking this computer ---"
echo
if ! preflight_dependencies "$HARDWARE_MODEL"; then
        exit 1
fi

# rpi-imager is resolved separately, because "installed" and "usable" are not
# the same thing for it. Rock 3A writes its image with losetup and never calls it.
if [ "$HARDWARE_MODEL" != "r3a" ]; then
        if ! resolve_rpi_imager; then
                exit 1
        fi
        [ "$OFFLINE" != 1 ] || choose_imager_eject_args
        echo
fi

if [ ! -f "$TEMPLATE_FILE" ]; then
        echo "ERROR: Template file '$TEMPLATE_FILE' not found."
        exit 1
fi

# --- 2b. Validate operator setup scripts ---
validate_ssh_username || exit 1
# Before any device selection, and long before anything is written: a bad
# script here is a wasted flash, and the operator should find out while the
# card is still safely in their hand.
validate_additional_scripts


# --- 3. Acquire image (Rock3A only: checksum verified here) ---
if [ "$HARDWARE_MODEL" = "r3a" ]; then
        acquire_armbian_image
fi

# --- 3b. Offline setup: gather what every card carries ---
if [ "$OFFLINE" = 1 ]; then
        echo "Offline setup: each card gets the install package and the offline bundle."
        prepare_release || exit 1
        prepare_offline_files || exit 1
fi

# --- 3c. OpenTAKServer: fail before any card is written ---
if [ -n "$OTS_HOST" ]; then
        prepare_release || exit 1
        prepare_ots_bundle || exit 1
fi

# --- 4. Multi-SD flash ---

# CM4 goes through its own single-device flow (rpiboot required)
if [ "$HARDWARE_MODEL" = "cm4" ]; then
        select_target_device
        confirm_flash "$TARGET_DEVICE"
        flash_rpi "$TARGET_DEVICE"
        rm -f "$TEMP_SCRIPT_FILE"
        exit 0
fi

# For all other hardware: detect all SD cards upfront, let user pick multiple

flash_multiple_cards() {
        local BOOT_DISK
        BOOT_DISK=$(find_boot_disk)

        while true; do
                echo ""
                echo "=============================================="
                echo "  Insert all SD cards you want to flash now,"
                echo "  then press Enter to detect them."
                echo "=============================================="
                read -p ""

                detect_sd_cards "$BOOT_DISK"

                if [ ${#SD_DEVICES[@]} -eq 0 ]; then
                        echo "No SD cards detected. Please insert cards and try again."
                        continue
                fi

                echo ""
                echo "Detected SD cards:"
                local i=1
                for dev in "${SD_DEVICES[@]}"; do
                        printf "  %d) %s\n" "$i" "$dev"
                        i=$((i + 1))
                done
                echo ""

                local selected_nums
                read -p "Enter card numbers to flash (e.g. 1 2 3), or 'r' to re-scan: " selected_nums

                [[ "$selected_nums" =~ ^[Rr]$ ]] && continue

                # Validate input
                local valid=true
                local nums=()
                for n in $selected_nums; do
                        if ! [[ "$n" =~ ^[0-9]+$ ]] || [ "$n" -lt 1 ] || [ "$n" -gt "${#SD_DEVICES[@]}" ]; then
                                echo "Invalid number: $n (valid range: 1-${#SD_DEVICES[@]})"
                                valid=false
                                break
                        fi
                        nums+=("$n")
                done
                $valid || continue

                [ ${#nums[@]} -eq 0 ] && echo "No cards selected." && continue

                echo ""
                echo "Will flash ${#nums[@]} card(s):"
                for n in "${nums[@]}"; do
                        echo "  - ${SD_DEVICES[$((n-1))]}"
                done
                echo ""
                for n in "${nums[@]}"; do
                        confirm_flash "${SD_DEVICES[$((n-1))]%% *}"
                done

                local FLASH_COUNT=0
                for n in "${nums[@]}"; do
                        local dev_entry="${SD_DEVICES[$((n-1))]}"
                        TARGET_DEVICE=$(echo "$dev_entry" | awk '{print $1}')
                        echo ""
                        echo "=== Flashing card $((FLASH_COUNT+1)) of ${#nums[@]}: $TARGET_DEVICE ==="
                        if [ "$HARDWARE_MODEL" = "r3a" ]; then
                                flash_r3a "$TARGET_DEVICE"
                        else
                                flash_rpi "$TARGET_DEVICE"
                        fi
                        FLASH_COUNT=$((FLASH_COUNT + 1))
                done

                echo ""
                echo "=============================================="
                echo "  Done. $FLASH_COUNT SD card(s) flashed."
                echo "=============================================="
                echo ""
                read -p "Flash another batch with the same settings? (y/N): " again
                again=${again:-n}
                [[ "$again" =~ ^[Yy]$ ]] || break
        done
}

flash_multiple_cards

rm -f "$TEMP_SCRIPT_FILE"
