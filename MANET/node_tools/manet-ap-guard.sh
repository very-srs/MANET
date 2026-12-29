#!/bin/bash
# ExecCondition fences mesh jobs while an AP or Wi-Fi uplink owns the radio.
IFACE="${1:-}"
ROLES="${MANET_IFACE_STATE_DIR:-/var/lib}"
RUN="${MANET_ACS_RUN_DIR:-/run}"
[ -n "$IFACE" ] || exit 0
borrowed=""
read -r borrowed _ 2>/dev/null < "$RUN/manet-eud-ap/borrowed" || true
if [ "$IFACE" = "$(cat "$ROLES/wifi_uplink_if" 2>/dev/null)" ] || [ "$IFACE" = manetap ] ||
        [ "$IFACE" = "$(cat "$ROLES/ap_interface" 2>/dev/null)" ] || [ "$IFACE" = "$borrowed" ]; then
    echo "manet-ap-guard: $IFACE is reserved for AP or Wi-Fi uplink; skipping mesh supplicant" >&2
    exit 1
fi
