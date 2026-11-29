#!/bin/bash
# Configure radio roles, networking and services from the stored mesh setup.
. "${MANET_TOOLS_DIR:-$(dirname "${BASH_SOURCE[0]}")}/manet-common.sh" || exit 1
# Finalize radio setup after imaging and first boot.
# Rerun after mesh.conf changes to apply new network settings.

# Lock every entry point before touching logs or provisioning state.
# flock --close prevents children from retaining the lock. Duplicate calls
# leave the active run and its failure state unchanged.
if [[ "${MANET_RADIO_SETUP_LOCKED:-}" != 1 ]]; then
    exec flock --nonblock --conflict-exit-code 0 --close \
        /run/lock/manet-radio-setup.lock \
        env MANET_RADIO_SETUP_LOCKED=1 /bin/bash "$0" "$@"
fi

# Refuse a changed flash-time AP name before resetting provisioning state or
# touching radio files. The same name survives retries and wired-only setup.
AP_BROADCAST_SSID=$(python3 "${MANET_TOOLS_DIR:-/usr/local/bin}/manet_eud_ap.py" setup-ssid) || exit 1

# Append setup output so first boot, post-rename runs, and manual retries
# retain the history needed to diagnose failures.
exec >> >(tee -a /var/log/radio-setup.log) 2>&1
set -x

echo "=============================================================="
printf '%s\n' " radio-setup starting: $(date -Is)"
echo "=============================================================="

# manet-led-status.sh sets the LEDs from the recorded provisioning result.
# An ERR trap would also flag non-zero returns that this script can recover from.

# Provisioning state
# Provisioning takes several reboots and about ten minutes. Record its progress
# so an interrupted run can be identified by manet-provision-status.sh on login.
PROVISION_STATE_FILE="/var/lib/manet-provision.state"
PROVISION_FAIL_FILE="/var/lib/manet-provision.failures"
PROVISION_STARTED=$(date +%s)

# Write verdict $1 and optional finish epoch $2 to PROVISION_STATE_FILE.
# Include PROVISION_STARTED and the current update time in epoch seconds.
provision_state() {
    mkdir -p /var/lib
    {
        printf '%s\n' "STATE=$1"
        echo "PHASE=radio-setup"
        printf '%s\n' "STARTED=$PROVISION_STARTED"
        printf '%s\n' "UPDATED=$(date +%s)"
        [ -n "$2" ] && printf '%s\n' "FINISHED=$2"
    } > "$PROVISION_STATE_FILE"
}

# Record failed steps and continue with the remaining setup. The node may be
# usable, but it will not be marked fully provisioned until all steps succeed.
provision_fail() {
    printf '%s\n' "$1" >> "$PROVISION_FAIL_FILE"
    printf '%s\n' " !! PROVISION FAILURE: $1"
}

# Run a command, recording a failure if it does not succeed.
provision_try() {
    local what="$1"; shift
    if ! "$@"; then
        provision_fail "$what"
        return 1
    fi
    return 0
}

# Finish interrupted installs and keep the conffiles shipped by MANET.
install_packages() {
    DEBIAN_FRONTEND=noninteractive dpkg --force-confdef --force-confold --configure -a || return $?
    if [ "${1:-}" = --update ]; then
        shift
        apt-get update -qq || return $?
    fi
    DEBIAN_FRONTEND=noninteractive apt-get install -y \
        -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold "$@"
}

# Bootstrap qualified DHCP DNS once if fallback/mesh DNS cannot reach apt.
# Bound the wait, including dispatcher locks, and verify DNS after activation.
# The provisioning event does not start AP/mesh/manager services before setup.
# An offline flash leaves apt pointed at the bundle unpacked from the card,
# which needs no network.
MANET_OFFLINE_APT=/etc/apt/apt.conf.d/99manet-offline
have_package_network() {
    [ -f "$MANET_OFFLINE_APT" ] && return 0
    getent hosts deb.debian.org >/dev/null 2>&1 && return 0
    if [ "${PACKAGE_UPLINK_CHECKED:-0}" != 1 ]; then
        PACKAGE_UPLINK_CHECKED=1
        timeout --kill-after=5 180 \
            "${MANET_TOOLS_DIR:-/usr/local/bin}/manet-uplink-dispatch.sh" \
            provision || true
    fi
    getent hosts deb.debian.org >/dev/null 2>&1
}

: > "$PROVISION_FAIL_FILE"
provision_state running

# Install the SSH provisioning banner before setup so logins show
# incomplete work while this script runs.
if [ -x /usr/local/bin/manet-provision-status.sh ]; then
    mkdir -p /etc/update-motd.d
    ln -sf /usr/local/bin/manet-provision-status.sh /etc/update-motd.d/50-manet-provision
fi
if [ -x /usr/local/bin/manet-power-status.sh ]; then
    mkdir -p /etc/update-motd.d
    ln -sf /usr/local/bin/manet-power-status.sh /etc/update-motd.d/55-manet-power
fi

# This loop reads the stored setup variables to set the current config.
# mesh.conf holds keys and passwords, so tracing is off until they are used.
{ set +x; } 2>/dev/null   # secrets follow: keep them out of the trace log
while IFS= read -r line; do
    # Skip empty lines
    if [[ -z "$line" ]]; then
        continue
    fi

    # Split key and value at the first "=".
    key="${line%%=*}"
    value="${line#*=}"

    # Map hyphens to underscores and discard non-name characters.
    sanitized_key=$(printf '%s\n' "$key" | sed 's/-/_/g' | tr -cd '[:alnum:]_')

    # Check if the key is not empty after sanitization
    if [[ -n "$sanitized_key" ]]; then
        # Export the sanitized key as an environment variable with its value.
        export "$sanitized_key=$value"
        printf '%s\n' "Checking config: $sanitized_key"
    fi
done < <(cat /etc/mesh.conf)
set -x

# Look up the current physical interface name for a logical name.
# During provisioning, logical names (wlan0/1/2) may not yet match kernel names.
phys_iface() {
    local logical="$1"
    local phys
    phys=$(grep "^${logical}:" /var/lib/iface_map 2>/dev/null | cut -d: -f2)
    # fall back to logical name if no mapping (post-reboot)
    printf '%s\n' "${phys:-$logical}"
}

# Set a nonempty hostname, falling back to hostname and hosts files.
set_mesh_hostname() {
    local new_hostname="$1"
    [ -n "$new_hostname" ] || return 0

    if hostnamectl set-hostname "$new_hostname" 2>/dev/null; then
        return 0
    fi

    # Persist the fallback and update the local 127.0.1.1 hosts entry.
    printf '%s\n' "$new_hostname" > /etc/hostname 2>/dev/null || true
    if grep -q '^127\.0\.1\.1' /etc/hosts 2>/dev/null; then
        sed -i "s/^127\\.0\\.1\\.1.*/127.0.1.1\t${new_hostname}/" /etc/hosts
    else
        printf '%s\n' "127.0.1.1	${new_hostname}" >> /etc/hosts
    fi
    hostname "$new_hostname" 2>/dev/null || hostnamectl --transient set-hostname "$new_hostname" 2>/dev/null || true
}

