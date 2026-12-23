#!/bin/bash
# Discover and configure Syncthing peers from the mesh node registry, and keep
# Syncthing on the local network and mesh.
# Usage: syncthing-peer-manager.sh [--local-only]
#   --local-only  Correct the outside-contact settings once, then exit.

. "${MANET_TOOLS_DIR:-$(dirname "${BASH_SOURCE[0]}")}/manet-common.sh" || exit 1
manet_load_ssh_account || exit 1

# Configuration
SYNCTHING_USER="$MANET_SSH_USER"
SYNCTHING_CONFIG_DIR="${MANET_SSH_HOME}/.config/syncthing"
SYNCTHING_CONFIG_FILE="${SYNCTHING_CONFIG_DIR}/config.xml"
REGISTRY_STATE_FILE="/var/run/mesh_node_registry" # Central registry file

# How often to check the registry for new peers (in seconds)
LOOP_INTERVAL=60 # Check every minute

# Print the peer-manager message to stderr.
log() {
    printf '%s\n' "SYNC-MGR: $1" >&2
}

# Print the config with every feature that contacts Syncthing's public servers
# off: discovery, relays, NAT mapping and STUN, crash and usage reports, update
# checks. Local discovery stays on. Syncthing uses the last copy of a repeated
# option, so change the first copy in place and drop the others.
local_only_config() {
    awk '
        BEGIN {
            count = split("globalAnnounceEnabled=false relaysEnabled=false " \
                "natEnabled=false crashReportingEnabled=false " \
                "urAccepted=-1 autoUpgradeIntervalH=0", settings, " ")
            for (i = 1; i <= count; i++) {
                split(settings[i], pair, "=")
                name[i] = pair[1]; value[i] = pair[2]
            }
        }
        /<options>/ { inside = 1 }
        inside {
            for (i = 1; i <= count; i++) {
                if (index($0, "<" name[i] ">")) {
                    if (!seen[i]++) print option(i)
                    next
                }
            }
        }
        inside && /<\/options>/ {
            for (i = 1; i <= count; i++) if (!seen[i]) print option(i)
            inside = 0; closed = 1
        }
        { print }
        END { exit !closed }
        function option(i) {
            return "        <" name[i] ">" value[i] "</" name[i] ">"
        }
    ' "$SYNCTHING_CONFIG_FILE"
}

# Correct a config that still allows outside contact. Syncthing is stopped for
# the edit, so it cannot save its old settings over the new ones.
enforce_local_only() {
    local unit="syncthing@${SYNCTHING_USER}.service" active=false result=0
    local tmp="$SYNCTHING_CONFIG_FILE.tmp"

    if ! local_only_config > /dev/null; then
        log "No complete options section in $SYNCTHING_CONFIG_FILE."
        return 1
    fi
    # cmp stops at the first difference, which makes awk report a closed pipe.
    if ! local_only_config 2>/dev/null | cmp -s - "$SYNCTHING_CONFIG_FILE"; then
        log "Turning off Syncthing's contact with outside servers."
        if systemctl is-active --quiet "$unit"; then
            active=true
            systemctl stop "$unit"
        fi
        cp --preserve=mode,ownership "$SYNCTHING_CONFIG_FILE" "$tmp" &&
            local_only_config > "$tmp" &&
            sync "$tmp" && mv "$tmp" "$SYNCTHING_CONFIG_FILE" || result=1
        if [ "$result" -ne 0 ]; then
            rm -f "$tmp"
            log "Could not correct $SYNCTHING_CONFIG_FILE."
        fi
        if [ "$active" = true ]; then
            systemctl start "$unit"
        fi
    fi
    return "$result"
}

# Gets the local Syncthing Device ID (needed for filtering)
get_local_device_id() {
    runuser -u "$SYNCTHING_USER" -- syncthing --device-id 2>/dev/null
}

# Checks if a given peer ID is already configured in config.xml
is_peer_configured() {
    local peer_id=$1
    # Check if config file exists before trying to grep it
    if [ ! -f "$SYNCTHING_CONFIG_FILE" ]; then
        return 1 # Not configured if file doesn't exist
    fi
    # Use -F for fixed string and -q for quiet mode
    if grep -Fq "<device id=\"${peer_id}\"" "$SYNCTHING_CONFIG_FILE"; then
        return 0 # Peer is configured.
    else
        return 1 # Peer is not configured.
    fi
}

