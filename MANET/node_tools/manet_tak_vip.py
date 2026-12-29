#!/usr/bin/env python3
"""Claim and announce the IPv4 TAK VIP for the manually started service."""

import argparse
import ipaddress
from pathlib import Path
import subprocess

from manet_config_io import load_kv_file
from manet_service_handover import announce_ipv4_vip, publish_service_flag


HOST = 'tak.mesh.local'
IFACE = 'br0'
CLAIM = Path('/run/manet-ots/vip')
CONF = Path('/etc/mesh.conf')


def address(network):
    """Return the fourth usable IPv4 address in the configured mesh."""
    cidr = ipaddress.IPv4Network(network, strict=False)
    if cidr.num_addresses < 8:
        raise ValueError('Mesh subnet has no reserved TAK address')
    return str(cidr.network_address + 4)


def advertise(serving):
    """Refresh Alfred immediately when an existing local record is available."""
    try:
        mac = (Path('/sys/class/net') / IFACE / 'address').read_text().strip()
        publish_service_flag('tak', mac.lower(), 'true' if serving else 'false')
    except (OSError, ValueError, ImportError, subprocess.SubprocessError) as error:
        # The next Node Manager publication reads the local claim marker.
        print(f'TAK VIP telemetry refresh deferred: {error}')


def claim():
    """Claim the address after Compose is healthy, then announce the service."""
    vip = address(load_kv_file(CONF).get('ipv4_network', ''))
    subprocess.run(['ip', 'address', 'add', f'{vip}/32', 'dev', IFACE],
                   check=True, timeout=5)
    try:
        announce_ipv4_vip(IFACE, vip)
        CLAIM.write_text(vip + '\n', encoding='ascii')
    except (OSError, subprocess.SubprocessError):
        subprocess.run(['ip', 'address', 'del', f'{vip}/32', 'dev', IFACE],
                       check=False, timeout=5)
        raise
    advertise(True)


def release():
    """Remove the address owned by this service and clear the local flag."""
    try:
        vip = str(ipaddress.IPv4Address(CLAIM.read_text(encoding='ascii').strip()))
    except FileNotFoundError:
        return
    CLAIM.unlink()
    try:
        subprocess.run(['ip', 'address', 'del', f'{vip}/32', 'dev', IFACE],
                       check=True, timeout=5)
    finally:
        advertise(False)


def main():
    """Dispatch the systemd VIP lifecycle hooks."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('claim', 'release'))
    args = parser.parse_args()
    try:
        if args.action == 'claim':
            claim()
        else:
            release()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f'TAK VIP: {error}\n')


if __name__ == '__main__':
    main()