# Check USB product/manufacturer text for Morse or HaLow identifiers.
has_usb_morse_device() {
    local dev text

    for dev in /sys/bus/usb/devices/*; do
        [ -d "$dev" ] || continue
        # Match case-insensitive product hints, including mm81 and 802.11ah.
        text="$(cat "$dev/product" "$dev/manufacturer" 2>/dev/null | tr '[:upper:]' '[:lower:]')"
        printf '%s\n' "$text" |
            grep -Eq 'morse|mm81|halow|802\.11ah' && return 0
    done

    return 1
}

# Check whether any network device is bound to a morse-prefixed driver.
has_morse_netdev() {
    local iface driver

    for iface in /sys/class/net/*; do
        [ -e "$iface" ] || continue
        driver="$(basename "$(readlink -f "$iface/device/driver" 2>/dev/null)")"
        [[ "$driver" == morse* ]] && return 0
    done

    return 1
}

echo "Installing morse driver"
mkdir -p /lib/modules/$(uname -r)/extra/morse

# Copy Morse modules when provisioning assets are present. On already-provisioned
# nodes the modules may already be installed and /root/morse_driver may be gone.
if [ -f /root/morse_driver/morse.ko ]; then
    cp /root/morse_driver/morse.ko /lib/modules/$(uname -r)/extra/morse/
else
    echo " > /root/morse_driver/morse.ko not found; keeping existing installed module"
fi

if [ -f /root/morse_driver/dot11ah/dot11ah.ko ]; then
    cp /root/morse_driver/dot11ah/dot11ah.ko /lib/modules/$(uname -r)/extra/morse/
else
    echo " > /root/morse_driver/dot11ah/dot11ah.ko not found; keeping existing installed module"
fi

# Update module dependencies
depmod -a

cp /root/morse_cli/morse_cli /usr/local/bin/ 2>/dev/null || true
chmod +x /usr/local/bin/*

# Write safe Morse options before the first modprobe. Cloned images may carry
# board-specific SPI BCF options that break USB MM81xx probe.
EARLY_REGULATORY_DOMAIN=$(grep "^regulatory_domain=" /etc/mesh.conf 2>/dev/null | cut -d'=' -f2)
EARLY_REGULATORY_DOMAIN=${EARLY_REGULATORY_DOMAIN:-US}
EARLY_HALOW_REGULATORY_DOMAIN=$(grep "^halow_regulatory_domain=" /etc/mesh.conf 2>/dev/null | cut -d'=' -f2)
EARLY_HALOW_REGULATORY_DOMAIN=${EARLY_HALOW_REGULATORY_DOMAIN:-$EARLY_REGULATORY_DOMAIN}
case "$EARLY_REGULATORY_DOMAIN" in
    AT|BE|BG|HR|CY|CZ|DK|EE|FI|FR|DE|GR|HU|IE|IT|LV|LT|LU|MT|NL|PL|PT|RO|SK|SI|ES|SE|GB|CH|NO)
        EARLY_HALOW_REGULATORY_DOMAIN="EU"
        ;;
esac

printf '%s\n' \
    "options cfg80211 ieee80211_regdom=$EARLY_REGULATORY_DOMAIN" \
    > /etc/modprobe.d/cfg80211.conf
EARLY_MORSE_BCF=""
EARLY_MORSE_SPI_CLOCK=""
if [ -f /etc/modprobe.d/morse.conf ] && ! has_usb_morse_device; then
    # Capture the first non-whitespace value after each module option key.
    EARLY_MORSE_BCF=$(grep -oP '(?<=bcf=)\S+' /etc/modprobe.d/morse.conf | head -1)
    EARLY_MORSE_SPI_CLOCK=$(grep -oP '(?<=spi_clock_speed=)\S+' /etc/modprobe.d/morse.conf | head -1)
fi
echo "options morse enable_mcast_whitelist=0 enable_mcast_rate_control=1" > /etc/modprobe.d/morse.conf
printf '%s\n' \
    "options morse country=$EARLY_HALOW_REGULATORY_DOMAIN" \
    >> /etc/modprobe.d/morse.conf
[[ -n "$EARLY_MORSE_BCF" ]] &&
    printf '%s\n' "options morse bcf=$EARLY_MORSE_BCF" \
        >> /etc/modprobe.d/morse.conf
[[ -n "$EARLY_MORSE_SPI_CLOCK" ]] &&
    printf '%s\n' "options morse spi_clock_speed=$EARLY_MORSE_SPI_CLOCK" \
        >> /etc/modprobe.d/morse.conf
if [[ "$EARLY_HALOW_REGULATORY_DOMAIN" == "EU" ]]; then
    echo "options morse enable_auto_duty_cycle=0 enable_auto_mpsw=0" >> /etc/modprobe.d/morse.conf
fi

# Reprobe a present USB card without a netdev using the options above.
if has_usb_morse_device && ! has_morse_netdev; then
    modprobe -r morse 2>/dev/null || true
    modprobe -r dot11ah 2>/dev/null || true
fi

# Activating drivers
modprobe dot11ah
modprobe morse


echo "Applying settings..."
sleep 0.5
{ set +x; } 2>/dev/null   # secrets follow: keep them out of the trace log
if [[ -n "$mesh_key" ]]; then
    KEY=$mesh_key
    echo " > Using the SAE key from mesh.conf"
    sleep 0.5
fi

if [[ -n "$mesh_ssid" ]]; then
    printf '%s\n' " > Setting mesh SSID to: $mesh_ssid"
    MESH_NAME=$mesh_ssid
    sleep 0.5
fi

if [[ -n "$new_root_password" ]]; then
    echo " > Setting root password..."
    printf '%s\n' "root:$new_root_password" | chpasswd
fi

manet_load_ssh_account || exit 1
echo " > Ensuring SSH access for user '$MANET_SSH_USER'..."
id -u "$MANET_SSH_USER" >/dev/null 2>&1 || useradd -m -U -s /bin/bash -G sudo,adm,dialout,cdrom,audio,video,plugdev,games,users,input,netdev,gpio,i2c,spi "$MANET_SSH_USER" || exit 1
usermod -aG sudo,adm,dialout,cdrom,audio,video,plugdev,games,users,input,netdev,gpio,i2c,spi "$MANET_SSH_USER" 2>/dev/null || true
if [[ -n "$new_user_password" ]]; then
    printf '%s\n' "$MANET_SSH_USER:$new_user_password" | chpasswd
elif [[ -n "$radio_password" ]]; then
    printf '%s\n' "$MANET_SSH_USER:$radio_password" | chpasswd
fi

if [[ -n "$ssh_public_key" ]]; then
    echo " > Updating authorized_keys for user '$MANET_SSH_USER'..."
    mkdir -p "$MANET_SSH_HOME/.ssh"
    printf '%s\n' "$ssh_public_key" >> "$MANET_SSH_HOME/.ssh/authorized_keys"
    # Keep the first occurrence of each authorized key across setup reruns.
    awk '!seen[$0]++' "$MANET_SSH_HOME/.ssh/authorized_keys" > /tmp/t
    mv /tmp/t "$MANET_SSH_HOME/.ssh/authorized_keys"
fi
set -x
passwd -u "$MANET_SSH_USER" 2>/dev/null || true
mkdir -p "$MANET_SSH_HOME/.ssh" /etc/ssh/sshd_config.d
chmod 700 "$MANET_SSH_HOME/.ssh"
chown -R "$MANET_SSH_USER:$MANET_SSH_GROUP" "$MANET_SSH_HOME/.ssh"
manet_write_ssh_sudoers || exit 1
cat << EOF > /etc/ssh/sshd_config.d/10-manet.conf
PasswordAuthentication yes
KbdInteractiveAuthentication no
PubkeyAuthentication yes
MaxAuthTries 10
UsePAM yes
PermitRootLogin prohibit-password
EOF
systemctl enable ssh 2>/dev/null || true
systemctl restart ssh 2>/dev/null || true

sleep 0.5
echo "testing acs variable"
if [[ -n "$acs" ]]; then
    printf '%s\n' "acs defined as $acs"
    sleep 0.5
    # Flashers, web UI and mesh-config-sync.py write lowercase y/n.
    # Also accept common hand-edited true values without matching n/no/0/false.
    if [[ "$acs" =~ ^([Yy]|[Yy][Ee][Ss]|1|[Tt][Rr][Uu][Ee])$ ]]; then
        echo " > This mesh will channel hop ..."
    else
        echo " > This mesh will remain on a static channel ..."
    fi
    # node-manager.service runs the same selector before every start.
    /usr/local/bin/node-manager-select.sh || provision_fail "Cannot select the node manager"

fi

sleep 2

# Finish wireless network setup

# Unblock software Wi-Fi switches before units attempt to bring radios up.
cat << 'EOF' > /usr/local/bin/unblock-wifi-rfkill.sh
#!/bin/sh
for rfkill in /sys/class/rfkill/rfkill*; do
    [ -e "$rfkill/type" ] || continue
    [ "$(cat "$rfkill/type" 2>/dev/null)" = "wlan" ] || continue
    [ "$(cat "$rfkill/hard" 2>/dev/null)" = "1" ] && continue
    echo 0 > "$rfkill/soft" 2>/dev/null || true
done
EOF
chmod +x /usr/local/bin/unblock-wifi-rfkill.sh
/usr/local/bin/unblock-wifi-rfkill.sh

# prepare-standard-mesh-iface.sh is shipped by the package.


cat << EOF > /etc/systemd/system/wifi-rfkill-unblock.service
[Unit]
Description=Unblock Wi-Fi rfkill switches
Before=hostapd.service batman-enslave.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/unblock-wifi-rfkill.sh
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF

# A system service to force mesh point mode on the wlan interfaces
cat << EOF > /etc/systemd/system/mesh-interface-setup@.service
[Unit]
Description=Set %I to mesh point mode
Before=wpa_supplicant@%i.service
BindsTo=sys-subsystem-net-devices-%i.device
After=sys-subsystem-net-devices-%i.device

[Service]
Type=oneshot
ExecStartPre=/usr/local/bin/unblock-wifi-rfkill.sh
ExecStartPre=/bin/sleep 1
ExecStart=/usr/local/bin/prepare-standard-mesh-iface.sh %I
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF

mkdir -p /etc/systemd/system/wpa_supplicant@.service.d
cat << EOF > /etc/systemd/system/wpa_supplicant@.service.d/10-mesh-prep.conf
[Unit]
After=wifi-rfkill-unblock.service
Wants=wifi-rfkill-unblock.service

[Service]
ExecStartPre=/usr/local/bin/unblock-wifi-rfkill.sh
ExecStartPre=/usr/local/bin/prepare-standard-mesh-iface.sh %i
EOF

REGULATORY_DOMAIN=$(grep "^regulatory_domain=" /etc/mesh.conf 2>/dev/null | cut -d'=' -f2)
REGULATORY_DOMAIN=${REGULATORY_DOMAIN:-US}  # Default to US if not found
HALOW_REGULATORY_DOMAIN=$(grep "^halow_regulatory_domain=" /etc/mesh.conf 2>/dev/null | cut -d'=' -f2)
HALOW_REGULATORY_DOMAIN=${HALOW_REGULATORY_DOMAIN:-$REGULATORY_DOMAIN}

printf '%s\n' "REGDOMAIN=$REGULATORY_DOMAIN" > /etc/default/crda

# Check whether the supplied country code selects the EU HaLow plan.
uses_eu_halow_region() {
    local domain="$1"

    case "$domain" in
        AT|BE|BG|HR|CY|CZ|DK|EE|FI|FR|DE|GR|HU|IE|IT|LV|LT|LU|MT|NL|PL|PT|RO|SK|SI|ES|SE|GB|CH|NO)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

if [ -z "$HALOW_REGULATORY_DOMAIN" ] || uses_eu_halow_region "$REGULATORY_DOMAIN"; then
    HALOW_REGULATORY_DOMAIN="EU"
fi

# Use an ISO country code such as HR for cfg80211 on 2.4/5 GHz mt7915 radios.
# Morse manages its own PHY with HALOW_REGULATORY_DOMAIN (EU) via modprobe.
# Do not force cfg80211 to synthetic "EU": it fails DFS regdb validation and
# leaves the global domain at WORLD/00.
CFG80211_REGDOM="$REGULATORY_DOMAIN"


# Finish a bounded enumeration window before overwriting role files. This
# catches late netdevs, driver binding, and same-count device/name changes.
if ! python3 /usr/local/bin/manet-wait-radios.py; then
    provision_fail "wireless enumeration did not settle; retry radio-setup"
    provision_state incomplete "$(date +%s)"
    exit 1
fi

# === INTERFACE DETECTION ===

# Detect interfaces, classify by type
mesh_ifaces=()
halow_ifaces=()
nonmesh_ifaces=()
# The board's onboard Wi-Fi goes first, so it always takes the wlan3 pin.
onboard_ifaces=()


# Classify an interface by Morse driver or missing Wi-Fi anchor frequencies.
is_halow_iface() {
    local iface="$1"
    local driver phyname

    driver="$(iface_driver "$iface")"
    [[ "$driver" == morse* ]] && return 0

    # Fallback: USB HaLow adapters may report a USB driver name instead of
    # morse via sysfs.  A wireless phy with no standard 2.4/5 GHz frequencies
    # is a sub-GHz (HaLow) device.
    phyname="$(iface_phy "$iface")"
    [[ -z "$phyname" ]] && return 1

    if ! iw phy "$phyname" info 2>/dev/null | grep -q "2412\.0 MHz" && \
       ! iw phy "$phyname" info 2>/dev/null | grep -q "5180\.0 MHz"; then
        return 0
    fi

    return 1
}


# Check whether the interface PHY lists the supplied frequency in MHz.
iface_supports_freq() {
    local iface="$1"
    local freq="$2"
    local phyname
    phyname="$(iface_phy "$iface")"
    [[ -n "$phyname" ]] && iw phy "$phyname" info 2>/dev/null | grep -q "${freq}\\.0 MHz"
}

# Print the mesh startup frequency in MHz, or empty if no band is found.
# Honor the saved 5 GHz role before probing the two Wi-Fi anchors.
iface_mesh_freq() {
    local iface="$1"
    local phyname
    # A dual-band interface assigned to the 5 GHz role must start there.
    if [ "$iface" = "$(cat /var/lib/mesh_5_if 2>/dev/null)" ]; then
        echo "5180"
        return
    fi
    phyname="$(iface_phy "$iface")"
    [[ -z "$phyname" ]] && echo "" && return

    if iw phy "$phyname" info 2>/dev/null | grep -q "2412\\.0 MHz"; then
        echo "2412"
    elif iw phy "$phyname" info 2>/dev/null | grep -q "5180\\.0 MHz"; then
        echo "5180"
    else
        echo ""
    fi
}

# Preserve the local Wi-Fi profile while rebuilding baseline radio roles.
systemctl stop manet-wifi-uplink.service 2>/dev/null || true
python3 /usr/local/bin/manet_wifi_uplink.py setup-begin || exit 1

# iw lists PHY headings and netdevs. Extract only Interface records.
for iface in $(iw dev | awk '$1 == "Interface" {print $2}'); do
    if is_halow_iface "$iface"; then
        halow_ifaces+=("$iface")
    elif is_nonmesh_wifi "$iface"; then
        onboard_ifaces+=("$iface")
    elif iface_supports_mesh "$iface"; then
        mesh_ifaces+=("$iface")
    else
        nonmesh_ifaces+=("$iface")
    fi
done
nonmesh_ifaces=("${onboard_ifaces[@]}" "${nonmesh_ifaces[@]}")

# Assign standard mesh roles by capabilities, not array position or wlanX name.
# Prefer single-band matches, then distinct devices supporting each lobby
# frequency. A missing band keeps its role empty, including on one-radio nodes.
mesh_24=""
mesh_5=""
if [ "${#mesh_ifaces[@]}" -gt 0 ]; then

    for iface in "${mesh_ifaces[@]}"; do
        if iface_supports_freq "$iface" 2412 && ! iface_supports_freq "$iface" 5180; then
            mesh_24="$iface"
            break
        fi
    done
    for iface in "${mesh_ifaces[@]}"; do
        if iface_supports_freq "$iface" 5180 && ! iface_supports_freq "$iface" 2412; then
            mesh_5="$iface"
            break
        fi
    done
    [ -z "$mesh_24" ] && for iface in "${mesh_ifaces[@]}"; do
        iface_supports_freq "$iface" 2412 && mesh_24="$iface" && break
    done
    [ -z "$mesh_5" ] && for iface in "${mesh_ifaces[@]}"; do
        [ "$iface" = "$mesh_24" ] && continue
        iface_supports_freq "$iface" 5180 && mesh_5="$iface" && break
    done

    reordered=()
    [ -n "$mesh_24" ] && reordered+=("$mesh_24")
    [ -n "$mesh_5" ] && reordered+=("$mesh_5")
    for iface in "${mesh_ifaces[@]}"; do
        [ "$iface" = "$mesh_24" ] && continue
        [ "$iface" = "$mesh_5" ] && continue
        reordered+=("$iface")
    done
    mesh_ifaces=("${reordered[@]}")
fi

# Create directory and files (supports wired-only configs if arrays are empty)
mkdir -p /var/lib
> /var/lib/mesh_if
> /var/lib/mesh_24_if
> /var/lib/mesh_5_if
> /var/lib/halow_if
> /var/lib/no_mesh_if
> /var/lib/iface_map   # runtime_name:physical_name for provisioning MAC lookups

# Persist live netdev names until udev renames them. Premature logical names
# can swap HaLow and non-mesh roles. iface_map stays an identity map for
# phys_iface(). Save target names only immediately before the rename reboot.
for iface in "${mesh_ifaces[@]}"; do
    printf '%s\n' "$iface" >> /var/lib/mesh_if
    printf '%s\n' "$iface:$iface" >> /var/lib/iface_map
    printf '%s\n' " > Mapped $iface (mesh)"
done
[ -z "$mesh_24" ] || printf '%s\n' "$mesh_24" > /var/lib/mesh_24_if
[ -z "$mesh_5" ] || printf '%s\n' "$mesh_5" > /var/lib/mesh_5_if
for iface in "${halow_ifaces[@]}"; do
    printf '%s\n' "$iface" >> /var/lib/halow_if
    printf '%s\n' "$iface:$iface" >> /var/lib/iface_map
    printf '%s\n' " > Mapped $iface (HaLow)"
done
for iface in "${nonmesh_ifaces[@]}"; do
    printf '%s\n' "$iface" >> /var/lib/no_mesh_if
    printf '%s\n' "$iface:$iface" >> /var/lib/iface_map
    printf '%s\n' " > Mapped $iface (non-mesh)"
done

# Log what we found
echo "Interface detection complete:"
printf '%s\n' "  Mesh-capable: ${#mesh_ifaces[@]} (${mesh_ifaces[*]})"
printf '%s\n' "  Mesh 2.4 role: $(cat /var/lib/mesh_24_if 2>/dev/null || true)"
printf '%s\n' "  Mesh 5.0 role: $(cat /var/lib/mesh_5_if 2>/dev/null || true)"
printf '%s\n' "  HaLow: ${#halow_ifaces[@]} (${halow_ifaces[*]})"
printf '%s\n' "  Non-mesh: ${#nonmesh_ifaces[@]} (${nonmesh_ifaces[*]})"
echo "  Logical mapping:"
cat /var/lib/iface_map

# === AP INTERFACE SELECTION (for wireless/auto EUD modes) ===

AP_INTERFACE=""
> /var/lib/ap_interface
> /var/lib/ap_mesh_band

if [[ "$eud" == "wireless" ]] || [[ "$eud" == "auto" ]]; then
    printf '%s\n' "EUD mode is $eud - selecting AP interface..."

    # Priority 1: Use non-mesh interface if available (RPi 5 onboard)
    if [ -s /var/lib/no_mesh_if ]; then
        AP_INTERFACE=$(head -1 /var/lib/no_mesh_if)
        printf '%s\n' " > Using non-mesh interface for AP: $AP_INTERFACE"

    # Priority 2: Find 5GHz-capable interface from mesh interfaces
    elif [ -s /var/lib/mesh_if ]; then
        echo " > Searching for 5GHz-capable mesh interface..."
        for iface in $(cat /var/lib/mesh_if); do
            # Convert wiphy number to phyN and look for a 5xxx MHz entry.
            PHY=$(iw dev "$iface" info | grep wiphy | awk '{print "phy" $2}')
            if iw phy "$PHY" info 2>/dev/null | grep " 5[0-9][0-9][0-9]" >/dev/null; then
                AP_INTERFACE="$iface"
                printf '%s\n' " > Found 5GHz-capable interface: $AP_INTERFACE"
                break
            fi
        done

        if [ -z "$AP_INTERFACE" ]; then
            echo "WARNING: No 5GHz-capable interface found. Using first mesh interface."
            AP_INTERFACE=$(head -1 /var/lib/mesh_if)
        fi
    else
        echo "ERROR: No suitable interface found for AP!"
        AP_INTERFACE=""
    fi

    # Save AP interface selection and remove it from mesh_if so batman-enslave
    # doesn't try to enslave it (which would make it unavailable for hostapd).
    if [ -n "$AP_INTERFACE" ]; then
        printf '%s\n' "$AP_INTERFACE" > /var/lib/ap_interface
        printf '%s\n' "AP interface selected: $AP_INTERFACE"
        sed -i "/^${AP_INTERFACE}$/d" /var/lib/mesh_if
        if [ "$(cat /var/lib/mesh_24_if 2>/dev/null)" = "$AP_INTERFACE" ]; then
            echo 2.4 > /var/lib/ap_mesh_band
            > /var/lib/mesh_24_if
        fi
        if [ "$(cat /var/lib/mesh_5_if 2>/dev/null)" = "$AP_INTERFACE" ]; then
            echo 5 > /var/lib/ap_mesh_band
            > /var/lib/mesh_5_if
        fi
        printf '%s\n' " > Removed $AP_INTERFACE from mesh_if (reserved for AP)"
    fi
fi

# === CLEANUP STALE PER-INTERFACE SERVICES AND CONFIGS ===
# Disable per-interface supplicant services whose targets no longer hold
# their assigned roles, including after .link renames.

# Keep only failures from before radio service changes on the rename boot.
RADIO_SETUP_BOOT_ID=$(cat /proc/sys/kernel/random/boot_id)
declare -A rename_failed_units=()
if [ -s /var/lib/radio-setup-reboot-pending ] &&
    [ "$(cat /var/lib/radio-setup-reboot-pending)" != "$RADIO_SETUP_BOOT_ID" ]; then
    while read -r unit rest; do
        [ -n "$unit" ] || continue
        rename_failed_units[$unit]=$(systemctl show "$unit" \
            -p ActiveState -p StateChangeTimestampMonotonic 2>/dev/null)
    done < <(systemctl list-units --failed --plain --no-legend \
        'wpa_supplicant@*.service' 'wpa_supplicant-s1g-*.service' \
        hostapd.service 2>/dev/null)
fi
rm -f /var/lib/radio-setup-reboot-pending

# Clear only unchanged failures captured in rename_failed_units before setup.
reset_rename_failures() {
    local unit state
    for unit in "${!rename_failed_units[@]}"; do
        state=$(systemctl show "$unit" \
            -p ActiveState -p StateChangeTimestampMonotonic 2>/dev/null) || continue
        [[ "$state" == *ActiveState=failed* ]] || continue
        [ "$state" = "${rename_failed_units[$unit]}" ] || continue
        systemctl reset-failed "$unit" 2>/dev/null || true
    done
}

current_mesh="$(cat /var/lib/mesh_if 2>/dev/null | tr '\n' ' ')"
current_halow="$(cat /var/lib/halow_if 2>/dev/null | tr '\n' ' ')"

# Disable stale units matching $1, retaining interfaces in the $2 word list.
cleanup_iface_service() {
    local svc_pattern="$1"   # e.g. "wpa_supplicant@wlan*.service"
    local valid_list="$2"    # Space-separated interfaces to keep.
    local svc iface link

    # Find enabled units by looking at symlinks in target wants directories.
    # This catches both concrete units and instantiated template units.
    for link in /etc/systemd/system/*.wants/$svc_pattern \
                /etc/systemd/system/*.requires/$svc_pattern; do
        [ -L "$link" ] || continue
        svc="$(basename "$link")"

        # Extract wlanN from either @wlanN or -wlanN service suffixes.
        iface="$(printf '%s\n' "$svc" |
            sed -E 's/.*[@-](wlan[0-9]+)\.service$/\1/')"
        [[ "$iface" == "$svc" ]] && continue

        if ! printf '%s\n' " $valid_list " | grep -q " $iface "; then
            printf '%s%s\n' \
                " > Disabling stale service: $svc (iface $iface no longer " \
                "in role)"
            systemctl disable --now "$svc" 2>/dev/null || true
            systemctl reset-failed "$svc" 2>/dev/null || true
        fi
    done

    # Also find loaded/failed units without enable symlinks, including
    # manually started or disabled instances still held by systemd.
    for svc in $(systemctl list-units --all --no-legend --state=failed,loaded "$svc_pattern" 2>/dev/null | awk '{print $1}'); do
        # Extract wlanN from either @wlanN or -wlanN service suffixes.
        iface="$(printf '%s\n' "$svc" |
            sed -E 's/.*[@-](wlan[0-9]+)\.service$/\1/')"
        [[ "$iface" == "$svc" ]] && continue

        if ! printf '%s\n' " $valid_list " | grep -q " $iface "; then
            printf '%s\n' " > Cleaning up stale runtime instance: $svc"
            systemctl stop "$svc" 2>/dev/null || true
            systemctl reset-failed "$svc" 2>/dev/null || true
        fi
    done
}

cleanup_iface_service 'wpa_supplicant@wlan*.service' "$current_mesh"
cleanup_iface_service 'wpa_supplicant-s1g-wlan*.service' "$current_halow"
cleanup_iface_service 'halow-txpower-wlan*.service' "$current_halow"

# Remove supplicant configs for interfaces without a wireless role.
# mesh-boot-lobby.service copies every *-lobby.conf at boot, so leftover
# files would recreate unused configs.
all_wireless_roles="$current_mesh $current_halow"
for conf in /etc/wpa_supplicant/wpa_supplicant-wlan*.conf; do
    [ -e "$conf" ] || continue
    # Strip live/lobby suffixes to compare the wlanN name with saved roles.
    iface="$(basename "$conf" | sed -E 's/^wpa_supplicant-(wlan[0-9]+).*/\1/')"
    if ! printf '%s\n' " $all_wireless_roles " | grep -q " $iface "; then
        printf '%s\n' " > Removing stale wpa_supplicant config: $conf"
        rm -f "$conf"
    fi
done

# === CONFIGURE MESH INTERFACES (excluding AP if needed) ===

# Pin the first two band-ordered mesh radios to wlan0/1, HaLow to wlan2,
# and non-mesh AP to wlan3. Setup uses live names until the next boot.
# The early boot helper resolves occupied-name swaps before networkd and
# radio services start because udev cannot swap them alone.
provision_try "cannot enable radio name reconciliation" \
    systemctl enable manet-radio-names.service
rm -f /etc/systemd/network/10-wlan*.link

# Print the named interface MAC from sysfs.
iface_mac() {
    cat "/sys/class/net/$1/address" 2>/dev/null
}

declare -A pinned_names=()
# Pin the target name in $1 to the live interface in $2 by MAC.
# Record successful writes in pinned_names for role staging before reboot.
write_link_file() {
    local target_name="$1"
    local iface="$2" mac
    mac=$(iface_mac "$iface")
    [[ -z "$mac" ]] && return

cat <<-EOF > /etc/systemd/network/10-${target_name}.link || return 1
[Match]
MACAddress=$mac
Type=wlan

[Link]
Name=$target_name
EOF
    pinned_names[$iface]="$target_name"
    printf '%s\n' " > Pinning $target_name to MAC $mac"
}

# Order mesh interfaces by detected band. Omit absent bands.
[ "${#mesh_ifaces[@]}" -gt 0 ] && write_link_file wlan0 "${mesh_ifaces[0]}"
[ "${#mesh_ifaces[@]}" -gt 1 ] && write_link_file wlan1 "${mesh_ifaces[1]}"
[ "${#halow_ifaces[@]}" -gt 0 ] && write_link_file wlan2 "${halow_ifaces[0]}"
[ "${#nonmesh_ifaces[@]}" -gt 0 ] && write_link_file wlan3 "${nonmesh_ifaces[0]}"
printf '%s\n' "MESH_NAME=\"$MESH_NAME\"" > /etc/default/mesh


# If .link target names differ from live names, schedule setup after the
# rename reboot to refresh stale role files.
needs_rerun=0
# Set needs_rerun when target $1 differs from a nonempty live name in $2.
check_rename() {
    local target="$1"
    local current="$2"
    [[ -z "$current" ]] && return
    [[ "$target" == "$current" ]] && return
    printf '%s\n' " > Rename pending: $current -> $target (next boot)"
    needs_rerun=1
}

for iface in "${!pinned_names[@]}"; do
    check_rename "${pinned_names[$iface]}" "$iface"
done

if [ "$needs_rerun" -eq 1 ]; then
    echo " > Interface renames staged. Scheduling post-reboot re-run."
    # The first-boot unit already retries until setup succeeds. A second unit
    # would run the same setup concurrently after the rename reboot. Enabling
    # this unit also covers renames requested by a later manual setup run.
    if provision_try "cannot schedule post-rename setup" \
        systemctl enable radio-setup-run-once.service; then
        printf '%s\n' "$RADIO_SETUP_BOOT_ID" > /var/lib/radio-setup-reboot-pending
    fi
else
    echo " > Interface names already match desired layout, no rename needed"
fi

# Mesh (SAE) supplicant config for one interface. Used for the mesh interfaces
# below and the AP candidate. Wired-EUD transitions restart its supplicant
# through ethernet-autodetect, so it needs a config even while the service
# is disabled.
write_mesh_wpa_conf() {
    local iface="$1" freq="$2"
    # With ACS off, replace the anchor MHz value with the saved band plan.
    if [[ ! "$acs" =~ ^([Yy]|[Yy][Ee][Ss]|1|[Tt][Rr][Uu][Ee])$ ]]; then
        local band="2.4"
        [ "$freq" -lt 5000 ] || band="5"
        freq=$(python3 /usr/local/bin/manet_static_channels.py get "$band") || {
            provision_fail "Cannot load static channel plan for $iface"
            return 1
        }
    fi
# SAE protects mesh admission. BATMAN handles forwarding above the radio.
# Keep both live and boot copies on the same chosen frequency.
cat <<-EOF > /etc/wpa_supplicant/wpa_supplicant-$iface-lobby.conf
ctrl_interface=/var/run/wpa_supplicant
country=$CFG80211_REGDOM
update_config=1
sae_pwe=1
ap_scan=2
mesh_max_inactivity=10
network={
    ssid="$MESH_NAME"
    mode=5
    frequency=${freq}
    max_oper_chwidth=0
    disable_ht40=1
    key_mgmt=SAE
    sae_password="$KEY"
    ieee80211w=2
    mesh_fwding=0
    group_rekey=0
}
EOF
    cp /etc/wpa_supplicant/wpa_supplicant-$iface-lobby.conf \
       /etc/wpa_supplicant/wpa_supplicant-$iface.conf
}

for WLAN in $(cat /var/lib/mesh_if); do
    # Defer config writes while renames are pending. The post-reboot run
    # writes them under the final names.
    if [ "$needs_rerun" -eq 1 ]; then
        printf '%s%s\n' \
            " > Rename pending: deferring wpa config for $WLAN to " \
            "post-reboot re-run"
        continue
    fi

    # Skip this interface if it's the AP interface
    if [[ -n "$AP_INTERFACE" ]] && [[ "$WLAN" == "$AP_INTERFACE" ]]; then
        printf '%s\n' " > Skipping $WLAN (will be used as AP)"
        continue
    fi

    FREQ=$(iface_mesh_freq "$WLAN")
    if [[ -z "$FREQ" ]]; then
        printf '%s\n' " > WARNING: Cannot determine band for $WLAN, skipping"
        continue
    fi

    printf '%s\n' " > Setting SAE key/SSID for $WLAN (${FREQ} MHz) ..."
    write_mesh_wpa_conf "$WLAN" "$FREQ" || {
        provision_fail "Cannot write mesh supplicant configuration for $WLAN"
        provision_state incomplete "$(date +%s)"
        exit 1
    }

    # Match the MAC from ip a for the live name returned by phys_iface.
    # The 1532-byte hard-interface MTU leaves space above the IP payload.
    # Create the network interface config
cat <<-EOF > /etc/systemd/network/30-$WLAN.network
[Match]
MACAddress=$(ip a | grep -A1 "$(phys_iface $WLAN)" | awk '/ether/ {print $2}')

[Network]

[Link]
RequiredForOnline=no
MTUBytes=1532
EOF

    printf '%s\n' " > Enabling $WLAN for mesh use ..."
    systemctl enable wpa_supplicant@$WLAN.service
done

# Configs have been reset to their startup frequencies. Discovery is explicit
# after initialization because rotating rendezvous can share a data channel.
rm -f /run/manet-rendezvous.json

# === CONFIGURE AP INTERFACE (if wireless/auto mode) ===

# Retire independent AP boot jobs even when this setup selects wired-only
# operation. Hostapd owns preparation and the guarded power post-start action.
systemctl disable --now ap-interface-setup.service 2>/dev/null || true
rm -f /etc/systemd/system/ap-interface-setup.service
rm -f /etc/systemd/system/multi-user.target.wants/ap-interface-setup.service
systemctl disable --now ap-txpower.service 2>/dev/null || true
rm -f /etc/systemd/system/multi-user.target.wants/ap-txpower.service

HOST_MAC=$(python3 /usr/local/bin/manet_eud_ap.py suffix) || {
    provision_fail "Cannot determine the node identity suffix"
    provision_state incomplete "$(date +%s)"
    exit 1
}

if [[ -n "$AP_INTERFACE" ]] && [ "$needs_rerun" -eq 1 ]; then
    echo " > Rename pending - deferring AP config to post-reboot re-run"
elif [[ -n "$AP_INTERFACE" ]]; then
    printf '%s\n' "Configuring $AP_INTERFACE as access point..."

    # Keep a mesh config for the AP candidate. Wired-EUD transitions use
    # ethernet-autodetect to start wpa_supplicant@$AP_INTERFACE on demand
    # while leaving the service disabled.
    AP_MESH_FREQ=$(iface_mesh_freq "$AP_INTERFACE")
    if [[ -n "$AP_MESH_FREQ" ]]; then
        printf '%s%s\n' \
            " > Writing mesh config for $AP_INTERFACE (${AP_MESH_FREQ} MHz," \
            " service left disabled)"
        write_mesh_wpa_conf "$AP_INTERFACE" "$AP_MESH_FREQ"
    else
        printf '%s%s\n' \
            " > WARNING: cannot determine mesh band for $AP_INTERFACE, no " \
            "mesh config written"
    fi

    # Create networkd config for AP interface (unmanaged, hostapd will control it)
    cat <<-EOF > /etc/systemd/network/30-${AP_INTERFACE}.network
[Match]
Name=$AP_INTERFACE

[Link]
Unmanaged=yes
ActivationPolicy=manual
EOF

    # Get configuration from mesh.conf
    { set +x; } 2>/dev/null   # secrets follow: keep them out of the trace log
    while IFS= read -r line; do
        [[ -z "$line" || "$line" =~ ^[[:space:]]*# ]] && continue
        key="${line%%=*}"
        value="${line#*=}"
        case "$key" in
            lan_ap_ssid) LAN_AP_SSID="$value" ;;
            lan_ap_key) LAN_AP_KEY="$value" ;;
            max_euds_per_node) MAX_EUDS="$value" ;;
            ipv4_network) IPV4_NETWORK="$value" ;;
        esac
    done < /etc/mesh.conf
    set -x

    # Calculate DHCP pool based on max EUDs
    # HostMin is the first usable IPv4 in the configured mesh subnet.
    CALC_OUTPUT=$(manet-ipcalc.sh "$IPV4_NETWORK" 2>/dev/null)
    FIRST_IP=$(printf '%s\n' "$CALC_OUTPUT" | awk '/HostMin/ {print $2}')

    # Start pool at IP 6
    DHCP_START="${FIRST_IP%.*}.$((${FIRST_IP##*.} + 5))"

    PREFIX=$(printf '%s\n' "$IPV4_NETWORK" | cut -d'/' -f2)
    HOST_BITS=$((32 - PREFIX))
    TOTAL_IPS=$((2**HOST_BITS - 2))
    MAX_NODES=$((TOTAL_IPS / (1 + MAX_EUDS)))
    POOL_SIZE=$((MAX_NODES * MAX_EUDS))

    POOL_END_OFFSET=$((5 + POOL_SIZE - 1))
    DHCP_END="${FIRST_IP%.*}.$((${FIRST_IP##*.} + POOL_END_OFFSET))"

    printf '%s%s\n' \
        " > DHCP pool: $DHCP_START - $DHCP_END (${POOL_SIZE} IPs for " \
        "${MAX_EUDS} EUDs × ${MAX_NODES} nodes)"

    # Detect 5 GHz capability to pick the right hw_mode and default channel
    if iface_supports_freq "$AP_INTERFACE" 5180; then
        AP_HW_MODE="a"
        AP_CHANNEL="${lan_ap_channel:-36}"
        AP_80211AC="ieee80211ac=1"
    else
        AP_HW_MODE="g"
        AP_CHANNEL="${lan_ap_channel:-11}"
        AP_80211AC=""
    fi

    cat <<-EOF > /etc/hostapd/hostapd.conf