# Adds a new peer device to the config.xml
add_peer_to_config() {
    local peer_id=$1
    # Generate a simple name based on the first few chars of the ID
    local peer_name="mesh-peer-$(printf '%s\n' "$peer_id" | cut -c 1-7)"

    log "Adding new peer ${peer_name} (${peer_id}) to config..."

    # Use printf for safer XML generation, avoid complex sed injections
    local device_xml
    device_xml=$(printf '\n    <device id="%s" name="%s" compression="metadata" introducer="false" skipIntroductionRemovals="false" introducedBy="">\n        <address>dynamic</address>\n    </device>' "$peer_id" "$peer_name")

    # Insert the device block before the closing configuration tag.
    cp --preserve=mode,ownership "$SYNCTHING_CONFIG_FILE" \
        "$SYNCTHING_CONFIG_FILE.tmp" &&
    awk -v device_xml="$device_xml" '/<\/configuration>/ { print device_xml } { print }' "$SYNCTHING_CONFIG_FILE" > "$SYNCTHING_CONFIG_FILE.tmp" && \
    mv "$SYNCTHING_CONFIG_FILE.tmp" "$SYNCTHING_CONFIG_FILE"
}

# Shares the default folder ("default") with a newly added peer
share_default_folder_with_peer() {
    local peer_id=$1
    log "Sharing default folder with ${peer_id}..."

    # Define the XML snippet for the device share
    local share_xml
    share_xml=$(printf '\n        <device id="%s" introducedBy=""></device>' "$peer_id")

    # Insert the device share inside the default folder with awk.
    cp --preserve=mode,ownership "$SYNCTHING_CONFIG_FILE" \
        "$SYNCTHING_CONFIG_FILE.tmp" &&
    awk -v share_xml="$share_xml" '/<folder id="default"/ { in_folder=1 } in_folder && /<\/folder>/ { print share_xml; in_folder=0 } { print }' "$SYNCTHING_CONFIG_FILE" > "$SYNCTHING_CONFIG_FILE.tmp" && \
    mv "$SYNCTHING_CONFIG_FILE.tmp" "$SYNCTHING_CONFIG_FILE"

}

### --- Main Execution ---
log "Starting Syncthing Peer Manager."

if [[ $EUID -ne 0 ]]; then
   log "This script must be run as root."
   exit 1
fi

if [ "${1:-}" = --local-only ]; then
    enforce_local_only
    exit
fi

# Correct older nodes before anything else. A missing or unreadable config is
# tried again on each pass.
LOCAL_ONLY=false
if [ -f "$SYNCTHING_CONFIG_FILE" ] && enforce_local_only; then
    LOCAL_ONLY=true
fi

# Give Syncthing and node-manager a moment on fresh boot
sleep 30

# Missing config, registry or local identity retries after 30 s.
# A completed pass waits LOOP_INTERVAL seconds.
while true; do
    # Check if Syncthing config and registry exist
    if [ ! -f "$SYNCTHING_CONFIG_FILE" ]; then
        log "Syncthing config ($SYNCTHING_CONFIG_FILE) not found. Waiting..."
        sleep 30
        continue
    fi
    if [ "$LOCAL_ONLY" = false ] && enforce_local_only; then
        LOCAL_ONLY=true
    fi
    if [ ! -s "$REGISTRY_STATE_FILE" ]; then
        log "Mesh registry ($REGISTRY_STATE_FILE) not found or empty. Waiting..."
        sleep 30
        continue
    fi

    LOCAL_ID=$(get_local_device_id)
    if [ -z "$LOCAL_ID" ]; then
        log "Could not get local Syncthing Device ID. Waiting..."
        sleep 30
        continue
    fi

    # Discover peer IDs by sourcing the registry file
    log "Querying mesh registry for peer Syncthing IDs..."
    # Source in a subshell to avoid polluting environment
    PEER_IDS=$( (
        source "$REGISTRY_STATE_FILE" > /dev/null 2>&1
        # List all variables starting with NODE_ and ending with _SYNCTHING_ID
        compgen -A variable | grep '^NODE_.*_SYNCTHING_ID$' | while read varname; do
            peer_id="${!varname}"
            # Exclude the local ID and empty entries.
            if [[ -n "$peer_id" && "$peer_id" != "$LOCAL_ID" ]]; then
                printf '%s\n' "$peer_id"
            fi
        done
    ) | sort -u ) # Sort and get unique IDs

    # Batch all new devices and folder shares into one service restart.
    NEEDS_RESTART=false
    if [ -n "$PEER_IDS" ]; then
        log "Found potential peers:"
        printf '%s\n' "$PEER_IDS" # Log the list for debugging

        # Loop through unique peer IDs found in the registry
        while IFS= read -r PEER_ID; do
            if ! is_peer_configured "$PEER_ID"; then
                add_peer_to_config "$PEER_ID"
                share_default_folder_with_peer "$PEER_ID"
                NEEDS_RESTART=true
            fi
        done <<< "$PEER_IDS"
    else
        log "No other peers found in the mesh registry."
    fi

    # Restart Syncthing to apply new peers.
    if [ "$NEEDS_RESTART" = true ]; then
        log "New peers were added. Restarting Syncthing to apply changes."
        # Restart the instantiated service for the configured Syncthing user.
        systemctl restart "syncthing@${SYNCTHING_USER}.service"
    fi

    log "Check complete. Waiting for ${LOOP_INTERVAL} seconds."
    sleep "$LOOP_INTERVAL"
done