interface=$AP_INTERFACE
bridge=br0
driver=nl80211
ssid=$AP_BROADCAST_SSID
country_code=$REGULATORY_DOMAIN
ieee80211d=1

# hw_mode=a for 5 GHz interfaces, hw_mode=g for 2.4 GHz
hw_mode=$AP_HW_MODE
channel=$AP_CHANNEL
ieee80211n=1
$AP_80211AC
wmm_enabled=1

# WPA2 security
auth_algs=1
wpa=2
wpa_key_mgmt=WPA-PSK
wpa_pairwise=CCMP
rsn_pairwise=CCMP
# ieee80211w=1 (PMF-optional): protect deauth/disassoc for clients that
# negotiate PMF, without refusing clients that do not support it.
ieee80211w=1
wpa_passphrase=$LAN_AP_KEY
EOF

# ap-txpower.service is packaged, role-aware, and is not independently enabled.
# Hostapd's ExecStartPost applies its cap on every actual AP start.
    # Enable proxy ARP on br0 for EUD routing
    cat <<-EOF >> /etc/sysctl.d/99-mesh.conf

# Proxy ARP for EUD clients
net.ipv4.conf.br0.proxy_arp=1
EOF
    sysctl -p /etc/sysctl.d/99-mesh.conf

    # Load the generated units and the shipped hostapd preparation drop-in
    # before any startup path can launch the AP.
    systemctl daemon-reload
    systemctl unmask dnsmasq.service
    systemctl enable dnsmasq.service

    if [[ "$eud" == "wireless" ]]; then
        echo " > Wireless mode: Enabling and starting AP services"
        systemctl unmask hostapd.service
        systemctl enable hostapd.service
        systemctl restart hostapd.service 2>/dev/null || true
        systemctl restart dnsmasq.service 2>/dev/null || true
        systemctl restart ap-txpower.service 2>/dev/null || true
    else
        systemctl unmask hostapd.service
        echo " > Auto mode: AP services staged (ethernet-autodetect will manage)"
        systemctl disable hostapd.service
        # Restart active hostapd to bind the interface in its current config.
        # After rename, its previous name can identify another radio, including
        # HaLow. ethernet-autodetect still decides whether auto mode starts AP.
        if systemctl is-active --quiet hostapd.service; then
            printf '%s\n' " > Restarting running hostapd onto $AP_INTERFACE"
            systemctl restart hostapd.service 2>/dev/null || true
        fi
    fi

    printf '%s\n' "AP configuration complete for $AP_INTERFACE"
fi

# === CONFIGURE CLIENT AP (if exists and not used for mesh AP) ===

for WLAN in $(cat /var/lib/no_mesh_if | head -n 1); do
    # Skip if this is already the AP interface
    if [[ -n "$AP_INTERFACE" ]] && [[ "$WLAN" == "$AP_INTERFACE" ]]; then
        continue
    fi

    printf '%s\n' " > Setting up $WLAN as a client AP ..."
    echo "   > creating networkd file ..."

cat <<- EOF > /etc/systemd/network/30-$WLAN.network
[Match]
Name=$WLAN

[Link]
Unmanaged=yes
ActivationPolicy=manual
EOF

    systemctl enable mesh-interface-setup@$WLAN
done

# === HALOW CONFIGURATION ===

for WLAN in $(cat /var/lib/halow_if | head -n 1); do
    if [ "$needs_rerun" -eq 1 ]; then
        printf '%s%s\n' \
            " > Rename pending: deferring HaLow wpa config for $WLAN to " \
            "post-reboot re-run"
        continue
    fi

    printf '%s\n' " > Setting up $WLAN for HaLow use ..."

    # Match the MAC from ip a for the live name returned by phys_iface.
    # The 1532-byte hard-interface MTU leaves space above the IP payload.
    # Create the network interface config
cat <<-EOF > /etc/systemd/network/30-$WLAN.network
[Match]
MACAddress=$(ip a | grep -A1 "$(phys_iface $WLAN)" | awk '/ether/ {print $2}')

[Network]

[Link]
RequiredForOnline=no
MTUBytes=1532
EOF

    rm -f /etc/wpa_supplicant/*${WLAN}* 2>/dev/null

    # US starts on channel 10 at 907 MHz, 2 MHz wide, operating class 69.
    # Other regions use channel 1/class 66 from the EU 1 MHz template.
    if [[ "$HALOW_REGULATORY_DOMAIN" == "US" ]]; then
cat << EOF > /etc/wpa_supplicant/wpa_supplicant-$WLAN-s1g.conf
country="US"
ctrl_interface=/var/run/wpa_supplicant_s1g
sae_pwe=1
max_peer_links=10
mesh_fwding=0
mesh_max_inactivity=300
network={
    ssid="$mesh_ssid"
    key_mgmt=SAE
    mode=5
    channel=10
    op_class=69
    country="US"
    s1g_prim_chwidth=1
    s1g_prim_1mhz_chan_index=1
    dtim_period=1
    mesh_rssi_threshold=-85
    dot11MeshHWMPRootMode=0
    dot11MeshGateAnnouncements=0
    mbca_config=1
    mbca_min_beacon_gap_ms=25
    mbca_tbtt_adj_interval_sec=60
    dot11MeshBeaconTimingReportInterval=10
    mbss_start_scan_duration_ms=2048
    mesh_beaconless_mode=0
    mesh_dynamic_peering=0
    sae_password="$mesh_key"
    pairwise=CCMP
    ieee80211w=2
    beacon_int=1000
    group_rekey=0
}
EOF
    else
cat << EOF > /etc/wpa_supplicant/wpa_supplicant-$WLAN-s1g.conf
country="$HALOW_REGULATORY_DOMAIN"
ctrl_interface=/var/run/wpa_supplicant_s1g
sae_pwe=1
max_peer_links=10
mesh_fwding=0
mesh_max_inactivity=300
network={
    ssid="$mesh_ssid"
    key_mgmt=SAE
    mode=5
    channel=1
    op_class=66
    country="$HALOW_REGULATORY_DOMAIN"
    s1g_prim_chwidth=0
    s1g_prim_1mhz_chan_index=0
    dtim_period=1
    mesh_rssi_threshold=-85
    dot11MeshHWMPRootMode=0
    dot11MeshGateAnnouncements=0
    mbca_config=0
    mbca_min_beacon_gap_ms=25
    mbca_tbtt_adj_interval_sec=60
    dot11MeshBeaconTimingReportInterval=10
    mbss_start_scan_duration_ms=2048
    mesh_beaconless_mode=0
    mesh_dynamic_peering=0
    sae_password="$mesh_key"
    pairwise=CCMP
    ieee80211w=2
    beacon_int=100
    group_rekey=0
}
EOF
    fi

# Give HaLow 3 s before supplicant start, retrying service failures after 5 s.
cat << EOF > /etc/systemd/system/wpa_supplicant-s1g-$WLAN.service
[Unit]
Description=WPA supplicant (S1G/HaLow) for $WLAN
After=sys-subsystem-net-devices-${WLAN}.device
Requires=sys-subsystem-net-devices-${WLAN}.device

[Service]
Type=simple
ExecStartPre=/usr/local/bin/unblock-wifi-rfkill.sh
ExecStartPre=/bin/sleep 3
ExecStart=/usr/sbin/wpa_supplicant_s1g -c /etc/wpa_supplicant/wpa_supplicant-$WLAN-s1g.conf -i $WLAN -D nl80211
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

    systemctl disable wpa_supplicant_s1g@$WLAN.service 2>/dev/null || true
    systemctl enable wpa_supplicant-s1g-$WLAN.service

done

# Remove per-interface power units. manet-mesh-power requests 30 dBm on
# every mesh radio, including Wi-Fi and HaLow.
for old_power_unit in /etc/systemd/system/halow-txpower-wlan*.service; do
    [ -f "$old_power_unit" ] || continue
    old_power_name=$(basename "$old_power_unit")
    systemctl disable --now "$old_power_name" 2>/dev/null || true
    rm -f "$old_power_unit" "/etc/systemd/system/multi-user.target.wants/$old_power_name"
done
# Remove the superseded HaLow-only power service.
systemctl disable --now manet-halow-power.service 2>/dev/null || true
rm -f /etc/systemd/system/manet-halow-power.service \
    /etc/systemd/system/multi-user.target.wants/manet-halow-power.service \
    /usr/local/bin/manet-halow-power.py
systemctl enable manet-mesh-power.service

# === MORSE / HALOW MODULE OPTIONS ===
printf '%s\n' \
    "options cfg80211 ieee80211_regdom=$CFG80211_REGDOM" \
    > /etc/modprobe.d/cfg80211.conf

# Preserve hardware-specific SPI modprobe options that were written by firstrun.
# USB MM81xx selects BCF by board type. Forcing SPI BCF breaks probe.
MORSE_BCF=""
MORSE_SPI_CLOCK=""
if [ -f /etc/modprobe.d/morse.conf ] && ! has_usb_morse_device; then
    # Preserve the first whitespace-delimited BCF and SPI clock values.
    MORSE_BCF=$(grep -oP '(?<=bcf=)\S+' /etc/modprobe.d/morse.conf | head -1)
    MORSE_SPI_CLOCK=$(grep -oP '(?<=spi_clock_speed=)\S+' /etc/modprobe.d/morse.conf | head -1)
fi

echo "options morse enable_mcast_whitelist=0 enable_mcast_rate_control=1" > /etc/modprobe.d/morse.conf
printf '%s\n' \
    "options morse country=$HALOW_REGULATORY_DOMAIN" \
    >> /etc/modprobe.d/morse.conf

[[ -n "$MORSE_BCF" ]]       &&
    printf '%s\n' "options morse bcf=$MORSE_BCF" >> /etc/modprobe.d/morse.conf
[[ -n "$MORSE_SPI_CLOCK" ]] &&
    printf '%s\n' "options morse spi_clock_speed=$MORSE_SPI_CLOCK" \
        >> /etc/modprobe.d/morse.conf


if [[ "$HALOW_REGULATORY_DOMAIN" == "EU" ]]; then
    echo "options morse enable_auto_duty_cycle=0 enable_auto_mpsw=0" >> /etc/modprobe.d/morse.conf
fi

# === SYSTEM SERVICE SETUP ===

# Canonical optional-harness units are installed from MANET/systemd. The boot
# display must not hold startup open while it waits for mesh peers.
systemctl enable led-boot.service
systemctl enable manet-led-status.service
systemctl enable wifi-rfkill-unblock.service
systemctl enable button-monitor.service

# Reset cloned identity before address, service election and AP consumers.
cat << EOF > /etc/systemd/system/mesh-clone-identity.service
[Unit]
Description=Reset cloned mesh node identity when hardware MAC changes
After=local-fs.target
Before=batman-enslave.service alfred.service node-manager.service gateway-route-manager.service syncthing@${MANET_SSH_USER}.service hostapd.service dnsmasq.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/mesh-clone-identity.sh

[Install]
WantedBy=multi-user.target
EOF
systemctl enable mesh-clone-identity.service

cat << EOF > /etc/systemd/system/ssh-recovery.service
[Unit]
Description=Ensure MANET SSH access is available
After=local-fs.target
Before=network-online.target batman-enslave.service alfred.service node-manager.service hostapd.service dnsmasq.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/ssh-recovery.sh

[Install]
WantedBy=multi-user.target
EOF
systemctl enable ssh-recovery.service


# Replace wpa_supplicant with lobby channel files at boot
cat <<- EOF > /etc/systemd/system/mesh-boot-lobby.service
[Unit]
Description=Set mesh interfaces to Lobby channels
Before=wpa_supplicant@.service mesh-channel-agreement.service node-manager.service

[Service]
Type=oneshot
ExecStart=/bin/sh -c 'for LOBBY_FILE in /etc/wpa_supplicant/wpa_supplicant-wlan*-lobby.conf; do [ -e "\$\$LOBBY_FILE" ] || continue; DEST_FILE="\$\${LOBBY_FILE%-lobby.conf}.conf"; cp "\$\$LOBBY_FILE" "\$\$DEST_FILE"; done'
ExecStartPost=/bin/rm -f /run/manet-rendezvous.json
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF
systemctl enable mesh-boot-lobby.service

# Enable IPv6 on bat0/br0 and accept router advertisements on br0.
cat <<- EOF > /etc/sysctl.d/99-batman.conf
# Enable IPv6 address generation on batman-adv interfaces
net.ipv6.conf.bat0.disable_ipv6 = 0
net.ipv6.conf.bat0.addr_gen_mode = 0
net.ipv6.conf.br0.disable_ipv6 = 0
net.ipv6.conf.br0.accept_ra = 1
EOF

# Build dependency strings to make batman-enslave service file
AFTER_DEVICES=""
WANTS_SERVICES=""
INT_CT=0
for WLAN in $(cat /var/lib/mesh_if); do
    # Skip AP interface
    if [[ -n "$AP_INTERFACE" ]] && [[ "$WLAN" == "$AP_INTERFACE" ]]; then
        ((INT_CT++))
        continue
    fi
    AFTER_DEVICES+="sys-subsystem-net-devices-$WLAN.device "
    WANTS_SERVICES+="wpa_supplicant@$WLAN.service "
    ((INT_CT++))
done
for WLAN in $(cat /var/lib/halow_if | head -n 1); do
    AFTER_DEVICES+="sys-subsystem-net-devices-$WLAN.device "
    WANTS_SERVICES+="wpa_supplicant-s1g-$WLAN.service "
    ((INT_CT++))
done

cat <<- EOF > /etc/systemd/system/batman-enslave.service
[Unit]
Description=BATMAN Advanced Interface Manager
After=network-online.target ${AFTER_DEVICES} ${WANTS_SERVICES}
Wants=network-online.target ${WANTS_SERVICES}

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/bin/batman-if-setup.sh start
ExecStop=/usr/local/bin/batman-if-setup.sh stop

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable batman-enslave.service
systemctl enable batman-enslave-watch.service

# Alfred master listener for mesh data messages
# Wait up to twenty 1 s sleeps for br0 link-local IPv6 to leave DAD.
# Alfred synchronizes every 10 s and restarts 10 s after exit.
cat <<- EOF > /etc/systemd/system/alfred.service
[Unit]
Description=B.A.T.M.A.N. Advanced Layer 2 Forwarding Daemon
After=network-online.target
Wants=network-online.target
Requires=batman-enslave.service

[Service]
Type=simple
ExecStartPre=/bin/bash -c 'for i in {1..20}; do if ip -6 addr show dev br0 | grep "inet6 fe80:" | grep -qvE "tentative|dadfailed"; then exit 0; fi; sleep 1; done; echo "br0 link-local IPv6 address not ready" >&2; exit 1'
ExecStart=/usr/sbin/alfred -m -i br0 -f -p 10
UMask=0000
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
systemctl enable alfred.service

# Node manager: IPv4 addressing and status gossip via alfred
# Start after Alfred and retry manager failures after 15 s.
cat <<- EOF > /etc/systemd/system/node-manager.service
[Unit]
Description=Mesh Node Status Manager and IPv4 Coordinator
After=alfred.service
Wants=alfred.service

[Service]
Type=simple
ExecStart=/usr/local/bin/node-manager.sh
Restart=on-failure
RestartSec=15

[Install]
WantedBy=multi-user.target
EOF
systemctl enable node-manager.service

# Order peer setup after Syncthing and Alfred, retrying failures after 30 s.
cat <<- EOF > /etc/systemd/system/syncthing-peer-manager.service
[Unit]
Description=Syncthing Peer Manager
After=syncthing@${MANET_SSH_USER}.service alfred.service
Wants=syncthing@${MANET_SSH_USER}.service alfred.service

[Service]
Type=simple
ExecStart=/usr/local/bin/syncthing-peer-manager.sh
Restart=on-failure
RestartSec=30

[Install]
WantedBy=multi-user.target
EOF
systemctl enable syncthing-peer-manager.service

systemctl enable syncthing@${MANET_SSH_USER}.service

systemctl daemon-reload
systemctl enable --now nftables.service
systemctl disable --now ebtables-restore.service 2>/dev/null || true
rm -f /etc/systemd/system/ebtables-restore.service /etc/ebtables.rules
rm -f /etc/systemd/system/multi-user.target.wants/ebtables-restore.service
# Remove manet-txpower. manet-mesh-power owns Wi-Fi and HaLow mesh power.
systemctl disable --now manet-txpower.service 2>/dev/null || true
rm -f /etc/systemd/system/manet-txpower.service
rm -f /etc/systemd/system/multi-user.target.wants/manet-txpower.service
systemctl daemon-reload
provision_try "DHCP isolation service failed" systemctl enable --now manet-dhcp-isolation.service
if ! provision_try "DHCP isolation verification failed" /usr/local/bin/manet-dhcp-isolation.py ensure; then
    systemctl stop dnsmasq.service 2>/dev/null || true
fi

# Install scripts for auto gateway management
cp /root/networkd-dispatcher/off /etc/networkd-dispatcher/off.d/50-gateway-disable
cp /root/networkd-dispatcher/off /etc/networkd-dispatcher/no-carrier.d/50-gateway-disable
cp /root/networkd-dispatcher/off /etc/networkd-dispatcher/degraded.d/50-gateway-disable
# Canonical carrier/routable hooks are installed by the package builders.
# Do not replace them with a second implementation during setup.
systemctl disable --now mesh-default-route-fix.service 2>/dev/null || true
systemctl disable --now battery-reader.service 2>/dev/null || true
chmod -R 755 /etc/networkd-dispatcher

# Bound the boot detector oneshot to 240 s, after networkd and bat0 setup.
cat <<- EOF > /etc/systemd/system/ethernet-autodetect.service
[Unit]
Description=MANET Ethernet Hotplug Auto Detection
After=systemd-networkd.service batman-enslave.service
Wants=systemd-networkd.service
ConditionPathExists=/usr/local/bin/ethernet-autodetect.sh

[Service]
Type=oneshot
ExecStart=/usr/local/bin/ethernet-autodetect.sh --hotplug --iface end0
TimeoutStartSec=240

[Install]
WantedBy=multi-user.target
EOF
systemctl enable ethernet-autodetect.service

cp /root/regulatory.db /lib/firmware/

# Start route selection after the manager and restart exits after 10 s.
cat <<- EOF > /etc/systemd/system/gateway-route-manager.service
[Unit]
Description=Mesh Gateway Route Manager
Documentation=man:batctl(8)
After=network.target node-manager.service
Wants=node-manager.service
ConditionPathExists=/usr/local/bin/gateway-route-manager.sh

[Service]
Type=simple
ExecStart=/usr/local/bin/gateway-route-manager.sh
Restart=always
RestartSec=10
User=root
StandardOutput=journal
StandardError=journal
SyslogIdentifier=gateway-route-manager

[Install]
WantedBy=multi-user.target
EOF
systemctl enable gateway-route-manager

# Let tombstone publication run before poweroff with a 10 s start budget.
cat <<- EOF > /etc/systemd/system/mesh-shutdown.service
[Unit]
Description=Mesh Network Graceful Shutdown
DefaultDependencies=no
Before=shutdown.target reboot.target halt.target
Requires=alfred.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/mesh-shutdown.sh
TimeoutStartSec=10
RemainAfterExit=yes

[Install]
WantedBy=halt.target reboot.target shutdown.target
EOF
systemctl enable mesh-shutdown.service


# Replace the old CPU policy before starting the board-aware policy. Its
# ExecStop restores CPUs and frequency limits, so it must finish first.
if [ -f /etc/systemd/system/cpu-powersave.service ]; then
    if provision_try "cannot stop old CPU policy" \
            systemctl disable --now cpu-powersave.service; then
        rm -f /etc/systemd/system/cpu-powersave.service
    fi
fi
rm -f /etc/systemd/system/multi-user.target.wants/cpu-powersave.service
provision_try "CPU policy reload failed" systemctl daemon-reload
provision_try "CPU policy start failed" \
    systemctl enable --now manet-cpu-policy.service


cat << EOF > /etc/systemd/system/mesh-hosts-update.service
[Unit]
Description=Update /etc/hosts from mesh registry
After=network.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/mesh-hosts-update.sh
EOF

# Refresh hosts 60 s after boot, then 120 s after each service activation.
cat << EOF > /etc/systemd/system/mesh-hosts-update.timer
[Unit]
Description=Refresh mesh hosts periodically

[Timer]
OnBootSec=60
OnUnitActiveSec=120

[Install]
WantedBy=timers.target
EOF

systemctl enable mesh-hosts-update.timer


# === HOSTNAME ===

set_mesh_hostname "mesh-${HOST_MAC}"

# === Web Status / config ===
cat << EOF > /etc/systemd/system/mesh-status.service
[Unit]
Description=MANET Node Status Web Server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 /usr/local/bin/mesh-status.py 80
Restart=on-failure
RestartSec=5
User=root
# Access limits are supplied by mesh-status.service.d/20-hardening.conf.

[Install]
WantedBy=multi-user.target
EOF

systemctl enable mesh-status

# === mDNS: manet.local ===
# Advertise the management UI at http://manet.local/manage on port 80, using
# the EUD gateway address. Allow br0 only after verifying the bat0 discovery
# boundary. Clients connect through end0 or the EUD AP.

if have_package_network; then
    provision_try "apt install failed: avahi-daemon iperf3 traceroute sqlite3 python3-zeroconf python3-cryptography" \
        install_packages --no-install-recommends avahi-daemon iperf3 traceroute sqlite3 python3-zeroconf python3-cryptography
else
    provision_fail "no network: cannot install avahi-daemon iperf3 traceroute sqlite3 python3-zeroconf python3-cryptography"
fi
install -m 644 /etc/avahi/avahi-daemon.conf /etc/avahi/avahi-daemon.conf.bak 2>/dev/null || true
cp /usr/local/share/manet/avahi-daemon.conf /etc/avahi/avahi-daemon.conf
# The updater and IP manager also enable AP/br0 discovery through this
# helper, excluding br0 if the drop rule cannot be installed or verified.
# Disable automatic address publication. The IP manager writes the internal
# EUD address to Avahi hosts and dnsmasq's management entry.
systemctl daemon-reload
provision_try "EUD mDNS isolation/configuration failed" /usr/local/bin/manet-dhcp-isolation.py ensure
cp /usr/local/share/manet/manet-http.service /etc/avahi/services/manet-http.service
# Remove the separate port-8081 dashboard advertisement.
rm -f /etc/avahi/services/perf-http.service
if systemctl list-unit-files perf-dashboard.service >/dev/null 2>&1; then
    systemctl disable --now perf-dashboard.service 2>/dev/null || true
    rm -f /etc/systemd/system/perf-dashboard.service
    systemctl daemon-reload
fi

systemctl enable avahi-daemon
systemctl restart avahi-daemon || true

# === RPi config.txt: SPI, Morse HaLow overlay, CM4 PCIe 32-bit DMA ===
# Morse mm610x SPI hats on CM4/RPi5 need the DT overlay, SPI and high
# GPIO 3/7/17 at boot for power/reset. USB MM81xx cards need none of these.
# The SPI overlay creates a failing phantom spi0.0 probe on USB boards.
# CM4 PCIe mt7916 needs pcie-32bit-dma: the BCM2711 outbound window is
# above 4 GB, causing -ENOMEM without it.
_config_txt_changed=0
if has_usb_morse_device; then
    _halow_on_spi=0
    echo " > USB Morse HaLow card present: skipping SPI overlay/GPIO config.txt entries"
else
    _halow_on_spi=1
fi
for _cfg in /boot/firmware/config.txt /boot/config.txt; do
    [ -f "$_cfg" ] || continue

    if [ "$_halow_on_spi" -eq 1 ]; then
        if ! grep -q 'dtparam=spi=on' "$_cfg"; then
            echo "dtparam=spi=on" >> "$_cfg"
            printf '%s\n' " > SPI enabled in $_cfg"
            _config_txt_changed=1
        fi
        if ! grep -q 'mm610x-spi' "$_cfg"; then
            echo "dtoverlay=mm610x-spi.dtbo" >> "$_cfg"
            printf '%s\n' " > mm610x-spi HaLow overlay added to $_cfg"
            _config_txt_changed=1
        fi
        for _gpio_line in "gpio=3=op,dh" "gpio=7=op,dh" "gpio=17=op,dh"; do
            if ! grep -qF "$_gpio_line" "$_cfg"; then
                printf '%s\n' "$_gpio_line" >> "$_cfg"
                _config_txt_changed=1
            fi
        done
        printf '%s\n' " > Morse GPIO power/reset pins set in $_cfg"
    fi

    # CM4 only: PCIe WiFi cards (mt7916) need 32-bit DMA: the BCM2711 PCIe
    # outbound window is above 4GB which the card cannot address otherwise.
    if grep -q 'Compute Module 4' /proc/device-tree/model 2>/dev/null; then
        if ! grep -q 'pcie-32bit-dma' "$_cfg"; then
            printf '\n[cm4]\ndtoverlay=pcie-32bit-dma\n' >> "$_cfg"
            printf '%s\n' " > pcie-32bit-dma added to $_cfg for CM4 PCIe WiFi"
            _config_txt_changed=1
        fi
    fi
done

if [ "$_config_txt_changed" -eq 1 ]; then
    echo " > config.txt modified: a reboot is needed to apply overlay changes"
    echo " > On a standard provision flow this should have been written by provision-mesh.sh"
fi

# === GPS: USB or UART receiver + chrony SHM NTP ===
# Optional GPS: a USB receiver such as the u-blox 7 (VID:PID 1546:01a7), or
# a receiver on the CM4 primary UART. gps-reader.service reports
# has_fix=false if gpsd is unreachable or has no fix, including absent dongles.
# mesh-time-sync owns chrony. GPS/uplink nodes serve time after validation.
# Other nodes stop polling between brief refreshes. Alfred telemetry carries
# is_ntp_server without separate announcements.

if have_package_network; then
    provision_try "apt install failed: gpsd gpsd-tools" \
        install_packages --no-install-recommends gpsd gpsd-tools
else
    provision_fail "no network: cannot install gpsd gpsd-tools"
fi

# Print the primary UART when a GPS receiver is sending NMEA on it now.
# Try the two usual receiver speeds. gpsd settles the speed itself later.
serial_gps_device() {
    local dev=/dev/ttyAMA0 baud
    [ -c "$dev" ] || return 1
    for baud in 115200 9600; do
        stty -F "$dev" "$baud" raw -echo 2>/dev/null || return 1
        if timeout 3 cat "$dev" 2>/dev/null | grep -a -q -E '^\$G[A-Z]{4},'; then
            printf '%s\n' "$dev"
            return 0
        fi
    done
    return 1
}

# /etc/default/gpsd: USB receivers arrive through gpsd's own udev rules
# (USBAUTO=true). A receiver wired to the primary UART has no hotplug event,
# so name the port. An idle UART stays unlisted: a listed device counts as
# a present receiver without a fix.
systemctl stop gpsd.socket gpsd.service 2>/dev/null || true
GPSD_DEVICES=$(serial_gps_device) || GPSD_DEVICES=""
printf '%s\n' " > gpsd serial device: ${GPSD_DEVICES:-none}"
cat > /etc/default/gpsd <<GPSD_CONF
DEVICES="$GPSD_DEVICES"
GPSD_OPTIONS="-n"
START_DAEMON="true"
USBAUTO="true"
GPSD_CONF
systemctl start gpsd.socket 2>/dev/null || true

# The time service writes the active chrony config for the current role,
# including the configured IPv4 mesh allow range and GPS SHM refclock.
systemctl enable gps-reader.service
systemctl restart gps-reader.service 2>/dev/null || true

# Core wired-phone integration, with a per-node mesh.conf opt-out.
provision_try "ATAK enable failed" systemctl enable manet-atak.service
provision_try "ATAK start failed" systemctl --no-block restart manet-atak.service

systemctl enable one-shot-time-sync.service 2>/dev/null || true
systemctl --no-block restart one-shot-time-sync.service 2>/dev/null || true

# Remove the unused RPi OS desktop/build stack once, before operator scripts.
# The helper previews the transaction and protects MANET runtime dependencies.
provision_try "OS cleanup failed" python3 /usr/local/bin/manet-os-cleanup.py --apply

# === FIRST RUN vs RE-RUN ===

# Keep the first-boot unit enabled through pending interface renames.
# Provisioning completes only after the post-reboot setup run.
FIRST_BOOT_UNIT_ENABLED=0
if systemctl is-enabled radio-setup-run-once.service >/dev/null 2>&1; then
    FIRST_BOOT_UNIT_ENABLED=1
fi
FIRST_BOOT_STAGE_MARKER="/var/lib/radio-setup-first-stage.done"

if [[ "$FIRST_BOOT_UNIT_ENABLED" -eq 1 && ! -f "$FIRST_BOOT_STAGE_MARKER" ]]; then
    apt remove -y network-manager
    systemctl mask rpi-eeprom-update.service
    systemctl set-default multi-user.target

    echo " >> Doing initial Syncthing config..."
    install -d -o "$MANET_SSH_USER" -g "$MANET_SSH_GROUP" -m 700 "$MANET_SSH_HOME/.local/state/syncthing"
    # Syncthing apt setup can leave .local owned by the root group. Correct ownership
    # explicitly because install -d does not chown existing directories.
    chown "$MANET_SSH_USER:$MANET_SSH_GROUP" "$MANET_SSH_HOME/.local"
    sudo -u "$MANET_SSH_USER" syncthing -generate="$MANET_SSH_HOME/.config/syncthing"
    sleep 5
    killall syncthing
    mkdir -p "$MANET_SSH_HOME/Sync/mumble/backups"
    chown -R "$MANET_SSH_USER:$MANET_SSH_GROUP" "$MANET_SSH_HOME/Sync"
    chown -R "$MANET_SSH_USER:$MANET_SSH_GROUP" "$MANET_SSH_HOME/.config/syncthing"

    SYNCTHING_CONFIG="$MANET_SSH_HOME/.config/syncthing/config.xml"
    echo " >> Hardening Syncthing for local-only operation..."
    # Insert discovery/relay options at the options element.
    sed -i '/<options>/a <globalAnnounceEnabled>false</globalAnnounceEnabled>\n<relaysEnabled>false</relaysEnabled>' "$SYNCTHING_CONFIG"
    # Gather the GUI block before editing its address, preserving other fields.
    sed -i '/<gui[[:space:]>]/ {
        :gui
        /<\/gui>/! {
            N
            b gui
        }
        s|<address>[^<]*</address>|<address>127.0.0.1:8384</address>|
    }' "$SYNCTHING_CONFIG"
    echo " -- CONFIGURED -- " >> /etc/issue
    touch "$FIRST_BOOT_STAGE_MARKER"
fi

# Order networkd-dispatcher after systemd-networkd and dbus. Its constructor
# calls networkctl list, which can hang before networkd is ready.
# Disable --run-startup-triggers: it runs hooks before readiness, including
# unbounded iw/networkctl calls that can block on USB Morse firmware startup
# on Rock 3A. Real carrier/routable events and ethernet-autodetect still
# handle gateway detection. Disable startup triggers on all boards, including
# CM4 SPI Morse, for consistent behavior.
DISPATCHER_DROPIN_DIR=/etc/systemd/system/networkd-dispatcher.service.d
if [ ! -f "$DISPATCHER_DROPIN_DIR/10-manet-ordering.conf" ]; then
    mkdir -p "$DISPATCHER_DROPIN_DIR"
    cat <<-EOF > "$DISPATCHER_DROPIN_DIR/10-manet-ordering.conf"
	[Unit]
	After=systemd-networkd.service dbus.service
	Wants=systemd-networkd.service
	EOF
    systemctl daemon-reload
    echo " > Installed networkd-dispatcher ordering drop-in"
fi
if grep -q 'run-startup-triggers' /etc/default/networkd-dispatcher 2>/dev/null; then
    cat <<-'EOF' > /etc/default/networkd-dispatcher
	# Specify command line options here. This config file is used
	# by the included systemd service file.
	# MANET: --run-startup-triggers removed: it blocks startup on the USB Morse
	# HaLow card (iw/networkctl with no timeout while the firmware inits at boot).
	networkd_dispatcher_args=""
	EOF
    echo " > Disabled networkd-dispatcher --run-startup-triggers"
fi

# Restore saved uplink ownership before restarting any mesh supplicants.
python3 /usr/local/bin/manet_wifi_uplink.py reserve || exit 1
systemctl enable manet-wifi-uplink.service || exit 1
systemctl start --no-block manet-wifi-uplink.service || exit 1

echo " > restarting networkd..."
systemctl restart systemd-networkd

echo " > restarting mesh supplicants..."
for WLAN in $(cat /var/lib/mesh_if 2>/dev/null); do
    if [[ -n "$AP_INTERFACE" ]] && [[ "$WLAN" == "$AP_INTERFACE" ]]; then
        continue
    fi
    systemctl reset-failed wpa_supplicant@$WLAN.service 2>/dev/null || true
    systemctl restart wpa_supplicant@$WLAN.service 2>/dev/null || true
done
# Clear failed AP supplicant records left before roles were assigned.
# hostapd owns the AP.
if [[ -n "$AP_INTERFACE" ]]; then
    systemctl reset-failed "wpa_supplicant@$AP_INTERFACE.service" 2>/dev/null || true
fi

echo " > resetting ipv4..."
systemctl restart node-manager

sleep 6 # wait for wpa_supplicant to catch up
echo " > resetting BATMAN-ADV bond..."
systemctl restart batman-enslave.service

# Reapply mesh power after first-boot role assignment. Earlier requests
# had no roles to target. Power applies immediately without reboot.
echo " > requesting mesh radio power..."
systemctl restart manet-mesh-power.service || \
    echo " > WARNING: mesh radio power not fully applied; see journalctl -u manet-mesh-power"

echo " > restarting alfred..."
systemctl restart alfred.service
reset_rename_failures

sleep 2
networkctl
iw dev
ip -br a

# Apply the opt-in firmware selection without reloading the radio.
if [ -x /usr/local/bin/manet-mt7916-setup.sh ]; then
    provision_try "MT7916 firmware setup failed" /usr/local/bin/manet-mt7916-setup.sh
fi

declare -A runtime_roles=()
# Save live role contents in runtime_roles and write names from pinned_names.
# Fail on a role read or write error so the caller can restore live roles.
stage_rename_roles() {
    local role iface target contents
    for role in mesh_if mesh_24_if mesh_5_if halow_if no_mesh_if iface_map ap_interface; do
        contents=$(cat "/var/lib/$role") || return 1
        runtime_roles[$role]=$contents
    done
    for role in "${!runtime_roles[@]}"; do
        {
            for iface in ${runtime_roles[$role]}; do
                iface=${iface%%:*}
                # Unpinned extra radios keep their runtime names.
                target=${pinned_names[$iface]:-$iface}
                if [ "$role" = iface_map ]; then
                    printf '%s\n' "$target:$target" || return 1
                else
                    printf '%s\n' "$target" || return 1
                fi
            done
        } > "/var/lib/$role" || return 1
    done
}

# Restore role files from runtime_roles after staging or reboot fails.
restore_runtime_roles() {
    local role
    for role in "${!runtime_roles[@]}"; do
        {
            [ -z "${runtime_roles[$role]}" ] || printf '%s\n' "${runtime_roles[$role]}"
        } > "/var/lib/$role"
    done
}

if [ "$needs_rerun" -eq 1 ] && [ -f /var/lib/radio-setup-reboot-pending ]; then
    echo ""
    echo "=================================================="
    echo " Interface renames pending - rebooting in 5s"
    echo " radio-setup will re-run automatically after boot"
    echo "=================================================="
    sleep 5
    if provision_try "cannot stage renamed radio roles" stage_rename_roles &&
        provision_try "reboot failed" reboot; then
        exit 0
    fi
    restore_runtime_roles
    rm -f /var/lib/radio-setup-reboot-pending
fi

# Start the services enabled above on this boot too. A clean final setup run
# does not reboot, so enabling alone leaves runtime services idle.
# Keep boot-only identity/lobby/shutdown units outside this list.
provision_try "systemd reload failed" systemctl daemon-reload
provision_try "automatic update clock trigger failed" systemctl enable --now manet-auto-update.path
provision_try "automatic update daily trigger failed" systemctl enable --now manet-auto-update.timer
for unit in mesh-status.service batman-enslave-watch.service \
    gateway-route-manager.service syncthing@${MANET_SSH_USER}.service \
    syncthing-peer-manager.service mesh-hosts-update.timer \
    ethernet-autodetect.service manet-cpu-policy.service \
    button-monitor.service led-boot.service; do
    provision_try "service start failed: $unit" systemctl start "$unit"
done

# === DID THIS ACTUALLY WORK? ===
# Continue recoverable setup steps, but retain an incomplete verdict for
# any recorded failure, including missing GPS tooling. Keep the first-boot
# unit enabled so the next boot retries.
PROVISION_FAILURES=0
[ -s "$PROVISION_FAIL_FILE" ] && PROVISION_FAILURES=$(wc -l < "$PROVISION_FAIL_FILE")

if [ "$PROVISION_FAILURES" -gt 0 ]; then
    provision_state incomplete "$(date +%s)"
    echo ""
    echo "=================================================="
    printf '%s\n' " PROVISIONING INCOMPLETE: $PROVISION_FAILURES step(s) failed"
    sed 's/^/   - /' "$PROVISION_FAIL_FILE"
    echo ""
    echo " This node has NOT been marked provisioned."
    echo " Reconnect Ethernet and reboot, or re-run this script."
    printf '%s\n' " Failures: $PROVISION_FAIL_FILE"
    echo "=================================================="
    echo ""
    # Leave radio-setup-run-once.service enabled: the next boot retries.
    manet-led-status.sh 2>/dev/null || true
    exit 1
fi

provision_state complete "$(date +%s)"
manet-led-status.sh 2>/dev/null || true

# Every package is installed, so apt goes back to the image's own sources.
if [ -f "$MANET_OFFLINE_APT" ]; then
    echo " >> Removing the offline package source"
    rm -f "$MANET_OFFLINE_APT" /etc/apt/manet-offline.list
    rm -rf /var/lib/manet-offline
fi

if [[ "$FIRST_BOOT_UNIT_ENABLED" -eq 1 ]]; then
    echo " >> Removing radio-setup-run-once.service"
    systemctl disable radio-setup-run-once.service
    rm -f "$FIRST_BOOT_STAGE_MARKER"
    touch /var/lib/radio-setup.done
fi

# === OPERATOR SETUP SCRIPTS ===
# Start operator scripts only after the failure gate and rename-reboot
# branch confirm a working mesh node. --now starts immediately because a
# clean setup does not reboot. --no-block leaves systemd to own the run
# without holding setup open. manet-user-scripts.service conditions and its
# completion marker prevent repeats. Failures are advisory on the login
# banner and cannot change the provisioning verdict.
if [ -x /usr/local/bin/manet-user-scripts.sh ] && [ -d /var/lib/manet-user-scripts ]; then
    if [ -f /var/lib/manet-user-scripts.done ]; then
        echo " >> Operator setup scripts already ran (see /var/log/manet-user-scripts.log)"
    else
        echo " >> Starting operator setup scripts"
        systemctl enable manet-user-scripts.service 2>/dev/null || true
        systemctl start --no-block manet-user-scripts.service 2>/dev/null || true
    fi
fi

printf '%s\n' " >> Provisioning complete: $(date -Is)"
