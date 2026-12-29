#!/usr/bin/env python3
"""Serve mesh status and topology on port 8080 by default.

Access is restricted to localhost and this radio's EUD DHCP pool:
  /            - Status page, no password
  /api/data    - JSON data endpoint, no password
  /manage/*    - Management UI, requires the provisioned admin password
                 manet_manage.py supplies routes on the same listening port.
  /api/admin/* - Mesh config staging/apply, requires the same password
  /api/atak/controller - Local EUD controller choice, JSON POST, no password
  /api/atak/release - Controller releases the held point, JSON POST, no password
  /mesh-certificate.crt - Mesh root certificate for browsers, no password
  /api/atak/package - ATAK connection package for a phone on this radio, JSON POST, no password
  /admin       - Redirects to /manage/

Reads:
  /etc/mesh.conf              - Node configuration
  /etc/mesh_ipv4_state        - Current IP state
  /var/run/mesh_node_registry - Peers from mesh-registry-builder.sh

Calls:
  batctl o   - Originator throughput table
  batctl n   - Direct neighbors
  batctl gwl - Gateway list
"""

# Handle --dump-interfaces before importing the web server dependencies.
import sys
if __name__ == '__main__' and len(sys.argv) > 1 and sys.argv[1] == '--dump-interfaces':
    import json
    from manet_interfaces import collect
    print(json.dumps(collect(), separators=(',', ':')))
    raise SystemExit(0)

import http.server
import json
import subprocess
import re
import os
import ipaddress
import socket
import time
import html
import threading
import uuid
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from manet_config_io import load_kv_file
from manet_node_info import get_my_hostname, get_local_uptime, fmt_uptime

# Mesh radio changes use the management UI's Alfred staging path.
# mesh-radio-state.py applies them on each node.
from manet_manage import (
    ManageRoutes, asset_content_type, logo_asset_file, logo_asset_token,
    new_csp_nonce, content_security_policy,
)
from manet_peer_radios import peer_status_panel
from manet_recovery_status import recovery_status, RECOVERY_JS
from manet_node_ipv4 import primary_ipv4
from manet_registry import node_state, observed_age, parse_registry
from manet_web_sessions import SessionStore, LoginThrottled
from manet_web_limits import BoundedHTTPServer, RequestLimits, STATUS_CACHE, MANAGEMENT_WRITE, Busy
from mesh_config import (LOCAL_KEYS, local_changes, strip_local_keys,
                         validate_config, validate_eud_mode, submitted_changes,
                         apply_local_to_conf)
from manet_eud_ap import EudSsid, apply_local as apply_local_settings, configured_ssid, display_ssid
from manet_config_journal import config_application_status
from manet_admin import (AdminError, AdminTransport, CONFIG_ACK_TYPE, new_version,
                         private_json_write, require_clock)
import manet_tak_package as tak_package
import manet_ots_trust
from manet_radio_wipe import WipeState
from manet_radio import (
    get_halow_driver_info, txpower_choices_from_cap, get_iface_txpower_cap,
)


# Constants

REGISTRY_FILE   = "/var/run/mesh_node_registry"
MESH_CONF_FILE  = "/etc/mesh.conf"
# Shared transport authenticates Alfred control packages and ACKs.
ADMIN = AdminTransport()
# GPS freshness budget in seconds, shared with node-manager.
# gps-reader polls every 5 s.
GPS_FIX_MAX_AGE = 60
MESH_STATE_FILE = "/etc/mesh_ipv4_state"
# First line is the installed MANET release; updates rewrite it.
VERSION_FILE    = "/etc/manet_version.txt"
PORT            = 8080
ATAK_RUNTIME = Path('/run/manet-atak')
ATAK_DHCP_CONF = Path('/etc/dnsmasq.d/mesh-eud.conf')
ATAK_BOOT_ID = Path('/proc/sys/kernel/random/boot_id')
# Making a package generates an RSA key. Make one at a time.
TAK_PACKAGE_BUILD = threading.Lock()
REFRESH_MS      = 15000   # Status page polling interval (ms)
# Status and management routes share one node-local session cookie.
PERF_AUTH_COOKIE = 'manet_perf_auth'
# ManageRoutes serves this prefix on the status server's listening port.
# Management routes require the password cookie.
MANAGE_PREFIX = '/manage'
# Config / State Loaders


def atak_snapshot(conf):
    """Read the bounded local phone snapshot, expiring leases on monotonic time."""
    if conf.get('atak', '').strip().lower() in {'n', 'no', '0', 'false'}:
        return None
    empty = {'enabled': True, 'running': False, 'phones': []}
    try:
        with (ATAK_RUNTIME / 'status.json').open('rb') as stream:
            raw = stream.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            return empty
        data = json.loads(raw)
        if (not data.get('running') or not data.get('enabled')
                or data.get('boot_id') != ATAK_BOOT_ID.read_text().strip()):
            return empty
        mono = time.monotonic()
        peers = data.get('phones', [])
        if not isinstance(peers, list) or len(peers) > 253:
            return empty
        peers = [p for p in peers if isinstance(p, dict)
                 and isinstance(p.get('presence_deadline'), (int, float))
                 and mono < p['presence_deadline']]
        return dict(data, phones=peers)
    except (OSError, ValueError, TypeError, AttributeError):
        return empty


def atak_overview(conf):
    """Expose only the fields used by the local phone/controller panel."""
    snapshot = atak_snapshot(conf)
    if snapshot is None:
        return None
    mono = time.monotonic()
    def live(deadline):
        """Reject malformed or expired public evidence deadlines."""
        return type(deadline) in (int, float) and mono < deadline
    position = snapshot.get('selected')
    deadline = snapshot.get('selected_deadline')
    if (not isinstance(position, dict) or not snapshot['running'] or
            position.get('source') != 'manual' and
            not live(deadline)):
        position = None
    return {'enabled': snapshot['enabled'], 'running': snapshot['running'],
            'manual': (dict(id=snapshot['manual_release_id'], uid=snapshot.get('controller_uid'))
                       if position is not None and position.get('source') == 'manual'
                       and snapshot.get('manual_release_id') else None),
            'position': None if position is None else dict(
                lat=position.get('lat'), lon=position.get('lon'), hae=position.get('hae'),
                source=snapshot.get('selected_source')),
            'phones': [dict({key: peer.get(key) for key in ('uid', 'callsign', 'port', 'controller')},
                            tak_server=bool(peer.get('tak_server')) and
                            live(peer.get('tak_server_deadline')),
                            gps_disagreement_m=(peer.get('gps_disagreement_m') if
                                live(peer.get('gps_disagreement_deadline')) else None))
                       for peer in snapshot['phones']]}


def local_eud(client_ip):
    """Check that a client address is in this radio's EUD DHCP pool.

    manet-ui-firewall.sh applies the same boundary to port 80, but only after
    the pool is claimed. Reading the pool on every request also covers the
    time before that rule exists and after the pool moves. This is
    source-address admission on the trusted team network, not proof against a
    peer spoofing that address.
    """
    try:
        address = ipaddress.IPv4Address(client_ip)
        for line in ATAK_DHCP_CONF.read_text().splitlines():
            if line.startswith('dhcp-range='):
                parts = line.split('=', 1)[1].split(',')
                return ipaddress.IPv4Address(parts[0]) <= address <= ipaddress.IPv4Address(parts[1])
    except (OSError, ValueError, IndexError):
        pass
    return False


def get_provisioned_manage_password(conf=None):
    """Read the admin credential used by local web sessions."""
    if conf is None:
        conf = load_kv_file(MESH_CONF_FILE)
    return conf.get('admin_password', '').strip()


# SessionStore locks credential refresh, expiry, and login throttling.
# Password changes invalidate sessions at the next login or validation.
WEB_SESSIONS = SessionStore(get_provisioned_manage_password)

def parse_cookie_header(header):
    """Split cookie pairs while preserving equals signs in their values."""
    cookies = {}
    if not header:
        return cookies
    for part in header.split(';'):
        if '=' not in part:
            continue
        key, value = part.split('=', 1)
        cookies[key.strip()] = value.strip()
    return cookies

def normalize_local_redirect(target):
    """Keep redirects on this origin and reject unsafe header characters."""
    target = str(target or '/').strip()
    # Reject control bytes, DEL, and backslashes before emitting Location.
    if re.search(r'[\x00-\x1f\x7f\\]', target):
        return '/'
    if not target.startswith('/'):
        return '/'
    # A scheme-relative URL would let a browser leave this node.
    if target.startswith('//'):
        return '/'
    return target





















# Registry Parser





# batctl Wrappers

def norm_mac(mac):
    """Normalize MAC case and separators for cross-source lookups."""
    return mac.lower().replace('-', ':').strip()

def run_batctl_originators():
    """Parse `batctl o` into throughput and best-path maps.

      mbps_map: {mac -> best throughput}, indexed by originator and nexthop
      orig_map: {orig_mac -> {mbps, nexthop, iface}}, best path per originator

    BATMAN_V reports Mbit/s as `%u.%u` (originators.c): 43.2 means 43.2 Mbit/s.
    Preserve this metric without scaling it to a 0-255 link quality.
    """
    mbps_map = {}
    orig_map = {}  # orig_mac -> {'mbps': float, 'nexthop': str, 'iface': str}

    def _set_mbps(mac, mbps):
        """Keep the largest observed throughput for each MAC."""
        if mac and (mac not in mbps_map or mbps > mbps_map[mac]):
            mbps_map[mac] = mbps

    try:
        # Numeric MACs avoid name lookups; cap each BATMAN probe at 5 s.
        r = subprocess.run(['batctl', 'o', '-n'],
                           capture_output=True, text=True, timeout=5)
        orig_best = {}  # orig_mac -> (best_mbps, nexthop_mac, outgoing_iface)
        for line in r.stdout.splitlines():
            # Match optional best-route marker, MAC, age, rate, next hop,
            # and optional bracketed interface; ignore table headers.
            m = re.match(
                r'[\s*]+([0-9a-f:]{17})\s+[\d.]+(?:ms|s)\s+\(\s*([\d.]+)\)\s+([0-9a-f:]{17})(?:\s+\[\s*(\S+)\s*\])?',
                line)
            if m:
                orig    = norm_mac(m.group(1))
                mbps    = float(m.group(2))
                nexthop = norm_mac(m.group(3))
                iface   = (m.group(4) or '').strip()
                # Multiple radios may reach one originator; keep its max.
                prev = orig_best.get(orig)
                if prev is None or mbps > prev[0]:
                    orig_best[orig] = (mbps, nexthop, iface)

        for orig, (mbps, nexthop, iface) in orig_best.items():
            _set_mbps(orig, mbps)
            # Also index the path rate by the forwarding neighbor MAC.
            if nexthop != orig:
                _set_mbps(nexthop, mbps)
            orig_map[orig] = {'mbps': mbps, 'nexthop': nexthop, 'iface': iface}
    except Exception:
        pass
    return mbps_map, orig_map

def run_batctl_neighbors():
    """Return list of {iface, mac, mbps} from `batctl n`."""
    neighbors = []
    try:
        # A 5 s limit bounds collection when batman-adv is unresponsive.
        r = subprocess.run(['batctl', 'n', '-n'],
                           capture_output=True, text=True, timeout=5)
        for line in r.stdout.splitlines():
            # wlan0   aa:bb:cc:dd:ee:ff   0.500ms   (240)
            m = re.match(r'\s*(\S+)\s+([0-9a-f:]{17})\s+[\d.]+(?:ms|s)\s+\(\s*([\d.]+)\)', line)
            if m:
                neighbors.append({
                    'iface': m.group(1),
                    'mac':   norm_mac(m.group(2)),
                    'mbps':  float(m.group(3)),
                })
    except Exception:
        pass
    return neighbors

def run_batctl_gateways():
    """Return list of {mac, mbps, selected} from `batctl gwl`.

    Format: => <gw_mac>  <age>s (  <Mbit/s>)  <nexthop_mac> [<if>]
    Header lines and lines without a MAC are skipped.
    """
    gateways = []
    try:
        # Numeric output keeps gateway MACs comparable; allow up to 5 s.
        r = subprocess.run(['batctl', 'gwl', '-n'],
                           capture_output=True, text=True, timeout=5)
        for line in r.stdout.splitlines():
            # Skip header / blank lines
            if not line.strip() or line.startswith('[') or line.strip().startswith('Router'):
                continue
            # The arrow marks BATMAN's currently selected gateway.
            selected = line.lstrip().startswith('=>')
            # Extract first MAC on the line (the gateway's originator MAC)
            mac_m = re.search(r'([0-9a-f]{2}(?::[0-9a-f]{2}){5})', line)
            # Parentheses hold route throughput; absence displays as zero.
            mbps_m = re.search(r'\(\s*([\d.]+)\s*\)', line)
            if mac_m:
                gateways.append({
                    'mac':      norm_mac(mac_m.group(1)),
                    'mbps':     float(mbps_m.group(1)) if mbps_m else 0.0,
                    'selected': selected,
                })
    except Exception:
        pass
    return gateways

def get_my_mac():
    """Read the local bat0 MAC for registry and route matching."""
    try:
        # Limit the sysfs subprocess to 3 s if the interface is wedged.
        r = subprocess.run(['cat', '/sys/class/net/bat0/address'],
                           capture_output=True, text=True, timeout=3)
        return norm_mac(r.stdout.strip())
    except Exception:
        return None



# Local Node Detail Gathering

def get_battery():
    """Return a kernel power_supply battery dict, or None if unavailable.

    Read integer capacity from /sys/class/power_supply into percentage.
    Status is unknown; voltage, current, power, charging and timestamp are
    unavailable.
    """
    for root, dirs, files in os.walk('/sys/class/power_supply'):
        for d in dirs:
            cap_path  = os.path.join(root, d, 'capacity')
            type_path = os.path.join(root, d, 'type')
            try:
                with open(type_path) as f:
                    if f.read().strip().lower() != 'battery':
                        continue
                with open(cap_path) as f:
                    return {'percentage': int(f.read().strip()), 'status': 'unknown',
                            'voltage_v': None, 'current_ma': None, 'power_w': None,
                            'charging': None, 'timestamp': None}
            except Exception:
                continue
    return None

def best_orig_entry_for_node(node, orig_map):
    """Find the highest-throughput route across a node's MAC addresses."""
    if not isinstance(node, dict):
        return None
    # Route originators can use the primary MAC or another radio MAC.
    node_all_macs = set(node.get('all_macs', []))
    raw_mac = norm_mac(node.get('mac', ''))
    if raw_mac:
        node_all_macs.add(raw_mac)
    best_entry = None
    for omac, odata in orig_map.items():
        if omac in node_all_macs:
            if best_entry is None or odata.get('mbps', 0) > best_entry.get('mbps', 0):
                best_entry = odata
    return best_entry


def resolve_hop_count(node_id, node_by_id, orig_map, mac_to_node_id, visited=None):
    """Infer hops through known next-hop nodes, or return None."""
    if visited is None:
        visited = set()
    # Inconsistent route snapshots can loop; stop before recursing again.
    if node_id in visited:
        return None
    visited.add(node_id)

    node = node_by_id.get(node_id)
    if not node or node.get('is_me'):
        return None
    if node.get('is_direct'):
        return 1

    best_entry = best_orig_entry_for_node(node, orig_map)
    if not best_entry:
        return None

    node_all_macs = set(node.get('all_macs', []))
    raw_mac = norm_mac(node.get('mac', ''))
    if raw_mac:
        node_all_macs.add(raw_mac)

    nexthop = norm_mac(best_entry.get('nexthop', ''))
    if not nexthop:
        return None
    # Any MAC owned by the destination identifies a direct path.
    if nexthop in node_all_macs:
        return 1

    via_id = mac_to_node_id.get(nexthop)
    if not via_id or via_id == node_id:
        return None

    # Unknown intermediate nodes leave the hop count unknown.
    via_hops = resolve_hop_count(via_id, node_by_id, orig_map, mac_to_node_id, visited)
    if via_hops is None:
        return None
    return via_hops + 1

def _iw_dev_info():
    """Read wireless interface details from iw."""
    # iw dev info
    iw_info = {}
    try:
        # Bound the device dump to 5 s; missing output leaves partial data.
        r2 = subprocess.run(['iw', 'dev'], capture_output=True, text=True,
                            timeout=5)
        cur_iface = None
        for line in r2.stdout.splitlines():
            # Interface headers start a block; following fields belong to it.
            m = re.match(r'\s+Interface (\S+)', line)
            if m:
                cur_iface = m.group(1)
                iw_info[cur_iface] = {}
            if cur_iface:
                # Capture the first type word and the full SSID remainder.
                tm = re.search(r'type (\S+)', line)
                if tm: iw_info[cur_iface]['type'] = tm.group(1)
                sm = re.search(r'ssid (.+)', line)
                if sm: iw_info[cur_iface]['ssid'] = sm.group(1).strip()
                # Parse the channel number and parenthesized MHz value.
                fm = re.search(r'channel (\d+) \((\d+) MHz\)', line)
                if fm:
                    iw_info[cur_iface]['channel'] = fm.group(1)
                    iw_info[cur_iface]['freq_mhz'] = fm.group(2)
                # Preserve decimal dBm and any explicit GHz frequency.
                pm = re.search(r'txpower ([\d.]+) dBm', line)
                if pm: iw_info[cur_iface]['txpower_dbm'] = pm.group(1)
                freqm = re.search(r'([\d.]+) GHz', line)
                if freqm: iw_info[cur_iface]['freq'] = freqm.group(1)
                # The decimal wiphy index selects the PHY capability map.
                wm = re.search(r'wiphy (\d+)', line)
                if wm: iw_info[cur_iface]['wiphy'] = wm.group(1)
                # A hexadecimal wdev ID also carries the PHY in its high
                # 32 bits, so dumps without a wiphy line still map to it.
                dm = re.search(r'wdev (0x[0-9a-fA-F]+)', line)
                if dm:
                    iw_info[cur_iface]['wiphy'] = str(
                        int(dm.group(1), 16) >> 32)
    except Exception:
        pass
    return iw_info


def _phy_bands():
    """Read each phy band, preferring 2.4 GHz on dual-band radios."""
    # Build phy→band map: Band 1 = 2.4 GHz, Band 2 = 5 GHz
    # (IEEE 802.11 convention)
    # A phy with both bands → 2.4 GHz takes precedence (dual-band chip)
    phy_band = {}  # wiphy_num_str -> '2.4 GHz' | '5 GHz'
    try:
        # A stalled capability query gets at most 5 s of collection time.
        r3 = subprocess.run(['iw', 'phy'], capture_output=True, text=True,
                            timeout=5)
        cur_phy = None
        for line in r3.stdout.splitlines():
            # Wiphy headers scope the indented Band sections below them.
            pm = re.match(r'Wiphy phy(\d+)', line)
            if pm:
                cur_phy = pm.group(1)
                continue
            if cur_phy is None:
                continue
            bh = re.match(r'\s+Band (\d+):', line)
            if bh:
                band_num = int(bh.group(1))
                if band_num == 1:
                    phy_band[cur_phy] = '2.4 GHz'  # Band 1 always 2.4 GHz
                elif band_num == 2 and cur_phy not in phy_band:
                    # Band 2 = 5 GHz, only if no Band 1
                    phy_band[cur_phy] = '5 GHz'
    except Exception:
        pass
    return phy_band


def _add_drivers_and_bands(iw_info, phy_band):
    """Add driver, band, and transmit power details to wireless interfaces."""
    # Read driver via ethtool and assign band_label
    for iname in list(iw_info.keys()):
        driver = ''
        try:
            # Bound each driver query to 3 s; only driver: is needed.
            et = subprocess.run(['ethtool', '-i', iname], capture_output=True,
                                text=True, timeout=3)
            for line in et.stdout.splitlines():
                if line.startswith('driver:'):
                    driver = line.split(':', 1)[1].strip()
                    break
        except Exception:
            pass
        iw_info[iname]['driver'] = driver
        if 'morse' in driver:
            iw_info[iname]['band_label'] = 'HaLow'
        else:
            # Try runtime freq first, fall back to phy capability
            freq_str = iw_info[iname].get('freq', '')
            try:
                freq_f = float(freq_str)
                # GHz cutoffs separate sub-GHz HaLow, 2.4 GHz, and 5 GHz.
                if freq_f < 2.0:
                    iw_info[iname]['band_label'] = 'HaLow'
                elif freq_f < 3.0:
                    iw_info[iname]['band_label'] = '2.4 GHz'
                else:
                    iw_info[iname]['band_label'] = '5 GHz'
            except ValueError:
                wiphy_num = iw_info[iname].get('wiphy', '')
                iw_info[iname]['band_label'] = phy_band.get(wiphy_num, '')
        # Shared radio helpers keep displayed power limits and UI choices
        # consistent with the limits enforced when applying changes.
        cap = get_iface_txpower_cap(iname)
        if cap:
            iw_info[iname]['txpower_cap_dbm'] = cap
            iw_info[iname]['txpower_options_dbm'] = txpower_choices_from_cap(cap)


def _add_halow_runtime(iw_info):
    """Replace HaLow channel details with Morse runtime data."""
    # HaLow uses Morse runtime data because iw may report a Wi-Fi channel.
    for iname in list(iw_info.keys()):
        if 'morse' in iw_info[iname].get('driver', ''):
            iw_info[iname].update(get_halow_driver_info(iname))


def _bat0_slaves():
    """Read active and inactive bat0 interface membership."""
    # bat0 slaves (active interfaces per batctl)
    bat0_slaves_active   = set()   # confirmed active in batctl
    bat0_slaves_inactive = set()   # Listed but inactive
    try:
        # Bound membership collection to 5 s during mesh reconfiguration.
        bat_r = subprocess.run(['batctl', 'if'], capture_output=True,
                               text=True, timeout=5)
        for line in bat_r.stdout.splitlines():
            # Parse name: active/inactive, not the link operstate from ip.
            m_act = re.match(r'(\S+):\s+active', line)
            m_ina = re.match(r'(\S+):\s+inactive', line)
            if m_act: bat0_slaves_active.add(m_act.group(1))
            elif m_ina: bat0_slaves_inactive.add(m_ina.group(1))
    except Exception:
        pass
    bat0_all_slaves = bat0_slaves_active | bat0_slaves_inactive
    return bat0_slaves_active, bat0_slaves_inactive, bat0_all_slaves


def _running_supplicants():
    """Read interfaces with active supplicant units."""
    # which wpa_supplicant units are running
    wpa_running = set()
    try:
        # Limit unit enumeration to 5 s; absent matches imply no supplicant.
        sp = subprocess.run(
            ['systemctl', 'list-units', '--state=active', '--no-legend',
             'wpa_supplicant*', 'wpa_supplicant-s1g*'],
            capture_output=True, text=True, timeout=5)
        for line in sp.stdout.splitlines():
            # wpa_supplicant@wlan0.service or wpa_supplicant-s1g-wlan2.service
            m = re.search(r'wpa_supplicant[^@]*[@-](wlan\d+|halow\d+)', line)
            if m: wpa_running.add(m.group(1))
    except Exception:
        pass
    return wpa_running


def _no_mesh_ifaces():
    """Read interfaces excluded from mesh health checks."""
    # Non-mesh interfaces (EUD AP): must not be checked for bat0/wpa_supplicant
    no_mesh_ifaces = set()
    try:
        with open('/var/lib/no_mesh_if') as f:
            no_mesh_ifaces = {l.strip() for l in f if l.strip()}
    except Exception:
        pass
    return no_mesh_ifaces


def _interface_rows(raw, iw_info, bat0_slaves_active,
                    bat0_slaves_inactive, bat0_all_slaves,
                    wpa_running, eud_mode, no_mesh_ifaces):
    """Build interface rows with roles, health, and fault details."""
    from manet_wifi_uplink import uplink_owner
    owner = uplink_owner()
    ifaces = []
    for iface_data in raw:
        name   = iface_data.get('ifname', '')
        state  = iface_data.get('operstate', 'UNKNOWN')   # UP / DOWN / UNKNOWN
        flags  = iface_data.get('flags', [])

        if name == 'lo':
            continue

        # ip -j stores addresses per interface; omit fe80 link-local text
        # from the panel while retaining IPv4 and other IPv6 addresses.
        addrs = [a['local'] for a in iface_data.get('addr_info', [])
                 if a.get('family') in ('inet', 'inet6')
                 and not a['local'].startswith('fe80')]

        is_up   = state == 'UP'
        is_down = state == 'DOWN'
        iw      = iw_info.get(name, {})

        role   = 'other'
        health = 'ok'
        detail = ''
        faults = []   # list of human-readable problem strings

        if name == 'bat0':
            role   = 'bat'
            health = 'info'
            detail = 'BATMAN-ADV mesh bridge'
            if not is_up and state != 'UNKNOWN':
                health = 'fault'
                faults.append('bat0 is DOWN')
            elif not bat0_all_slaves:
                health = 'warn'
                faults.append('No interfaces enslaved to bat0')

        elif name == owner:
            role = 'uplink'
            health = 'ok' if is_up else 'warn'
            detail = 'Local Wi-Fi internet client'

        elif name == 'br0':
            role   = 'bridge'
            health = 'info'
            detail = 'L2 bridge (mesh + EUD)'
            if not addrs:
                health = 'warn'
                faults.append('No IP assigned')

        # Classify BATMAN members first, then eligible wlan candidates.
        # Nonmembers marked AP or excluded for EUD use skip mesh checks.
        elif name in bat0_all_slaves or (
            name.startswith('wlan') and
            name not in no_mesh_ifaces and
            iw.get('type') != 'AP' and
            # An ip master without batctl membership falls through to the
            # other-wireless warning below instead of a mesh health row.
            name not in [d.get('ifname') for d in raw
                         if d.get('master') == 'bat0']
        ):
            # Mesh radio
            role = 'mesh'
            freq        = iw.get('freq', '')
            ch          = iw.get('channel', '')
            band_label  = iw.get('band_label', '')
            if band_label:
                detail = f"{band_label}: ch{ch}" if ch else band_label
            elif freq:
                detail = f"Mesh radio: {freq}GHz ch{ch}"
            else:
                detail = 'Mesh radio'
            if iw.get('ssid'):
                detail += f" [{iw['ssid']}]"

            # Link-down outranks inactive membership, then missing bat0.
            if is_down:
                health = 'fault'
                faults.append(f'{name} is DOWN')
            elif name in bat0_slaves_inactive:
                health = 'fault'
                faults.append(f'Inactive in bat0 (wpa_supplicant issue?)')
            elif name not in bat0_slaves_active:
                health = 'warn'
                faults.append(f'Not active in bat0')

            # wpa_supplicant check only for mesh radios (not AP/no_mesh)
            if name not in wpa_running:
                if health == 'ok': health = 'warn'
                faults.append(f'wpa_supplicant not running for {name}')

        elif iw.get('type') == 'AP' or name in no_mesh_ifaces:
            role = 'ap'
            ssid = iw.get('ssid', '')
            freq = iw.get('freq', '')
            detail = f"EUD AP: {ssid}" + (f" ({freq}GHz)" if freq else '')
            if is_down:
                health = 'fault'
                faults.append(f'{name} AP is DOWN')
            elif not ssid:
                health = 'warn'
                faults.append('AP has no SSID (hostapd issue?)')

        elif name.startswith(('end', 'eth', 'enp', 'ens')):
            has_gw = False
            try:
                # A default route marks an uplink; cap each lookup at 3 s.
                rout = subprocess.run(['ip', 'route', 'show', 'dev', name],
                                      capture_output=True, text=True, timeout=3)
                has_gw = 'default' in rout.stdout
            except Exception:
                pass

            if has_gw:
                role   = 'gateway'
                detail = 'Ethernet: Internet gateway'
            elif is_up and eud_mode == 'wired':
                role   = 'eud-bridge'
                detail = 'Ethernet: EUD connection'
            else:
                role   = 'other'
                detail = 'Ethernet'
            # Ethernet DOWN is usually fine (cable unplugged):
            # just informational
            if is_down:
                health = 'info'
                detail += ' (no cable)' if not detail.endswith(')') else ''

        elif (
            (name.startswith('wlan') or name.startswith(('halow', 'mlan')))
            and name not in no_mesh_ifaces and name not in bat0_all_slaves
        ):
            # wlan not in bat0 and not AP: unexpected
            freq = iw.get('freq', '')
            detail = f"Wireless {freq}GHz" if freq else 'Wireless'
            if is_down:
                health = 'fault'
                faults.append(f'{name} is DOWN: not participating in mesh')
            elif name not in bat0_all_slaves and iw.get('type') != 'AP':
                health = 'warn'
                faults.append(
                    f'Not in bat0 and not an AP: check wpa_supplicant')

        # bat0/br0 report operstate=UNKNOWN. Use their UP flag for health.
        display_state = state
        if state == 'UNKNOWN' and name in ('bat0', 'br0'):
            display_state = 'UP' if 'UP' in flags else 'DOWN'

        ifaces.append({
            'name':     name,
            'role':     role,
            'health':   health,
            'detail':   detail,
            'faults':   faults,
            'addrs':    addrs,
            'state':    display_state,
            'channel':  iw.get('channel', ''),
            'freq_mhz': iw.get('freq_mhz', ''),
            'txpower_dbm': iw.get('txpower_dbm', ''),
            'txpower_cap_dbm': iw.get('txpower_cap_dbm', ''),
            'txpower_options_dbm': iw.get('txpower_options_dbm', []),
            'halow_bw': iw.get('halow_bw', ''),
            'halow_source': iw.get('halow_source', ''),
        })
    return ifaces


def _sort_interfaces(ifaces):
    """Sort interface rows by role and fault severity."""
    # Sort: bat0, mesh, ap, gateway, eud-bridge, bridge, other
    # Within each role, faulted interfaces sort first (most visible)
    health_order = {'fault': 0, 'warn': 1, 'ok': 2, 'info': 3}
    role_order   = {'bat': 0, 'mesh': 1, 'ap': 2, 'gateway': 3,
                    'eud-bridge': 4, 'bridge': 5, 'other': 6}
    ifaces.sort(key=lambda x: (role_order.get(x['role'], 9),
                              health_order.get(x['health'], 9)))
    return ifaces


def get_interfaces():
    """Return interface dicts with role, health, and fault details.

    Health values:
      'ok'    : up and functioning
      'warn'  : up but degraded (e.g. wpa_supplicant stopped)
      'fault' : down or not participating when expected
      'info'  : bridge, bat0, or loopback, with no health expectation
    """
    ifaces = []
    try:
        # ip JSON supplies row identity and addresses; without it there
        # are no rows to enrich. Bound the initial dump to 5 s.
        r = subprocess.run(['ip', '-j', 'addr'], capture_output=True,
                           text=True, timeout=5)
        raw = json.loads(r.stdout)
    except Exception:
        return ifaces

    # Identify drivers before Morse overrides; generic iw channels may
    # describe the Morse compatibility mapping instead of RF channels.
    iw_info = _iw_dev_info()
    phy_band = _phy_bands()
    _add_drivers_and_bands(iw_info, phy_band)
    _add_halow_runtime(iw_info)
    # Gather membership and exclusions before assigning interface roles.
    active, inactive, all_slaves = _bat0_slaves()
    wpa_running = _running_supplicants()
    conf = load_kv_file(MESH_CONF_FILE)
    eud_mode = conf.get('eud', 'wired')
    no_mesh_ifaces = _no_mesh_ifaces()
    ifaces = _interface_rows(raw, iw_info, active, inactive, all_slaves,
                            wpa_running, eud_mode, no_mesh_ifaces)
    return _sort_interfaces(ifaces)

def get_connected_euds():
    """Return active {mac, ip, hostname} entries from dnsmasq leases."""
    euds = []
    now = int(time.time())
    # dnsmasq lease locations vary; use the first readable file only.
    lease_paths = [
        '/var/lib/misc/dnsmasq.leases',
        '/tmp/dnsmasq.leases',
        '/run/dnsmasq.leases',
    ]
    for path in lease_paths:
        try:
            with open(path) as f:
                for line in f:
                    parts = line.strip().split()
                    if len(parts) >= 4:
                        # format: expiry mac ip hostname [clientid]
                        try:
                            expiry = int(parts[0])
                        except Exception:
                            expiry = 0
                        # Zero or malformed expiry is kept as unknown;
                        # only a known timestamp can expire this entry.
                        if expiry and expiry < now:
                            continue
                        # dnsmasq uses * when no hostname is available.
                        euds.append({
                            'mac':      parts[1],
                            'ip':       parts[2],
                            'hostname': parts[3] if parts[3] != '*' else '',
                            'expires_in': max(0, expiry - now) if expiry else None,
                        })
            break
        except Exception:
            continue
    return euds

def get_running_services():
    """Return service_name -> bool for elected/running mesh services."""
    # Unit aliases cover differing service package names on the nodes.
    checks = {
        'mumble':   ['mumble-server', 'murmur', 'mumble'],
        'mediamtx': ['mediamtx', 'rtsp-server'],
        'ntp':      ['chrony', 'chronyd', 'ntp', 'ntpd'],
        'syncthing':['syncthing'],
        'tak':      ['tak-server', 'takserver'],
    }
    results = {}
    for svc_name, unit_names in checks.items():
        active = False
        for unit in unit_names:
            try:
                # Quiet mode reports activity via exit status; allow 2 s
                # per alias so an unavailable systemd cannot stall polls.
                r = subprocess.run(
                    ['systemctl', 'is-active', '--quiet', unit],
                    timeout=2
                )
                if r.returncode == 0:
                    active = True
                    break
            except Exception:
                pass
        results[svc_name] = active
    return results



def enrich_interfaces_with_registry_mcs(ifaces, node_data):
    """Attach published TX/RX MCS telemetry to local interface rows."""
    if not ifaces or not isinstance(node_data, dict):
        return ifaces

    # Registry fields follow the fixed wlan0/1/2 radio assignments.
    mcs_by_iface = {
        'wlan0': {
            'tx_mcs': node_data.get('WIFI_24_TX_MCS', ''),
            'rx_mcs': node_data.get('WIFI_24_RX_MCS', ''),
        },
        'wlan1': {
            'tx_mcs': node_data.get('WIFI_5_TX_MCS', ''),
            'rx_mcs': node_data.get('WIFI_5_RX_MCS', ''),
        },
        'wlan2': {
            'tx_mcs': node_data.get('HALOW_TX_MCS', ''),
            'rx_mcs': node_data.get('HALOW_RX_MCS', ''),
        },
    }

    for iface in ifaces:
        if not isinstance(iface, dict):
            continue
        extra = mcs_by_iface.get(iface.get('name', ''), {})
        iface['tx_mcs'] = extra.get('tx_mcs', '')
        iface['rx_mcs'] = extra.get('rx_mcs', '')
    return ifaces

def get_manet_version():
    """Return the installed MANET release, or '' when the file is unreadable."""
    try:
        with open(VERSION_FILE) as f:
            return f.readline().strip()
    except OSError:
        return ''

# Negative infinity forces the first power probe. HTTP callers serialize
# local collection through STATUS_CACHE; this cache has no separate lock.
_POWER_CACHE = {'at': float('-inf'), 'data': {'available': False}}

def get_power_status():
    """Return cached throttling/under-voltage state from manet-power-status.sh.

    The shell script also supplies the MOTD bitmask decoding. Cache briefly
    because every dashboard polls and power state changes slowly.
    """
    now = time.monotonic()
    # Reuse power data for 10 s on a monotonic clock despite wall-clock sync.
    if now - _POWER_CACHE['at'] < 10:
        return _POWER_CACHE['data']
    data = {'available': False}
    try:
        # The helper emits JSON; a 5 s timeout leaves availability false.
        out = subprocess.run(
            ['/usr/local/bin/manet-power-status.sh', '--json'],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
        if out:
            data = json.loads(out)
    except Exception:
        pass
    _POWER_CACHE['at'] = now
    _POWER_CACHE['data'] = data
    return data

def assemble_local_data():
    """Combine live probes and registry telemetry for the local panel."""
    conf     = load_kv_file(MESH_CONF_FILE)
    state    = load_kv_file(MESH_STATE_FILE)
    hostname = get_my_hostname()
    battery  = get_battery()
    ifaces   = get_interfaces()
    euds     = get_connected_euds()
    services = get_running_services()
    uptime   = get_local_uptime()
    power    = get_power_status()

    # Pull self entry from registry for extra fields
    nodes_raw = parse_registry(REGISTRY_FILE)
    my_mac    = get_my_mac()
    my_node   = {}
    for nid, ndata in nodes_raw.items():
        if norm_mac(ndata.get('MAC_ADDRESS', '')) == my_mac or ndata.get('HOSTNAME', '') == hostname:
            my_node = ndata
            break

    ifaces = enrich_interfaces_with_registry_mcs(ifaces, my_node)

    # Read GPS directly from gps-reader, falling back to the registry.
    # Each write updates its timestamp. Treat a stale file as no fix.
    gps = {'available': False, 'lat': '', 'lon': '', 'alt': ''}
    try:
        with open('/run/gps_status.json') as _gf:
            _gd = json.load(_gf)
        # Age on the boot clock where the reader provides it, so a time sync
        # stepping the wall clock neither hides nor freezes the position.
        if isinstance(_gd.get('written_boot'), (int, float)):
            _age = time.clock_gettime(time.CLOCK_BOOTTIME) - _gd['written_boot']
        else:
            _age = time.time() - _gd.get('timestamp', 0)
        # Accept at most 5 s into the future and 60 s of fix age.
        if _gd.get('has_fix') and -5 <= _age <= GPS_FIX_MAX_AGE:
            gps = {
                'available': True,
                'lat': str(_gd['latitude']),
                'lon': str(_gd['longitude']),
                'alt': str(_gd.get('altitude', '')),
            }
    except Exception:
        pass
    if not gps['available']:
        gps = {
            'available': bool(my_node.get('GPS_LATITUDE')),
            'lat':       my_node.get('GPS_LATITUDE', ''),
            'lon':       my_node.get('GPS_LONGITUDE', ''),
            'alt':       my_node.get('GPS_ALTITUDE', ''),
        }

    return {
        'hostname':  hostname,
        'version':   get_manet_version(),
        # Require the remembered allocation on br0; omit service VIPs.
        'ip':        primary_ipv4(state, conf, next(
            (iface['addrs'] for iface in ifaces if iface['name'] == 'br0'), [])),
        'mac':       my_mac or '',
        'uptime':    uptime,
        'battery':   battery,
        'gps':       gps,
        'interfaces': ifaces,
        'euds':      euds,
        'services':  services,
        'power':     power,
        'eud_mode':  conf.get('eud', 'wired'),
        'ap_ssid':   configured_ssid(),
        'mesh_ssid': conf.get('mesh_ssid', ''),
        'recovery': recovery_status(conf, nodes_raw, hostname),
        'atak': atak_overview(conf),
    }

def assemble_peer_data(peer_ip):
    """Peer detail for the status drawer, entirely from the registry.

    Alfred replicates the detail data, so briefly unreachable peers can still
    be shown without waiting for an HTTP request to time out.
    """
    for ndata in parse_registry(REGISTRY_FILE).values():
        if ndata.get('IPV4_ADDRESS') != peer_ip:
            continue

        battery = None
        if ndata.get('BATTERY_PERCENTAGE'):
            try:
                battery = {'percentage': int(ndata['BATTERY_PERCENTAGE']),
                           'status': 'unknown', 'voltage_v': None, 'current_ma': None,
                           'power_w': None, 'charging': None, 'timestamp': None}
            except ValueError:
                battery = None

        # A published count still works when peer lease details are absent.
        try:
            eud_count = int(ndata.get('EUD_COUNT') or 0)
        except (TypeError, ValueError):
            eud_count = 0
        panel = peer_status_panel(ndata)

        return {
            'hostname':   ndata.get('HOSTNAME', ''),
            'ip':         peer_ip,
            'mac':        ndata.get('MAC_ADDRESS', ''),
            'uptime':     fmt_uptime(ndata.get('UPTIME_SECONDS', '')),
            'battery':    battery,
            'gps': {
                'available': bool(ndata.get('GPS_LATITUDE')),
                'lat':       ndata.get('GPS_LATITUDE', ''),
                'lon':       ndata.get('GPS_LONGITUDE', ''),
                'alt':       ndata.get('GPS_ALTITUDE', ''),
            },
            'interfaces': panel['interfaces'],
            'euds':       panel['euds'],
            'eud_count':  panel['eud_count'] if panel['eud_count'] else eud_count,
            'services':   panel['services'],
            'eud_mode':   ndata.get('EUD_MODE', ''),
            'ap_ssid':    ndata.get('AP_SSID', ''),
            'mesh_ssid':  '',
            'stale':      node_state(ndata) != 'ACTIVE',
        }
    return None




# Access Control

def is_allowed_ip(client_ip):
    """Allow loopback and this radio's EUD pool; other radios get 403."""
    return client_ip in ('127.0.0.1', '::1') or local_eud(client_ip)


# Data Assembly

def assemble_debug_data():
    """Collect route samples and registry MACs for topology diagnostics."""
    _, orig_map = run_batctl_originators()
    neighbors  = run_batctl_neighbors()
    gateways   = run_batctl_gateways()
    nodes_raw  = parse_registry(REGISTRY_FILE)
    debug = {
        'gateways':  gateways,
        'neighbors': neighbors,
        # Limit the route diagnostic sample to five entries.
        'orig_map_sample': {k: v for k, v in list(orig_map.items())[:5]},
        'node_macs': {
            nid: {
                'hostname': nd.get('HOSTNAME'),
                'primary':  nd.get('MAC_ADDRESS'),
                'all':      nd.get('MAC_ADDRESSES'),
            }
            for nid, nd in nodes_raw.items()
        }
    }
    return debug


def assemble_status_data():
    """Combine registry nodes and BATMAN routes into the topology view."""
    conf       = load_kv_file(MESH_CONF_FILE)
    state      = load_kv_file(MESH_STATE_FILE)
    nodes_raw  = parse_registry(REGISTRY_FILE)
    local_battery = get_battery()
    orig_mbps, orig_map = run_batctl_originators()
    neighbors  = run_batctl_neighbors()
    gateways   = run_batctl_gateways()
    my_mac     = get_my_mac()
    my_host    = get_my_hostname()

    neighbor_macs = {n['mac'] for n in neighbors}
    selected_gw   = next((g['mac'] for g in gateways if g['selected']), None)

    # If batctl gwl has no gateways, fall back to registry IS_GATEWAY flags.
    # This covers nodes that have internet but haven't configured batctl gw server.
    registry_gw_nodes = [
        nid for nid, nd in nodes_raw.items()
        if nd.get('IS_GATEWAY', 'false').lower() == 'true'
    ]
    if not gateways and registry_gw_nodes:
        # Use the registry gateway with the best throughput as "selected"
        def _node_mbps(nid):
            """Score a gateway by its first MAC with known throughput."""
            nd = nodes_raw[nid]
            for m in nd.get('MAC_ADDRESSES', '').split(','):
                t = orig_mbps.get(norm_mac(m.strip()))
                if t is not None:
                    return t
            return 0
        best_gw_nid = max(registry_gw_nodes, key=_node_mbps)
        best_gw_nd  = nodes_raw[best_gw_nid]
        selected_gw = norm_mac(best_gw_nd.get('MAC_ADDRESS', ''))
        gateways    = [{'mac': selected_gw, 'mbps': 0, 'selected': True}]

    node_list = []
    self_found = False

    for nid, ndata in nodes_raw.items():
        raw_mac  = ndata.get('MAC_ADDRESS', '')
        node_mac = norm_mac(raw_mac)
        hostname = ndata.get('HOSTNAME', 'unknown')

        # Throughput: check primary mac then all macs
        mbps = orig_mbps.get(node_mac)
        if mbps is None:
            for alt_mac in ndata.get('MAC_ADDRESSES', '').split(','):
                alt = norm_mac(alt_mac)
                if alt in orig_mbps:
                    mbps = orig_mbps[alt]
                    break

        # Hostname also identifies self while bat0 is unavailable.
        is_me = (my_mac and node_mac == my_mac) or (hostname == my_host)
        if is_me:
            mbps = None
            self_found = True

        battery = {'percentage': int(ndata['BATTERY_PERCENTAGE'])} if ndata.get('BATTERY_PERCENTAGE') else None
        if is_me and local_battery and local_battery.get('percentage') is not None:
            battery = local_battery

        # Neighbor and originator tables may identify different radio MACs.
        all_node_macs = [norm_mac(m) for m in ndata.get('MAC_ADDRESSES', '').split(',') if m.strip()]
        is_direct = any(m in neighbor_macs for m in all_node_macs) or node_mac in neighbor_macs
        best_link = {}
        if not is_me:
            for omac, odata in orig_map.items():
                if omac == node_mac or omac in all_node_macs:
                    if not best_link or odata.get('mbps', 0) > best_link.get('mbps', 0):
                        best_link = {
                            'iface':   odata.get('iface', ''),
                            'nexthop': odata.get('nexthop', ''),
                            'mbps':    odata.get('mbps'),
                        }

        node_list.append({
            'id':           nid,
            'hostname':     hostname,
            'device_name':  (conf.get('device_name', '') if is_me
                             else ndata.get('DEVICE_NAME', '')),
            'mac':          raw_mac,
            'ip':           ndata.get('IPV4_ADDRESS', ''),
            'mbps':         mbps,
            'is_me':        is_me,
            'is_direct':    is_direct or is_me,
            'is_gateway':   ndata.get('IS_GATEWAY', 'false').lower() == 'true',
            'is_selected_gw': bool(selected_gw and (
                node_mac == selected_gw or
                selected_gw in [norm_mac(m) for m in ndata.get('MAC_ADDRESSES','').split(',') if m.strip()]
            )),
            'uptime':       fmt_uptime(ndata.get('UPTIME_SECONDS', '')),
            'cpu':          (f"{float(ndata['CPU_LOAD_AVERAGE']):.2f}" if ndata.get('CPU_LOAD_AVERAGE') else ''),
            'battery':      battery,
            'mumble':       ndata.get('IS_MUMBLE_SERVER', 'false').lower() == 'true',
            'mediamtx':     ndata.get('IS_MEDIAMTX_SERVER', 'false').lower() == 'true',
            'ntp':          ndata.get('IS_NTP_SERVER', 'false').lower() == 'true',
            'state':        node_state(ndata),
            'ch_2g':        ndata.get('DATA_CHANNEL_2_4', ''),
            'ch_5g':        ndata.get('DATA_CHANNEL_5_0', ''),
            'limp':         ndata.get('IS_IN_LIMP_MODE', 'false').lower() == 'true',
            'all_macs':     [norm_mac(m) for m in ndata.get('MAC_ADDRESSES', '').split(',') if m.strip()],
            'best_link':    best_link,
            'hop_count':    None,
            # Convert observation age to epoch seconds for the browser.
            'last_seen':    int(time.time() - observed_age(ndata)) if observed_age(ndata) is not None else 0,
        })

    # If self not in registry, inject a placeholder
    if not self_found and my_host:
        node_list.insert(0, {
            'id': 'self',
            'hostname': my_host,
            'device_name': conf.get('device_name', ''),
            'mac': my_mac or '',
            'ip': (state.get('CURRENT_IPV4') or ''),
            'mbps': None, 'is_me': True, 'is_direct': True,
            'is_gateway': False, 'is_selected_gw': False,
            'uptime': '', 'cpu': '', 'battery': None,
            'mumble': False, 'mediamtx': False, 'ntp': False,
            'state': 'ACTIVE', 'ch_2g': '', 'ch_5g': '', 'limp': False,
            'hop_count': None, 'last_seen': str(int(time.time())),
        })

    # Self first, then descending throughput; unknown rates sort last.
    node_list.sort(key=lambda n: (not n['is_me'], -(n['mbps'] if n['mbps'] is not None else -1)))

    # Build topology edges from batctl o nexthop data
    # mac_to_node_id: every MAC (all interfaces) -> node_id
    mac_to_node_id = {}
    for node in node_list:
        for m in node.get('all_macs', []):
            mac_to_node_id[m] = node['id']
        mac_to_node_id[norm_mac(node['mac'])] = node['id']
    node_by_id = {node['id']: node for node in node_list}

    for node in node_list:
        if node.get('is_me'):
            continue
        node['hop_count'] = resolve_hop_count(node['id'], node_by_id, orig_map, mac_to_node_id)

    edges = []
    self_node = next((n for n in node_list if n['is_me']), None)
    if self_node:
        for node in node_list:
            if node['is_me']:
                continue
            node_all_macs = set(node.get('all_macs', []))

            # Find the best orig_map entry for this node (match any of its MACs)
            best_entry = None
            for omac, odata in orig_map.items():
                if omac in node_all_macs:
                    if best_entry is None or odata['mbps'] > best_entry['mbps']:
                        best_entry = odata

            if best_entry is None:
                # Node in registry but not in originator table: no path known
                edges.append({
                    'source':  self_node['id'],
                    'target':  node['id'],
                    'type':    'unknown',
                    'via':     None,
                    'mbps':    node['mbps'],
                })
                continue

            nexthop = best_entry['nexthop']
            # A nexthop matching this node's MAC is a direct link.
            if nexthop in node_all_macs or node['is_direct']:
                edges.append({
                    'source': self_node['id'],
                    'target': node['id'],
                    'type':   'direct',
                    'via':    None,
                    'mbps':   node['mbps'],
                })
            else:
                # nexthop is a different node -> multi-hop via that node
                via_id = mac_to_node_id.get(nexthop)
                edges.append({
                    'source': self_node['id'],
                    'target': node['id'],
                    'type':   'multihop',
                    'via':    via_id,
                    'mbps':   node['mbps'],
                })

        # Infer B->C adjacency when A routes to C through B.
        inferred = set()
        for edge in list(edges):
            if edge['type'] == 'multihop' and edge['via']:
                # Canonical endpoint order deduplicates undirected edges.
                pair = tuple(sorted([edge['via'], edge['target']]))
                if pair not in inferred:
                    inferred.add(pair)
                    # Inferred edge: use the target node's throughput (conservative)
                    target_node = next((n for n in node_list if n['id'] == edge['target']), None)
                    edges.append({
                        'source': edge['via'],
                        'target': edge['target'],
                        'type':   'inferred',
                        'via':    None,
                        'mbps':   target_node['mbps'] if target_node else None,
                    })

    return {
        'nodes':          node_list,
        'my_mac':         my_mac or '',
        'my_hostname':    my_host,
        'my_ip':          next((n['ip'] for n in node_list if n.get('is_me')), '') or (state.get('CURRENT_IPV4') or ''),
        'mesh_ssid':      conf.get('mesh_ssid', ''),
        'network':        conf.get('ipv4_network', ''),
        'gateway_count':  len(gateways),  # includes registry fallback
        'selected_gw':    selected_gw or '',
        'neighbors':      neighbors,
        'edges':          edges,
        'timestamp':      int(time.time()),
    }


# HTML Pages

# Shared status styles are injected once by render_status_page.
CSS = """
:root {
  --bg:       #ebeae8;
  --surface:  #ffffff;
  --panel:    #f7f6f3;
  --border:   #d6d2cb;
  --border2:  #e7e2da;
  --accent:   #02000d;
  --accent2:  #ecb000;
  --info:     #02000d;
  --fer-yellow:#ecb000;
  --fer-black:#02000d;
  --text:     #02000d;
  --muted:    #615f68;
  --small-text: 12px;
  --good:     #16813d;
  --ok:       #ecb000;
  --warn:     #ecb000;
  --warn-text:#806000;
  --bad:      #c22c25;
  --gw:       #ecb000;
  --self:     #ecb000;
  --shadow:   0 18px 50px rgba(2,0,13,.10);
  --font:     Roobert, Arial, sans-serif;
}
:root[data-theme="dark"] {
  --bg:       #02000d;
  --surface:  #121118;
  --panel:    #0b0a12;
  --border:   #34313b;
  --border2:  #24212b;
  --accent:   #f8f6ef;
  --accent2:  #ecb000;
  --info:     #9fa8ff;
  --text:     #f8f6ef;
  --muted:    #aaa5b2;
  --good:     #70d99a;
  --warn-text:#ecb000;
  --bad:      #ffaaa4;
  --gw:       #ecb000;
  --self:     #ecb000;
  --shadow:   0 18px 50px rgba(0,0,0,.36);
}
* { box-sizing: border-box; margin: 0; padding: 0; }
:root { color-scheme: light; }
:root[data-theme="dark"] { color-scheme: dark; }
:focus-visible { outline: 3px solid var(--info); outline-offset: 3px; }
::selection { background: var(--accent2); color: var(--fer-black); }
html { min-height: 100%; scroll-behavior: smooth; }
body { min-height: 100%; background: var(--bg); color: var(--text); font-family: var(--font); font-size: 13px; overflow-x: hidden; overflow-y: auto; -webkit-overflow-scrolling: touch; overscroll-behavior-y: auto; text-rendering: optimizeLegibility; }
body {
  background:
    radial-gradient(circle at top left, rgba(236,176,0,.18), transparent 28%),
    radial-gradient(circle at top right, rgba(2,0,13,.08), transparent 24%),
    var(--bg);
}

/* ── Layout ── */
#app { display: flex; flex-direction: column; min-height: 100vh; }
#header { background: rgba(255,255,255,.94); backdrop-filter: blur(18px); border-bottom: 1px solid var(--border2); padding: 10px 14px 10px 0; display: grid; grid-template-columns: auto 1fr; grid-template-areas: "brand brand" "meta meta" "actions actions"; row-gap: 8px; column-gap: 12px; flex-shrink: 0; min-height: 58px; box-shadow: 0 1px 0 rgba(2,0,13,.05); position: relative; }
#header::after { content:''; position:absolute; left:0; right:0; bottom:0; height:2px; background: linear-gradient(90deg, rgba(236,176,0,.92) 0 36%, rgba(236,176,0,.28) 36% 68%, transparent 68%); pointer-events:none; }
:root[data-theme="dark"] #header { background: rgba(18,17,24,.92); }
/* Health pill: left edge strip */
#hdr-health { display: flex; align-items: center; gap: 7px; padding: 0 14px 0 12px;
              border-right: 1px solid var(--border); margin-right: 12px; flex-shrink: 0;
              transition: background 0.4s; }
#hdr-health-dot { width: 9px; height: 9px; border-radius: 50%; flex-shrink: 0;
                  box-shadow: none; transition: background 0.4s, color 0.4s; }
#hdr-health-label { font-size:var(--small-text); font-weight: 800; letter-spacing: 0;
                    transition: color 0.4s; white-space: nowrap; }
.health-ok   { color: var(--good); background: rgba(22,163,74,.07); }
.health-warn { color: var(--warn-text); background: rgba(236,176,0,.12); }
.health-fault{ color: var(--bad); background: rgba(180,35,24,.08); }
.health-loading { color: var(--muted); background: transparent; }
.hdr-brand { grid-area: brand; display:flex; align-items:center; gap:8px; min-width:0; padding-left:12px; }
.fer-lockup { display:flex; align-items:center; justify-content:flex-start; align-self:center; height:58px; padding:0 12px 0 0; border-right:1px solid var(--border); color:var(--fer-black); overflow:hidden; flex:0 0 auto; }
/* the badge is near-square, so height drives the size and width follows the
   aspect ratio: a fixed width would letterbox it and leave dead space */
.manet-logo-img { display:block; width:auto; height:44px; max-width:100%; object-fit:contain; object-position:left center; filter:none; transition:height .18s ease; }
:root[data-theme="dark"] .fer-lockup { color:#ffffff; }
/* no brightness(0) invert(1) here: that flattens the badge to a solid silhouette */
.hdr-logo { color: var(--text); font-size: 17px; letter-spacing: 0; font-weight: 900; display:flex; align-items:center; min-height:46px; line-height:1; }
.hdr-logo span { color: var(--accent2); }
.theme-toggle { border:1px solid var(--accent2); background:rgba(236,176,0,.10); color:var(--text); border-radius:999px; padding:6px 10px; font-family:var(--font); font-size:var(--small-text); font-weight:850; cursor:pointer; min-width:74px; }
.theme-toggle:hover { background:var(--accent2); color:var(--fer-black); box-shadow:0 8px 22px rgba(236,176,0,.20); }
.perf-link-btn { border:1px solid var(--accent2); background:var(--accent2); color:var(--fer-black); border-radius:999px; padding:6px 12px; font-family:var(--font); font-size:var(--small-text); font-weight:850; cursor:pointer; min-width:92px; transition:background .18s ease,color .18s ease,box-shadow .18s ease,transform .18s ease; box-shadow:0 8px 20px rgba(236,176,0,.16); }
.perf-link-btn:hover { background:#f6c62f; color:var(--fer-black); box-shadow:0 10px 24px rgba(236,176,0,.26); transform:translateY(-1px); }
:root[data-theme="dark"] .perf-link-btn { background:var(--accent2); color:var(--fer-black); border-color:var(--accent2); }
:root[data-theme="dark"] .perf-link-btn:hover { background:#f6c62f; color:var(--fer-black); box-shadow:0 10px 24px rgba(236,176,0,.28); }
/* Centre identity items */
#header .meta { color: var(--muted); font-size:var(--small-text); display: flex; align-items: center; }
#hdr-meta { grid-area: meta; display:flex; align-items:center; gap:0; flex-wrap:wrap; min-width:0; padding-left:12px; }
#hdr-hostname { color: var(--text); font-size: 13px; font-weight: 800; padding-right: 10px;
                border-right: 1px solid var(--border); margin-right: 10px; }
#hdr-ssid { color: var(--text); }
#header .spacer { display:none; }
/* Right-side items */
#hdr-right { grid-area: actions; display: flex; align-items: center; gap: 12px; flex-wrap:wrap; padding-left:12px; }
#hdr-gw-label { font-size:var(--small-text); }
.gw-ok   { color: var(--good); }
.gw-none { color: var(--muted); }
.pill { display: inline-block; padding: 4px 9px; border-radius: 999px; font-size:var(--small-text); font-weight: 800; letter-spacing: 0; }
.pill-accent { background: rgba(236,176,0,.10); color: var(--text); border: 1px solid rgba(236,176,0,.30); }
.pill-gw     { background: rgba(236,176,0,.14); color: var(--text); border: 1px solid rgba(236,176,0,.38); }
.pill-self   { background: rgba(236,176,0,.16); color: var(--text); border: 1px solid rgba(236,176,0,.34); }

/* ── Main Panels ── */
#main { display: grid; grid-template-columns: minmax(0, 1fr) 320px; gap: 16px; flex: 1; padding: 16px; align-items: start; }
#topo-panel {
  position: relative; min-width: 0; min-height: 520px;
  /* Flat panel on purpose: decorative blobs behind the canvas read as
     mesh activity at a glance and pulled the eye off the real nodes. */
  background: var(--panel);
  border: 1px solid var(--border2);
  border-radius: 18px;
  overflow: hidden;
  box-shadow:
    inset 0 0 0 1px rgba(2,0,13,.04),
    0 22px 52px rgba(2,0,13,.08);
}
#topo-panel canvas { width: 100%; height: 100%; display: block; touch-action: pan-y pinch-zoom; }
#side-panel { width: 100%; overflow: visible; border: 1px solid var(--border2); border-radius: 18px; background: var(--surface); box-shadow: 0 18px 44px rgba(2,0,13,.06); }

/* ── Node Table ── */
.section-hdr { padding: 12px 14px; font-size:var(--small-text); font-weight: 800; letter-spacing: .3px; color: var(--muted); text-transform: none; border-bottom: 1px solid var(--border2); position: sticky; top: 0; background: color-mix(in srgb, var(--surface) 92%, transparent); backdrop-filter: blur(12px); z-index: 1; }
.node-row { border-bottom: 1px solid var(--border2); transition: background .18s ease; }
.node-row:hover { background: rgba(236,176,0,.08); }
.node-row.is-me { border-left: 2px solid var(--self); }
.node-row.is-gw { border-left: 2px solid var(--gw); }
.node-row.is-me.is-gw { border-left: 2px solid var(--gw); }
.node-row.peer-selected { background: rgba(236,176,0,.12); outline: 1px solid rgba(236,176,0,.36); outline-offset: -1px; }
.node-summary { display:block; width:100%; min-width:0; padding:12px; border:0; background:transparent; color:inherit; font:inherit; text-align:left; cursor:pointer; }
.node-summary:focus-visible { outline-offset:-3px; }
.node-summary .node-ip { display:block; }
.node-summary .link-bar-wrap, .node-summary .link-bar { display:block; }
.node-summary .node-name { flex-wrap:wrap; overflow-wrap:anywhere; }
.node-summary .node-name::after { content:'+'; margin-left:auto; color:var(--muted); font-size:18px; font-weight:400; }
.node-summary[aria-expanded="true"] .node-name::after { content:'−'; }
.node-name { font-size:var(--small-text); font-weight: bold; display: flex; align-items: center; gap: 5px; margin-bottom: 2px; }
.node-ip { color: var(--muted); font-size:var(--small-text); margin-bottom: 2px; }
.node-meta { display: flex; gap: 5px; flex-wrap: wrap; }
.node-inline-detail { margin:0 10px 10px; border: 1px solid var(--border2); border-radius: 14px; overflow: hidden; background: color-mix(in srgb, var(--surface) 96%, rgba(236,176,0,.06)); box-shadow: 0 16px 34px rgba(2,0,13,.05); }
.inline-detail-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; padding: 10px 12px; border-bottom: 1px solid var(--border2); background: transparent; }
.inline-detail-title { font-size:var(--small-text); font-weight: 800; color: var(--text); }
.node-inline-detail .section-hdr { position: static; top: auto; }
.badge { padding: 3px 7px; border-radius: 999px; font-size:var(--small-text); font-weight: 750; }
.badge-link-great  { background: rgba(22,163,74,.07); color: var(--text); border:1px solid rgba(22,163,74,.28); }
.badge-link-ok     { background: rgba(236,176,0,.10); color: var(--text); border:1px solid rgba(236,176,0,.28); }
.badge-link-warn   { background: rgba(217,119,6,.08); color: var(--text); border:1px solid rgba(217,119,6,.28); }
.badge-link-bad    { background: rgba(180,35,24,.08); color: var(--text); border:1px solid rgba(180,35,24,.28); }
.badge-link-none   { background: var(--panel); color: var(--muted); }
.badge-svc       { background: rgba(236,176,0,.10); color: var(--text); border:1px solid rgba(236,176,0,.26); }
.badge-gw        { background: rgba(236,176,0,.14); color: var(--text); }
.badge-direct    { background: #ecfdf3; color: #136c36; }
.badge-bestlink  { background: rgba(2,0,13,.08); color: var(--text); border: 1px solid rgba(2,0,13,.18); }
:root[data-theme="dark"] .badge-bestlink { background: rgba(248,246,239,.08); border-color: rgba(248,246,239,.18); }
.self-node-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 4px 10px;
  border-radius: 999px;
  font-size:var(--small-text);
  font-weight: 850;
  letter-spacing: .2px;
  background: linear-gradient(135deg, rgba(236,176,0,.96), rgba(236,176,0,.82));
  color: var(--fer-black);
  border: 1px solid rgba(236,176,0,.40);
  box-shadow: 0 0 0 1px rgba(236,176,0,.12), 0 0 18px rgba(236,176,0,.18), 0 0 30px rgba(236,176,0,.16);
}
:root[data-theme="dark"] .self-node-badge {
  background: linear-gradient(135deg, rgba(236,176,0,.96), rgba(236,176,0,.82));
  color: var(--fer-black);
  border-color: rgba(236,176,0,.48);
  box-shadow: 0 0 0 1px rgba(236,176,0,.14), 0 0 18px rgba(236,176,0,.20), 0 0 34px rgba(236,176,0,.18);
}
.link-bar-wrap     { margin-top: 6px; height: 5px; background: var(--border2); border-radius: 999px; overflow: hidden; }
.link-bar          { height: 100%; border-radius: 2px; transition: width .5s; }

/* ── Tooltip ── */
/* ── Admin Page ── */
.admin-wrap { max-width: 600px; margin: 0 auto; padding: 16px 12px 40px; }
.admin-wrap h2 { color: var(--text); font-size: 18px; letter-spacing: 0; margin-bottom: 4px; }
.admin-wrap .notice { color: #8a6a00; font-size:var(--small-text); margin-bottom: 20px; padding: 8px; background: rgba(236,176,0,.12); border: 1px solid rgba(236,176,0,.28); border-radius: 4px; }
.form-section { background: var(--surface); border: 1px solid var(--border2); border-radius: 8px; margin-bottom: 16px; box-shadow: var(--shadow); }
.form-section-title { padding: 12px 14px; font-size:var(--small-text); font-weight: 800; letter-spacing: 0; color: var(--text); text-transform: none; border-bottom: 1px solid var(--border2); }
.form-row { display: flex; align-items: center; gap: 10px; padding: 10px 14px; border-bottom: 1px solid var(--border2); }
.form-row:last-child { border-bottom: none; }
.form-row label { flex: 0 0 160px; color: var(--text); font-size:var(--small-text); }
.form-row .hint  { font-size:var(--small-text); color: var(--muted); display: block; margin-top: 2px; }
.form-row input[type=text], .form-row input[type=password], .form-row select {
  flex: 1; background: var(--surface); border: 1px solid var(--border); color: var(--text);
  padding: 5px 8px; border-radius: 4px; font-family: var(--font); font-size:var(--small-text);
}
.form-row input[type=text]:focus, .form-row input[type=password]:focus, .form-row select:focus {
  outline: none; border-color: var(--accent);
}
.form-row select option { background: var(--surface); }
.form-row input[type=checkbox] { width: 16px; height: 16px; accent-color: var(--accent); }
.form-btn { display: block; width: 100%; padding: 10px; background: var(--accent2); color: var(--fer-black);
  border: 1px solid var(--accent2); border-radius: 8px; font-family: var(--font); font-size: 13px; font-weight:850; letter-spacing: 0;
  cursor: not-allowed; opacity: .6; margin-top: 8px; text-transform: uppercase; }
.form-btn.active { cursor: pointer; opacity: 1; }

/* ── Local Node Panel ── */
.local-panel { border-bottom: 1px solid var(--border2); }
.local-row { display: flex; align-items: flex-start; gap: 8px; padding: 7px 12px; border-bottom: 1px solid var(--border2); font-size:var(--small-text); }
.local-row:last-child { border-bottom: none; }
.local-label { flex: 0 0 90px; color: var(--muted); font-size:var(--small-text); text-transform: uppercase; letter-spacing: .8px; padding-top: 1px; }
.local-val { flex: 1; color: var(--text); word-break: break-all; }
.iface-row { padding: 8px 12px; border-bottom: 1px solid var(--border2); position: relative; }
.iface-row.health-fault { border-left: 2px solid var(--bad);  background: rgba(180,35,24,.08); }
.iface-row.health-warn  { border-left: 2px solid var(--warn); background: rgba(217,119,6,.08); }
.iface-row.health-ok    { border-left: 2px solid transparent; }
.iface-row.health-info  { border-left: 2px solid transparent; }
.iface-header { display: flex; align-items: center; gap: 4px; flex-wrap: wrap; margin-bottom: 2px; }
.iface-name { font-size:var(--small-text); font-weight: bold; min-width: 52px; }
.iface-state { font-size:var(--small-text); font-weight: bold; padding: 1px 4px; border-radius: 2px; }
.iface-state-up      { color: var(--good); }
.iface-state-down    { color: var(--bad); background: #ef444420; }
.iface-state-unknown { color: var(--muted); }
.iface-role { font-size:var(--small-text); padding: 2px 6px; border-radius: 999px; font-weight: 750; }
.role-mesh     { background:rgba(236,176,0,.10); color:var(--text); }
.role-ap       { background:#ecfdf3; color:#136c36; }
.role-gateway  { background:rgba(236,176,0,.14); color:var(--text); }
.role-bat      { background:rgba(236,176,0,.10); color:var(--text); }
.role-bridge   { background:rgba(236,176,0,.10); color:var(--text); }
.role-eud-bridge{ background:#ecfdf3; color:#136c36; }
.role-other    { background:var(--panel); color:var(--muted); }
.iface-detail  { font-size:var(--small-text); color: var(--muted); }
.iface-addrs   { font-size:var(--small-text); color: var(--info); overflow-wrap:anywhere; }
.iface-fault   { font-size:var(--small-text); color: var(--bad); margin-top: 2px; }
.iface-fault::before { content: '⚠ '; }
.iface-warn    { font-size:var(--small-text); color: var(--warn-text); margin-top: 2px; }
.iface-warn::before  { content: '⚠ '; }
.fault-count { display:inline-block; padding:1px 5px; border-radius:3px; font-size:var(--small-text);
               background:#ef444420; color:var(--bad); margin-left:6px; vertical-align:middle; }
.warn-count  { display:inline-block; padding:1px 5px; border-radius:3px; font-size:var(--small-text);
               background:#f9731620; color:var(--warn-text); margin-left:6px; vertical-align:middle; }
.peer-loading { padding: 16px; color: var(--muted); font-size:var(--small-text); text-align: center; letter-spacing: 1px; }
.eud-row { padding: 5px 12px; border-bottom: 1px solid var(--border2); font-size:var(--small-text); }
.eud-row:last-child { border-bottom: none; }
.eud-name { color: var(--text); }
.eud-ip   { color: var(--info); }
.eud-mac  { color: var(--muted); font-size:var(--small-text); }
.svc-grid { display: flex; flex-wrap: wrap; gap: 5px; padding: 7px 10px; }
.svc-pill { padding: 4px 8px; border-radius: 999px; font-size:var(--small-text); font-weight: 750; letter-spacing: 0; }
.svc-on  { background: rgba(22,163,74,.07); color: var(--text); border: 1px solid rgba(22,163,74,.28); }
.svc-off { background: var(--panel); color: var(--muted); border: 1px solid var(--border); }
.batt-bar-wrap { display:inline-block; width:36px; height:10px; background:var(--border2); border-radius:999px; overflow:hidden; vertical-align:middle; margin-left:4px; }
.batt-bar { height:100%; border-radius:2px; }
.gps-dot { display:inline-block; width:7px; height:7px; border-radius:50%; margin-right:4px; vertical-align:middle; }

/* ── Loading / Error ── */
#loading { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center; color: var(--muted); font-size: 13px; font-weight: 700; letter-spacing: 0; backdrop-filter: blur(2px); }

/* ── Responsive: narrow → stack ── */
@media (max-width: 768px) {
  :root { --small-text:14px; }
  body { font-size:16px; line-height:1.4; }
  #main { grid-template-columns: 1fr; gap: 10px; padding: 10px; }
  #topo-panel { order: 1; height: var(--topo-h, clamp(220px, 34svh, 360px)); min-height: 180px; }
  #drag-handle { order: 2; }
  #side-panel { order: 3; width: 100%; overflow: visible; }
  #header { grid-template-columns:1fr; grid-template-areas:"brand" "meta" "actions"; height: auto; min-height: 58px; padding: 8px 10px 10px; row-gap:6px; }
  .hdr-brand { padding-left:0; gap:6px; }
  .fer-lockup { min-width:0; width:auto; height:46px; padding-right:12px; }
  .manet-logo-img { height: 36px; }
  .hdr-logo { font-size:15px; min-height:38px; }
  #hdr-meta { padding-left:0; }
  #hdr-hostname { max-width: 42vw; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  #hdr-right { margin-left:0; display:grid; grid-template-columns:auto 1fr auto; gap:6px 8px; padding-left:0; }
  #perf-link { grid-column:1; grid-row:1; }
  #theme-toggle { grid-column:3; grid-row:1; }
  #hdr-nodes { grid-column:2; grid-row:1; }
  #hdr-gw-label { grid-column:1 / 3; grid-row:2; }
  #hdr-time { grid-column:3; grid-row:2; }
  #header .meta { font-size: var(--small-text); overflow-wrap:anywhere; }
  .theme-toggle { padding: 5px 8px; min-width: 66px; }
  button, summary { min-height:44px; font-size:14px; }
  .node-name, .inline-detail-title { font-size:16px; }
  .node-meta { font-size:14px; }
  .local-row { font-size:16px; }
  .local-label { flex-basis:92px; letter-spacing:0; }
  .local-val { min-width:0; word-break:normal; overflow-wrap:anywhere; }
  .eud-row button { padding:8px; border:1px solid var(--border); border-radius:8px; background:var(--surface); color:var(--text); }
}
#drag-handle {
  display: flex;
  align-items: center;
  justify-content: center;
  height: 44px;
  background: var(--surface);
  border: 1px solid var(--border2);
  border-radius: 999px;
  cursor: row-resize;
  flex-shrink: 0;
  touch-action: none;
  user-select: none;
  -webkit-user-select: none;
  margin: -2px auto 0;
  width: calc(100% - 24px);
}
#drag-handle::before {
  content: '';
  width: 36px;
  height: 4px;
  border-radius: 2px;
  background: var(--muted);
  opacity: 0.6;
}
@media (min-width: 769px) {
  #drag-handle { display:none; }
  #header { grid-template-areas:"brand actions" "meta meta"; }
  #hdr-right { justify-content:flex-end; }
}
/* A landscape phone has enough width for the map and node list together. */
@media (orientation:landscape) and (max-height:600px) {
  :root { --small-text:14px; }
  body { font-size:14px; line-height:1.4; }
  #header { grid-template-columns:auto 1fr; grid-template-areas:"brand actions" "meta meta"; padding:6px 10px; gap:4px 10px; }
  .hdr-brand, #hdr-meta, #hdr-right { padding-left:0; }
  .fer-lockup { min-width:0; width:auto; height:38px; padding-right:10px; }
  .manet-logo-img { height:30px; }
  .hdr-logo { font-size:15px; min-height:38px; }
  #hdr-right { display:flex; justify-content:flex-end; gap:6px; }
  #header #hdr-time { display:none; }
  #header .meta { font-size:var(--small-text); }
  button, summary { min-height:44px; font-size:14px; }
  #main { grid-template-columns:minmax(0,1fr) minmax(240px,.9fr); gap:10px; padding:10px; }
  #topo-panel { position:sticky; top:10px; height:clamp(180px,calc(100svh - 170px),340px); min-height:180px; }
  #side-panel { order:2; }
  #drag-handle { display:none; }
  .radio-form label { flex-basis:auto; }
  .radio-form input { min-height:44px; font-size:16px; max-width:300px; }
  .radio-form button { font-size:14px; }
  .node-name { font-size:16px; }
}
@media (prefers-reduced-motion: reduce) {
  html { scroll-behavior:auto; }
  *, *::before, *::after { transition:none!important; }
}
"""

# Shown only when the mesh runs OpenTAKServer. The help repeats the rules
# manet_tak_package.check_callsign applies.
ATAK_PACKAGE_FORM = """  <form id="atak-package-form" class="radio-form">
    <label for="atak-callsign">ATAK Callsign</label>
    <input id="atak-callsign" type="text" maxlength="24" autocomplete="off"
           autocapitalize="off" spellcheck="false" required
           pattern="[A-Za-z0-9][A-Za-z0-9_.\\-]{0,23}" aria-describedby="atak-package-help">
    <button id="atak-package-generate" class="perf-link-btn" type="submit">Generate ATAK package</button>
    <span id="atak-package-message" class="form-message" role="status" aria-live="polite"></span>
    <span id="atak-package-help" class="form-help">Up to 24 letters, digits, dots,
      dashes or underscores, starting with a letter or digit. Not
      "administrator". Make a separate package for each phone.</span>
  </form>
""" + tak_package.CERTIFICATE_HELP

# Raw HTML keeps JavaScript escapes intact; rendering replaces tokens.
# Polls skip hidden tabs and overlapping requests, abort at 45 s, and
# back off 5 s after HTTP 503. Peer details refresh when opened.

# Canvas coordinates include device pixel ratio, pan, and pinch zoom.
# Each topology refresh restarts a 4 s layout; later redraws follow UI events.
# Shared recovery code supplies the detail panel.
STATUS_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>MANET Node</title>
<style>__CSS__
#power-banner { padding:7px 14px; font-size:var(--small-text); font-weight:600; letter-spacing:.4px;
  text-align:center; border-bottom:1px solid rgba(0,0,0,.25); }
#power-banner.crit { background:#b42318; color:#fff; }
#power-banner.warn { background:var(--warn); color:#000; }
#status-message { padding:12px 14px; background:var(--panel); color:var(--warn-text); font-size:var(--small-text); border-bottom:1px solid var(--border); }
.radio-form {
  display:flex; flex-wrap:wrap; align-items:center; gap:8px 12px;
  padding:12px 14px; background:var(--surface);
  border-bottom:1px solid var(--border2);
}
/* One label width keeps the two rows' fields aligned. */
.radio-form label { font-weight:700; min-width:10em; }
.radio-form input {
  flex:1 1 160px; min-width:0; max-width:300px; padding:8px;
  border:1px solid var(--border); border-radius:6px;
  background:var(--panel); color:var(--text); font:inherit;
}
.radio-form button { padding:8px 16px; }
.radio-form :disabled { opacity:.6; cursor:wait; }
.form-help, .form-message { color:var(--muted); font-size:var(--small-text); }
.form-help { flex-basis:100%; }
.form-message[data-error="true"] { color:var(--bad); }
.mesh-certificate { padding:12px 14px; background:var(--surface); border-bottom:1px solid var(--border2); font-size:var(--small-text); }
.mesh-certificate a { display:inline-block; text-decoration:none; }
.mesh-certificate p { margin:8px 0; color:var(--muted); }
.mesh-certificate summary { padding:6px 0; cursor:pointer; }
.mesh-certificate details details { padding-left:14px; }
.mesh-certificate ol { margin:0 0 8px; padding-left:24px; line-height:1.5; }
@media (max-width:768px) {
  .radio-form { padding:12px; gap:8px; }
  .radio-form label { flex-basis:100%; }
  .radio-form input { min-height:44px; font-size:16px; max-width:none; flex:1 1 120px; }
  .radio-form button { min-height:44px; font-size:14px; }
  .form-help, .form-message { font-size:14px; line-height:1.4; }
  .mesh-certificate { padding:12px; font-size:14px; }
  .mesh-certificate a, .mesh-certificate summary { min-height:44px; font-size:14px; line-height:30px; }
}
@media (orientation:landscape) and (max-height:600px) {
  .radio-form label { flex-basis:auto; }
  .radio-form input { flex:1 1 120px; max-width:300px; }
}
</style>
</head>
<body>
<div id="app">
  <div id="header">
    <div class="hdr-brand">
      <div class="fer-lockup" title="FER" aria-label="FER">
        <img class="manet-logo-img" src="/assets/manet-logo-black?v=__LOGO_V__" data-light="/assets/manet-logo-black?v=__LOGO_V__" data-dark="/assets/manet-logo-white?v=__LOGO_V__" alt="MANET">
      </div>
      <div class="hdr-logo">MANET//<span>STAT</span></div>
    </div>
    <div id="hdr-meta">
      <div id="hdr-health" class="health-loading">
        <div id="hdr-health-dot"></div>
        <span id="hdr-health-label">-</span>
      </div>
      <div class="meta" id="hdr-hostname">-</div>
      <div class="meta" id="hdr-ip" style="padding-right:10px">-</div>
      <div class="meta" id="hdr-ssid">-</div>
      <div class="spacer"></div>
    </div>
    <div id="hdr-right">
      <button id="perf-link" class="perf-link-btn" type="button" data-action="manage">MANAGE</button>
      <div class="meta" id="hdr-nodes">-</div>
      <div class="meta" id="hdr-gw-label">-</div>
      <div class="meta" id="hdr-time" style="color:var(--muted);min-width:54px;text-align:right">-</div>
      <button id="theme-toggle" class="theme-toggle" type="button" data-action="theme">Dark</button>
    </div>
  </div>
  <div id="power-banner" style="display:none"></div>
  <div id="status-message" role="status" hidden></div>
  <form id="device-name-form" class="radio-form">
    <label for="device-name">Radio Device Name</label>
    <input id="device-name" type="text" maxlength="32" autocomplete="off"
           aria-describedby="device-name-help" disabled>
    <button id="device-name-save" class="perf-link-btn" type="submit"
            disabled>Save</button>
    <span id="device-name-message" class="form-message" role="status" aria-live="polite"></span>
    <span id="device-name-help" class="form-help">A name for this radio, shown to
      the whole mesh. No admin password needed. Leave blank and save to clear.</span>
  </form>
__ATAK_PACKAGE_FORM__  <div id="main">
    <div id="topo-panel">
      <canvas id="topo" role="img" aria-label="Mesh topology. Node details are available in the Mesh nodes list below."></canvas>
      <div id="loading">LOADING TOPOLOGY…</div>
    </div>
    <div id="drag-handle" role="separator" tabindex="0" aria-label="Topology height" aria-orientation="horizontal" aria-controls="topo-panel" aria-valuemin="180" aria-valuemax="640" aria-valuenow="280"></div>
    <div id="side-panel">
      <div class="section-hdr">MESH NODES <span id="node-count"></span></div>
      <div id="node-list"></div>
    </div>
  </div>
</div>
<script>
__RECOVERY_JS__
// Delegation survives replacement of the ATAK detail panels after polling.
function handleStatusClick(event) {
  const control = event.target.closest('[data-action]');
  if (!control || control.disabled) return;
  switch (control.dataset.action) {
    case 'manage': goPerfDashboard(); break;
    case 'theme': toggleTheme(); break;
    case 'atak-controller': setAtakController(control); break;
    case 'atak-release': releaseAtakPoint(control); break;
  }
}
document.addEventListener('click', handleStatusClick);
// ── Data & State ────────────────────────────────────────────────────────────
let DATA = null;
let SIM  = { nodes: [], links: [], running: false, raf: null };
let HOVER_NODE = null;
let drawQueued = false;
let EXPANDED_NODE_IDS = new Set();
let LOCAL_DETAIL_HTML = '<div class="peer-loading">Loading…</div>';
let PEER_DETAIL_CACHE = {};
let PEER_LOADING_IDS = new Set();
let localBusy = false, dataBusy = false;
let webRetryAt = 0;
let deviceNameDirty = false, deviceNameSaving = false, deviceNameRevision = 0;
const deviceNameForm = document.getElementById('device-name-form');
const deviceNameInput = document.getElementById('device-name');
const deviceNameSave = document.getElementById('device-name-save');
const deviceNameMessage = document.getElementById('device-name-message');
deviceNameInput.addEventListener('input', () => {
  deviceNameDirty = true;
  deviceNameMessage.textContent = '';
});
deviceNameForm.addEventListener('submit', saveDeviceName);

function updateDeviceNameForm() {
  const self = DATA && DATA.nodes.find(n => n.is_me);
  deviceNameInput.disabled = deviceNameSave.disabled = !self || deviceNameSaving;
  if (self && !deviceNameDirty && !deviceNameSaving) {
    deviceNameInput.value = self.device_name || '';
  }
}

async function saveDeviceName(event) {
  event.preventDefault();
  if (deviceNameSaving || deviceNameSave.disabled) return;
  deviceNameSaving = true;
  deviceNameRevision++;
  updateDeviceNameForm();
  deviceNameMessage.dataset.error = 'false';
  deviceNameMessage.textContent = 'Saving…';
  try {
    const response = await fetch('/api/device-name', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({device_name: deviceNameInput.value.trim()}),
      signal: AbortSignal.timeout(15000),
    });
    const result = await response.json();
    if (!response.ok || !result.ok) {
      throw new Error(result.error || 'Could not save. Please retry.');
    }
    const self = DATA.nodes.find(n => n.is_me);
    if (self) self.device_name = result.device_name;
    deviceNameDirty = false;
    deviceNameInput.value = result.device_name;
    renderNodeList(DATA.nodes);
    deviceNameMessage.textContent = result.device_name
      ? 'Saved for this radio.' : 'Radio Device Name cleared.';
  } catch (error) {
    deviceNameDirty = true;
    deviceNameMessage.dataset.error = 'true';
    deviceNameMessage.textContent = error.message;
  } finally {
    deviceNameSaving = false;
    deviceNameRevision++;
    updateDeviceNameForm();
  }
}

// Only a mesh with OpenTAKServer has this form.
const packageForm = document.getElementById('atak-package-form');
if (packageForm) packageForm.addEventListener('submit', generateAtakPackage);

async function generateAtakPackage(event) {
  event.preventDefault();
  const input = document.getElementById('atak-callsign');
  const button = document.getElementById('atak-package-generate');
  const message = document.getElementById('atak-package-message');
  if (button.disabled) return;
  input.disabled = button.disabled = true;
  message.dataset.error = 'false';
  message.textContent = 'Making the package…';
  try {
    const response = await fetch('/api/atak/package', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({callsign: input.value.trim()}),
      signal: AbortSignal.timeout(30000),
    });
    if (!response.ok) {
      let error = 'Could not make the package. Please retry.';
      try { error = (await response.json()).error || error; } catch (ignored) {}
      throw new Error(error);
    }
    const named = /filename="([^"]+)"/.exec(response.headers.get('Content-Disposition') || '');
    const link = document.createElement('a');
    link.href = URL.createObjectURL(await response.blob());
    link.download = named ? named[1] : 'ATAK.zip';
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(link.href), 60000);
    message.textContent = `Downloaded ${link.download}. Open it with ATAK, then delete it.`;
  } catch (error) {
    message.dataset.error = 'true';
    message.textContent = error.message;
  } finally {
    input.disabled = button.disabled = false;
  }
}

async function statusFetch(url) {
  if (performance.now() < webRetryAt) throw new Error('Radio busy; retrying shortly');
  const r = await fetch(url, {signal: AbortSignal.timeout(45000)});
  if (r.status === 503) {
    webRetryAt = performance.now() + 5000;
    throw new Error('Radio busy; retrying shortly');
  }
  return r;
}
const POLL_INTERVAL_MS = __REFRESH__;
const THEME_KEY = 'manetUiTheme';

function preferredTheme() {
  const params = new URLSearchParams(window.location.search);
  const forced = params.get('theme');
  if (forced === 'dark' || forced === 'light') {
    try { localStorage.setItem(THEME_KEY, forced); } catch(e) {}
    return forced;
  }
  try {
    const saved = localStorage.getItem(THEME_KEY);
    if (saved === 'dark' || saved === 'light') return saved;
  } catch(e) {}
  return window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}

function setTheme(theme) {
  document.documentElement.dataset.theme = theme;
  const btn = document.getElementById('theme-toggle');
  if (btn) btn.textContent = theme === 'dark' ? 'Light' : 'Dark';
  document.querySelectorAll('.manet-logo-img[data-light][data-dark], .logo[data-light][data-dark]').forEach(img => {
    img.src = theme === 'dark' ? img.dataset.dark : img.dataset.light;
  });
  if (window.MANET_CANVAS_READY && typeof scheduleDraw === 'function' && !SIM.running) scheduleDraw();
}

function toggleTheme() {
  const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
  try { localStorage.setItem(THEME_KEY, next); } catch(e) {}
  setTheme(next);
}

function isDarkTheme() {
  return document.documentElement.dataset.theme === 'dark';
}

function goPerfDashboard() {
  // Same origin, so this works with any hostname or address used by the EUD.
  // The password prompt lives on the other side.
  window.location.href = '/manage/?theme=' + encodeURIComponent(document.documentElement.dataset.theme || 'light');
}

setTheme(preferredTheme());

// ── Utilities ────────────────────────────────────────────────────────────────
// BATMAN_V's metric is throughput in Mbit/s, not a 0-255 link quality.
// HaLow tops out near 43 Mbit/s at 8 MHz, so "great" is set where a healthy
// HaLow link lands rather than where a 5 GHz link does.
const LINK_GREAT_MBPS = 30, LINK_OK_MBPS = 15, LINK_WARN_MBPS = 5;
// Full scale for the bar and the graph's spring lengths.
const LINK_FULL_SCALE_MBPS = 50;

function linkClass(mbps) {
  if (mbps == null) return 'badge-link-none';
  if (mbps >= LINK_GREAT_MBPS) return 'badge-link-great';
  if (mbps >= LINK_OK_MBPS)    return 'badge-link-ok';
  if (mbps >= LINK_WARN_MBPS)  return 'badge-link-warn';
  return 'badge-link-bad';
}
function linkColor(mbps) {
  if (mbps == null) return '#9aa4b2';
  if (mbps >= LINK_GREAT_MBPS) return '#22c55e';
  if (mbps >= LINK_OK_MBPS)    return '#eab308';
  if (mbps >= LINK_WARN_MBPS)  return '#f97316';
  return '#ef4444';
}
function fmtMbps(mbps) {
  if (mbps == null) return '?';
  return mbps >= 10 ? Math.round(mbps).toString() : mbps.toFixed(1);
}
function linkLabel(mbps) {
  if (mbps == null) return '?';
  return `${fmtMbps(mbps)} Mbps`;
}
function linkPct(mbps) {
  if (mbps == null) return 0;
  return Math.round(Math.min(mbps / LINK_FULL_SCALE_MBPS, 1) * 100);
}
function fmtAge(ts) {
  const secs = (DATA ? DATA.timestamp : Math.floor(Date.now() / 1000)) - parseInt(ts || 0);
  if (secs < 60)   return `${secs}s ago`;
  if (secs < 3600) return `${Math.floor(secs/60)}m ago`;
  if (secs < 86400) return `${Math.floor(secs/3600)}h ago`;
  return `${Math.floor(secs/86400)}d ago`;
}
function themeColor(light, dark) {
  return isDarkTheme() ? dark : light;
}
function topoFont(weight, size) {
  return `${weight} ${size}px Roobert, Arial, sans-serif`;
}
function ts(epoch) {
  const d = new Date(epoch * 1000);
  return d.toLocaleTimeString('en-US', {hour:'2-digit', minute:'2-digit', second:'2-digit', hour12:false});
}

function getLocalNodeId() {
  return DATA && DATA.nodes ? ((DATA.nodes.find(n => n.is_me) || {}).id || '') : '';
}

// ── Node List ────────────────────────────────────────────────────────────────
function renderNodeList(nodes) {
  const el = document.getElementById('node-list');
  // Polling replaces the rows; keep keyboard focus on the same disclosure.
  const focused = document.activeElement;
  const focusedId = focused && focused.matches('.node-summary')
    ? focused.closest('.node-row').dataset.id : null;
  document.getElementById('node-count').textContent = `(${nodes.length})`;
  el.innerHTML = nodes.map(n => {
    const cls = [
      'node-row',
      EXPANDED_NODE_IDS.has(n.id) ? 'peer-selected' : '',
      n.is_me  ? 'is-me' : '',
      n.is_gateway ? 'is-gw' : ''
    ].filter(Boolean).join(' ');

    const badges = [];
    if (n.is_gateway)  badges.push(`<span class="badge badge-gw">${n.is_selected_gw ? '★ GW' : 'GW'}</span>`);
    if (n.is_direct && !n.is_me) badges.push(`<span class="badge badge-direct">DIRECT</span>`);
    if (n.best_link && n.best_link.iface && !n.is_me) {
      const linkRate = linkLabel(n.best_link.mbps);
      badges.push(`<span class="badge badge-bestlink" title="BATMAN selected route via ${esc(n.best_link.nexthop || 'unknown')}">BEST ${esc(n.best_link.iface)} ${linkRate}</span>`);
    }
    if (n.mumble)      badges.push(`<span class="badge badge-svc">MUMBLE</span>`);
    if (n.mediamtx)    badges.push(`<span class="badge badge-svc">MTX</span>`);
    if (n.ntp)         badges.push(`<span class="badge badge-svc">NTP</span>`);
    if (n.limp)        badges.push(`<span class="badge badge-link-bad">LIMP</span>`);

    const thisNodeLabel = n.is_me
      ? `<span class="self-node-badge">THIS NODE</span>`
      : '';
    const nodeStale = !n.is_me && n.state !== 'ACTIVE';
    const rateBadge = (n.is_me || nodeStale) ? '' : `<span class="badge ${linkClass(n.mbps)}">${linkLabel(n.mbps)}</span>`;
    const bar = nodeStale ? '' : `<span class="link-bar-wrap"><span class="link-bar" style="width:${linkPct(n.mbps)}%;background:${linkColor(n.mbps)}"></span></span>`;
    const meta = (!nodeStale && n.uptime) ? `<span style="color:var(--muted)">up ${esc(n.uptime)}</span>` : '';
    const cpu  = (!nodeStale && n.cpu)    ? `<span style="color:var(--muted)">CPU ${esc(n.cpu)}</span>` : '';
    let battMeta = '';
    if (!nodeStale && n.battery != null) {
      const pct = n.battery.percentage;
      const col = battColor(pct);
      const icon = (n.battery.charging === true) ? '⚡' : (pct <= 15 ? '⚠' : '');
      battMeta = `<span style="color:${col};font-size:var(--small-text)">${icon}${esc(pct)}%</span>`;
    }
    const offlineBadge = nodeStale ? `<span class="badge badge-link-bad" style="opacity:.7">OFFLINE</span><span style="color:var(--muted);font-size:var(--small-text)">last seen ${fmtAge(n.last_seen)}</span>` : '';

    const expanded = EXPANDED_NODE_IDS.has(n.id);
      const detailBody = n.is_me
        ? LOCAL_DETAIL_HTML
        : (PEER_LOADING_IDS.has(n.id)
            ? '<div class="peer-loading">FETCHING…</div>'
          : (PEER_DETAIL_CACHE[n.id] || '<div class="peer-loading" style="color:var(--muted)">No details loaded</div>'));
    const detail = expanded ? `<div class="node-inline-detail">
      <div class="inline-detail-head">
        <span class="inline-detail-title">${esc(n.hostname)}${esc(n.ip ? '  ' + n.ip : '')}</span>
        ${n.is_me ? '<span class="self-node-badge">THIS NODE</span>' : ''}
      </div>
      <div class="inline-detail-body">${detailBody}</div>
    </div>` : '';

    return `<div class="${cls}" data-id="${esc(n.id)}">
      <button type="button" class="node-summary" aria-expanded="${expanded}">
        <span class="node-name" style="${nodeStale ? 'color:var(--muted)' : ''}">${esc(n.hostname)}${thisNodeLabel}${n.state==='SHUTTING_DOWN'?'<span style="color:var(--bad);font-size:var(--small-text);margin-left:4px">OFFLINE</span>':''}</span>
        ${n.device_name ? `<span class="node-ip">Radio Device Name: ${esc(n.device_name)}
          </span>` : ''}
        <span class="node-ip">${esc(n.ip||'-')} &nbsp; <span style="color:var(--muted)">${esc(n.mac)}</span></span>
        <span class="node-meta">${nodeStale ? offlineBadge : rateBadge+badges.join('')+meta+cpu+battMeta}</span>
        ${bar}
      </button>
      ${detail}
    </div>`;
  }).join('');
  if (focusedId) {
    const replacement = el.querySelector(`.node-row[data-id="${CSS.escape(focusedId)}"] .node-summary`);
    if (replacement) replacement.focus({preventScroll:true});
  }
}

function tickLocalTime() {
  const el = document.getElementById('hdr-time');
  if (el) el.textContent = new Date().toLocaleTimeString('en-US', {hour:'2-digit', minute:'2-digit', second:'2-digit', hour12:false});
}
setInterval(tickLocalTime, 1000);
tickLocalTime();

function updateHeader(d) {
  document.getElementById('hdr-hostname').textContent = d.my_hostname || '-';
  document.getElementById('hdr-ip').textContent       = d.my_ip      || '-';
  document.getElementById('hdr-ssid').textContent     = d.mesh_ssid  ? `▶ ${d.mesh_ssid}` : '';
  document.getElementById('hdr-nodes').textContent    = `${d.nodes.length} node${d.nodes.length!==1?'s':''}`;
  // hdr-time is kept live by tickLocalTime(), no need to override here

  // Gateway label: show selected gateway hostname if known, else count, else "No GW"
  const gwEl = document.getElementById('hdr-gw-label');
  if (d.gateway_count === 0) {
    gwEl.textContent  = 'No GW';
    gwEl.className    = 'meta gw-none';
  } else {
    // Find selected gateway node by MAC
    const selMac = (d.selected_gw || '').toLowerCase();
    // Match by any MAC, then fall back to any node flagged is_gateway
    const gwNode = selMac
      ? d.nodes.find(n => {
          if (n.mac && n.mac.toLowerCase() === selMac) return true;
          return (n.all_macs || []).some(m => m.toLowerCase() === selMac);
        }) || d.nodes.find(n => n.is_gateway)
      : d.nodes.find(n => n.is_gateway);
    const gwName = gwNode ? gwNode.hostname : `${d.gateway_count} GW`;
    gwEl.textContent = `via ${gwName}`;
    gwEl.className   = 'meta gw-ok';
  }
}

// A sagging supply is the most misleading fault on these boards: it surfaces
// as radios that will not associate or a card that stops answering, and people
// go driver hunting. The SoC knows, so say it across the top of the page
// rather than in a row nobody scrolls to.
function updatePowerBanner(localData) {
  const el = document.getElementById('power-banner');
  if (!el) return;
  const p = localData && localData.power;
  if (!p || !p.available || p.state === 'ok' || p.state === 'notice') {
    el.style.display = 'none';
    return;
  }
  const crit = p.state === 'critical';
  el.className = crit ? 'crit' : 'warn';
  el.textContent = crit
    ? `\u26a0 UNDER-VOLTAGE NOW - this board is not getting enough power (${p.raw}). Radio faults are expected; check the PSU and cable.`
    : `\u26a0 Power problem recorded since boot (${p.raw}) - ${p.undervoltage_ever ? 'under-voltage' : 'throttling'} has occurred. Suspect the PSU before the radios.`;
  el.style.display = 'block';
}

function updateHealthPill(localData) {
  const hdr    = document.getElementById('hdr-health');
  const dot    = document.getElementById('hdr-health-dot');
  const label  = document.getElementById('hdr-health-label');
  if (!localData || !localData.interfaces) return;

  const faults = localData.interfaces.filter(i => i.health === 'fault');
  const warns  = localData.interfaces.filter(i => i.health === 'warn');

  let cls, dotColor, text;
  if (faults.length > 0) {
    cls = 'health-fault';
    dotColor = 'var(--bad)';
    text = faults.length === 1
      ? `⚠ ${faults[0].name} FAULT`
      : `⚠ ${faults.length} FAULTS`;
  } else if (warns.length > 0) {
    cls = 'health-warn';
    dotColor = 'var(--warn)';
    text = warns.length === 1
      ? `⚠ ${warns[0].name} WARN`
      : `⚠ ${warns.length} WARNS`;
  } else {
    cls = 'health-ok';
    dotColor = 'var(--good)';
    text = 'ALL OK';
  }

  // Apply to pill container
  hdr.className      = cls;
  dot.style.background = dotColor;
  dot.style.color      = dotColor;
  label.textContent  = text;
  label.style.color  = cls === 'health-warn' ? 'var(--warn-text)' : dotColor;
}

// ── Topology Simulation ───────────────────────────────────────────────────────
const canvas = document.getElementById('topo');
const ctx    = canvas.getContext('2d');
window.MANET_CANVAS_READY = true;

function initSim(nodes, edges) {
  const W = canvas.offsetWidth, H = canvas.offsetHeight;
  const cx = W / 2, cy = H / 2;

  // Build node id -> sim node index for quick lookup
  const idIndex = {};
  SIM.nodes = nodes.map((n, i) => {
    let x, y;
    if (n.is_me) {
      x = cx; y = cy;
    } else {
      const angle = (i / (nodes.length - 1 || 1)) * Math.PI * 2;
      const r = Math.min(W, H) * 0.28;
      x = cx + Math.cos(angle) * r + (Math.random() - .5) * 40;
      y = cy + Math.sin(angle) * r + (Math.random() - .5) * 40;
    }
    idIndex[n.id] = i;
    return { ...n, x, y, vx: 0, vy: 0, r: n.is_me ? 14 : 10 };
  });

  // Build simulation links from server-computed edges
  SIM.links = [];
  (edges || []).forEach(edge => {
    const srcNode = SIM.nodes[idIndex[edge.source]];
    const dstNode = SIM.nodes[idIndex[edge.target]];
    if (!srcNode || !dstNode) return;
    SIM.links.push({
      source:   srcNode,
      target:   dstNode,
      type:     edge.type,    // 'direct' | 'multihop' | 'inferred' | 'unknown'
      via:      edge.via,     // node id of hop, or null
      mbps:     edge.mbps,
    });
  });
}

function simStep() {
  const W = canvas.offsetWidth, H = canvas.offsetHeight;
  const cx = W / 2, cy = H / 2;
  const nodes = SIM.nodes;
  const n_count = nodes.length || 1;

  // Max link length: scale with canvas but cap so nodes never reach edge.
  // Use a fraction of the smaller dimension so the graph stays readable.
  const maxLink = Math.min(W, H) * 0.30;

  // Repulsion: scale down with more nodes to avoid explosion on large meshes,
  // but also don't let 2-node setups push each other to opposite corners.
  const repulseK = Math.min(W, H) * 0.18 / Math.sqrt(n_count);

  // Clear forces
  nodes.forEach(n => { n.fx = 0; n.fy = 0; });

  // Repulsion
  for (let i = 0; i < nodes.length; i++) {
    for (let j = i + 1; j < nodes.length; j++) {
      const a = nodes[i], b = nodes[j];
      const dx = b.x - a.x, dy = b.y - a.y;
      const dist = Math.max(Math.sqrt(dx*dx + dy*dy), 0.1);
      const repel = (repulseK * repulseK) / dist;
      const fx = (dx / dist) * repel;
      const fy = (dy / dist) * repel;
      a.fx -= fx; a.fy -= fy;
      b.fx += fx; b.fy += fy;
    }
  }

  // Spring attraction along links
  SIM.links.forEach(link => {
    const a = link.source, b = link.target;
    const dx = b.x - a.x, dy = b.y - a.y;
    const dist = Math.max(Math.sqrt(dx*dx + dy*dy), 0.1);
    const mbps = link.mbps != null ? link.mbps : LINK_OK_MBPS;
    // Rest length: great link = shorter, poor link = longer, capped at maxLink
    const slack = 1 - Math.min(mbps / LINK_FULL_SCALE_MBPS, 1);
    const restLen = Math.min(60 + slack * maxLink * 0.85, maxLink);
    const spring  = (dist - restLen) * 0.05;
    const fx = (dx / dist) * spring;
    const fy = (dy / dist) * spring;
    a.fx += fx; a.fy += fy;
    b.fx -= fx; b.fy -= fy;
  });

  // Center gravity: stronger pull keeps everything near center
  nodes.forEach(n => {
    n.fx += (cx - n.x) * 0.03;
    n.fy += (cy - n.y) * 0.03;
  });

  // Self node pinned firmly to center
  nodes.forEach(n => {
    if (n.is_me) {
      n.fx += (cx - n.x) * 0.6;
      n.fy += (cy - n.y) * 0.6;
    }
  });

  // Integrate with damping
  const damp = 0.78;
  // Keep nodes inside an inset margin so labels are always visible
  const margin = 28;
  nodes.forEach(n => {
    n.vx = (n.vx + n.fx) * damp;
    n.vy = (n.vy + n.fy) * damp;
    n.x  = Math.max(margin, Math.min(W - margin, n.x + n.vx));
    n.y  = Math.max(margin, Math.min(H - margin, n.y + n.vy));
  });
}

const view = { x: 0, y: 0, scale: 1 };

function drawTopo() {
  drawQueued = false;
  const dpr = window.devicePixelRatio || 1;
  const W = canvas.offsetWidth, H = canvas.offsetHeight;
  canvas.width  = W * dpr;
  canvas.height = H * dpr;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.translate(view.x, view.y);
  ctx.scale(view.scale, view.scale);

  ctx.clearRect(-view.x / view.scale, -view.y / view.scale, W / view.scale, H / view.scale);

  if (SIM.nodes.length === 0) return;

  // Subtle guide dots
  ctx.fillStyle = themeColor('#d6d2cb55', '#34313b66');
  for (let gx = 28; gx < W; gx += 38)
    for (let gy = 28; gy < H; gy += 38)
      ctx.fillRect(gx, gy, 1, 1);

  // Links
  // Draw inferred/multihop edges first (behind direct edges)
  const drawOrder = ['unknown', 'multihop', 'inferred', 'direct'];
  const sorted_links = [...SIM.links].sort(
    (a, b) => drawOrder.indexOf(a.type) - drawOrder.indexOf(b.type)
  );

  sorted_links.forEach(link => {
    const a = link.source, b = link.target;
    const mbps = link.mbps;
    const col = linkColor(mbps);
    const isDirect   = link.type === 'direct';
    const isInferred = link.type === 'inferred';
    const isUnknown  = link.type === 'unknown';

    ctx.beginPath();
    ctx.moveTo(a.x, a.y);
    ctx.lineTo(b.x, b.y);

    if (isDirect) {
      ctx.strokeStyle = col + 'dd';
      ctx.lineWidth   = 2;
      ctx.setLineDash([]);
    } else if (isInferred) {
      // Inferred peer-to-peer edges (not involving self)
      ctx.strokeStyle = col + '55';
      ctx.lineWidth   = 1;
      ctx.setLineDash([3, 5]);
    } else if (isUnknown) {
      ctx.strokeStyle = col + '33';
      ctx.lineWidth   = 0.8;
      ctx.setLineDash([2, 6]);
    } else {
      // multihop: self -> distant node, routed via intermediate
      ctx.strokeStyle = col + '66';
      ctx.lineWidth   = 1.2;
      ctx.setLineDash([5, 4]);
    }
    ctx.stroke();
    ctx.setLineDash([]);

    // Throughput label at midpoint for direct and multihop lines involving self
    const mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2;
    if (mbps != null && (isDirect || link.type === 'multihop')) {
      ctx.fillStyle = col + 'cc';
      ctx.font = topoFont('700', 9);
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      // Small white backing for readability
      ctx.fillStyle = themeColor('#ffffffe8', '#121118e8');
      ctx.fillRect(mx - 12, my - 7, 24, 13);
      ctx.fillStyle = col + 'dd';
      ctx.fillText(fmtMbps(mbps), mx, my);
      ctx.textBaseline = 'alphabetic';
    }

    // Hop arrow for multihop: small arrow at midpoint pointing toward target
    if (link.type === 'multihop') {
      const angle = Math.atan2(b.y - a.y, b.x - a.x);
      const arrowX = a.x + (b.x - a.x) * 0.65;
      const arrowY = a.y + (b.y - a.y) * 0.65;
      const arrowLen = 7, arrowW = 3;
      ctx.beginPath();
      ctx.moveTo(arrowX, arrowY);
      ctx.lineTo(
        arrowX - arrowLen * Math.cos(angle - 0.4),
        arrowY - arrowLen * Math.sin(angle - 0.4)
      );
      ctx.moveTo(arrowX, arrowY);
      ctx.lineTo(
        arrowX - arrowLen * Math.cos(angle + 0.4),
        arrowY - arrowLen * Math.sin(angle + 0.4)
      );
      ctx.strokeStyle = col + '99';
      ctx.lineWidth = 1.2;
      ctx.setLineDash([]);
      ctx.stroke();
    }
  });

  // Nodes
  SIM.nodes.forEach(n => {
    const isHover = HOVER_NODE && HOVER_NODE.id === n.id;
    const isSelected = EXPANDED_NODE_IDS.has(n.id);
    const nodeStaleCanvas = !n.is_me && n.state !== 'ACTIVE';
    const col = n.is_me ? '#ecb000' : (nodeStaleCanvas ? '#6b7280' : (n.is_gateway ? '#ecb000' : linkColor(n.mbps)));
    const r = n.r + (isHover ? 3 : (isSelected ? 2 : 0));

    // Soft focus halo for selected node
    const glowR = isSelected ? r * 4.5 : r * 3;
    const grd = ctx.createRadialGradient(n.x, n.y, 0, n.x, n.y, glowR);
    grd.addColorStop(0, isSelected ? col + '70' : col + '30');
    grd.addColorStop(0.4, isSelected ? col + '40' : col + '10');
    grd.addColorStop(1, col + '00');
    ctx.beginPath();
    ctx.arc(n.x, n.y, glowR, 0, Math.PI * 2);
    ctx.fillStyle = grd;
    ctx.fill();

    // Circle
    ctx.beginPath();
    ctx.arc(n.x, n.y, r, 0, Math.PI * 2);
    ctx.fillStyle = isSelected ? col + '18' : themeColor('#ffffff', '#121118');
    ctx.fill();
    ctx.strokeStyle = isSelected ? col : col;
    ctx.lineWidth = isSelected ? 2.5 : (n.is_me ? 2.5 : (isHover ? 2 : 1.5));
    ctx.stroke();

    // Icon inside node: gateway star takes priority, THIS NODE gets dot overlay
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    if (n.is_gateway) {
      ctx.fillStyle = n.is_selected_gw ? '#ecb000' : '#ecb00080';
      ctx.font = topoFont('700', Math.round(r * 0.9));
      ctx.fillText('★', n.x, n.y);
    } else if (n.is_me) {
      ctx.fillStyle = '#ecb000';
      ctx.font = topoFont('700', Math.round(r));
      ctx.fillText('◉', n.x, n.y);
    }
    // THIS NODE: small filled dot in top-right corner of circle
    if (n.is_me) {
      ctx.beginPath();
      ctx.arc(n.x + r * 0.65, n.y - r * 0.65, 3.5, 0, Math.PI * 2);
      ctx.fillStyle = '#ecb000';
      ctx.fill();
      ctx.strokeStyle = themeColor('#ffffff', '#02000d');
      ctx.lineWidth = 1;
      ctx.stroke();
    }
    ctx.textBaseline = 'alphabetic';

    // Label
    ctx.fillStyle = isHover || isSelected ? themeColor('#02000d', '#f8f6ef') : themeColor('#4a4752', '#cfc9d8');
    ctx.font = topoFont(isHover || isSelected ? '700' : '600', 11);
    ctx.textAlign = 'center';
    ctx.fillText(n.hostname, n.x, n.y + r + 12);
  });
}

function scheduleDraw() {
  if (drawQueued) return;
  drawQueued = true;
  requestAnimationFrame(() => {
    if (!window.MANET_CANVAS_READY) {
      drawQueued = false;
      return;
    }
    drawTopo();
  });
}

function animate() {
  if (!SIM.running) return;
  simStep();
  drawTopo();
  SIM.raf = requestAnimationFrame(animate);
}

function startSim(data) {
  if (SIM.raf) cancelAnimationFrame(SIM.raf);
  SIM.running = true;
  initSim(data.nodes, data.edges || []);
  animate();
  // Slow down after 4s
  setTimeout(() => { SIM.running = false; }, 4000);
}

// Convert screen coords to canvas/simulation coords
function screenToSim(sx, sy) {
  return { x: (sx - view.x) / view.scale, y: (sy - view.y) / view.scale };
}

canvas.addEventListener('mousemove', e => {
  const rect = canvas.getBoundingClientRect();
  const { x: mx, y: my } = screenToSim(e.clientX - rect.left, e.clientY - rect.top);
  HOVER_NODE = SIM.nodes.find(n => {
    const dx = n.x - mx, dy = n.y - my;
    return Math.sqrt(dx*dx + dy*dy) < n.r + 8;
  }) || null;
  canvas.style.cursor = HOVER_NODE ? 'pointer' : 'default';
  if (!SIM.running) scheduleDraw();
});

canvas.addEventListener('mouseleave', () => {
  HOVER_NODE = null;
  if (!SIM.running) scheduleDraw();
});

canvas.addEventListener('click', e => {
  const rect = canvas.getBoundingClientRect();
  const { x: mx, y: my } = screenToSim(e.clientX - rect.left, e.clientY - rect.top);
  const hit = SIM.nodes.find(n => {
    const dx = n.x - mx, dy = n.y - my;
    return Math.sqrt(dx*dx + dy*dy) < n.r + 10;
  });
  if (!hit) return;
  const node = DATA && DATA.nodes.find(n => n.id === hit.id);
  if (!node) return;
  if (EXPANDED_NODE_IDS.has(node.id)) { collapseNodeDetail(node.id); return; }
  if (node.is_me) { showLocalInDrawer(); return; }
  openPeerDrawer(node);
});

// ── Touch: two-finger pinch only (single finger always scrolls page) ────────
let pinchDist0 = 0, pinchScale0 = 1, pinchCX = 0, pinchCY = 0;

function getTouchDist(touches) {
  const dx = touches[0].clientX - touches[1].clientX;
  const dy = touches[0].clientY - touches[1].clientY;
  return Math.sqrt(dx*dx + dy*dy);
}
function getTouchCenter(touches, rect) {
  return {
    x: (touches[0].clientX + touches[1].clientX) / 2 - rect.left,
    y: (touches[0].clientY + touches[1].clientY) / 2 - rect.top,
  };
}

canvas.addEventListener('touchstart', e => {
  const rect = canvas.getBoundingClientRect();
  if (e.touches.length === 2) {
    pinchDist0  = getTouchDist(e.touches);
    pinchScale0 = view.scale;
    const c = getTouchCenter(e.touches, rect);
    pinchCX = c.x; pinchCY = c.y;
    e.preventDefault();
  }
}, { passive: false });

canvas.addEventListener('touchmove', e => {
  const rect = canvas.getBoundingClientRect();
  if (e.touches.length === 2) {
    // Pinch zoom
    const dist   = getTouchDist(e.touches);
    const newScale = Math.min(Math.max(pinchScale0 * (dist / pinchDist0), 0.3), 5);
    // Zoom around pinch center
    view.x = pinchCX - (pinchCX - view.x) * (newScale / view.scale);
    view.y = pinchCY - (pinchCY - view.y) * (newScale / view.scale);
    view.scale = newScale;
    if (!SIM.running) scheduleDraw();
    e.preventDefault();
  }
}, { passive: false });

canvas.addEventListener('touchend', e => {
  if (e.touches.length < 2) pinchDist0 = 0;
});

// ── Panel drag-to-resize (mobile) ────────────────────────────────────────────
(function () {
  const handle = document.getElementById('drag-handle');
  const panel = document.getElementById('topo-panel');
  let dragging = false, startY = 0, startH = 0;

  function resize(height) {
    const next = Math.min(Math.max(height, 180), 640);
    document.documentElement.style.setProperty('--topo-h', next + 'px');
    handle.setAttribute('aria-valuenow', String(Math.round(next)));
    if (!SIM.running) scheduleDraw();
  }

  function onStart(y) {
    dragging = true;
    startY   = y;
    startH   = panel.getBoundingClientRect().height;
    document.body.style.userSelect = 'none';
  }
  function onMove(y) {
    if (!dragging) return;
    resize(startH + (y - startY));
  }
  function onEnd() {
    dragging = false;
    document.body.style.userSelect = '';
  }

  handle.addEventListener('touchstart', e => { onStart(e.touches[0].clientY); e.preventDefault(); }, { passive: false });
  handle.addEventListener('touchmove',  e => { onMove(e.touches[0].clientY);  e.preventDefault(); }, { passive: false });
  handle.addEventListener('touchend',   onEnd);
  handle.addEventListener('touchcancel', onEnd);
  handle.addEventListener('mousedown',  e => onStart(e.clientY));
  window.addEventListener('mousemove',  e => onMove(e.clientY));
  window.addEventListener('mouseup',    onEnd);
  handle.addEventListener('keydown', e => {
    const height = panel.getBoundingClientRect().height;
    const next = {ArrowUp:height - 40, ArrowDown:height + 40, Home:180, End:640}[e.key];
    if (next === undefined) return;
    e.preventDefault();
    resize(next);
  });
  function syncHeight() {
    handle.setAttribute('aria-valuenow', String(Math.round(panel.getBoundingClientRect().height)));
  }
  window.addEventListener('resize', syncHeight);
  syncHeight();
})();

// ── Resize ────────────────────────────────────────────────────────────────────
window.addEventListener('resize', () => {
  if (!SIM.running) scheduleDraw();
});

function battColor(pct) {
  if (pct >= 60) return 'var(--good)';
  if (pct >= 30) return 'var(--warn-text)';
  return 'var(--bad)';
}

async function setAtakController(button) {
  button.disabled = true;
  const result = document.getElementById('atak-choice-result');
  try {
    const response = await fetch('/api/atak/controller', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({uid: button.dataset.atakUid})
    });
    const data = await response.json();
    result.textContent = response.ok ? 'Choice sent. The phone list will update shortly.' : data.error;
  } catch (error) {
    result.textContent = 'Unable to send choice. Check the connection and try again.';
  } finally {
    button.disabled = false;
  }
}
async function releaseAtakPoint(button) {
  button.disabled = true;
  const result = document.getElementById('atak-choice-result');
  try {
    const response = await fetch('/api/atak/release', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({uid: button.dataset.atakUid, manual_id: button.dataset.manualId})
    });
    const data = await response.json();
    result.textContent = response.ok ? 'Release requested. The position will update shortly.' : data.error;
  } catch (error) {
    result.textContent = 'Unable to release the point. Check the connection and try again.';
  } finally {
    button.disabled = false;
  }
}

// This radio's own ATAK phones. Local panel only: the button posts to this radio.
function atakPanel(atak) {
  if (!atak || !atak.enabled) return '';
  let html = '';
  html += '<div class="section-hdr" style="font-size:var(--small-text);position:static">ATAK PHONES</div>';
  const peers = atak.phones || [];
  html += '<div style="padding:5px 10px;font-size:var(--small-text)">Radio with GPS: turn Android location off and enable ATAK external GPS on UDP 4349. Radio without GPS: keep Android location on. Leave Default Mesh SA on.</div>';
  if (atak.position) {
    const p = atak.position;
    html += `<div class="eud-row">Position: ${esc(p.lat)}, ${esc(p.lon)} · ${esc(p.source)}</div>`;
    if (atak.manual) html += `<div class="eud-row"><button type="button" data-atak-uid="${esc(atak.manual.uid)}" data-manual-id="${esc(atak.manual.id)}" data-action="atak-release">Use phone GPS again</button><br>Available from the controlling phone.</div>`;
  } else html += '<div class="eud-row">Position: unavailable</div>';
  peers.forEach(p => {
    html += `<div class="eud-row"><span>${esc(p.callsign)}</span> · ${p.port === 'wired' ? 'Wired' : 'Wi-Fi'}`;
    if (p.controller) html += ' · <strong>Controls location</strong>';
    else html += `<br><button type="button" data-atak-uid="${esc(p.uid)}" data-action="atak-controller">Set location from this phone</button>`;
    if (p.tak_server) html += ' · TAK server';
    if (p.gps_disagreement_m != null) html += `<br>radio and phone GPS disagree by ${esc(p.gps_disagreement_m)} m`;
    html += '</div>';
  });
  if (!peers.length) html += '<div class="eud-row">No ATAK phones present.</div>';
  html += '<div id="atak-choice-result" class="eud-row" role="status"></div>';
  return html;
}

function renderLocalPanel(d) {
  // ── Identity rows ──
  let html = '<details><summary style="padding:10px;cursor:pointer">Mesh recovery</summary>' + recoveryPanel(d.recovery) + '</details>';

  // Battery
  let battHtml = '-';
  if (d.battery != null) {
    const b   = d.battery;
    const pct = b.percentage;
    const col = battColor(pct);
    let extra = '';
    if (b.voltage_v != null) {
      const v   = b.voltage_v.toFixed(3);
      const mA  = b.current_ma != null ? b.current_ma : null;
      const mW  = b.power_w  != null ? b.power_w  : null;
      const st  = b.status || '';
      const stIcon = st === 'charging' ? ' ⚡' : st === 'full' ? ' ✓' : '';
      const mAstr  = mA != null ? ` &nbsp;${mA > 0 ? '+' : ''}${esc(mA)}mA` : '';
      const mWstr  = mW != null ? ` &nbsp;${esc(mW)}W` : '';
      extra = `<span style="font-size:var(--small-text);color:var(--muted)"> ${v}V${mAstr}${mWstr}${stIcon}</span>`;
    }
    battHtml = `${esc(pct)}%<span class="batt-bar-wrap"><span class="batt-bar" style="width:${Math.max(0, Math.min(100, Number(pct) || 0))}%;background:${col}"></span></span>${extra}`;
  }

  // GPS
  let gpsHtml;
  if (d.gps && d.gps.available) {
    gpsHtml = `<span class="gps-dot" style="background:var(--good)"></span>${esc(d.gps.lat)}, ${esc(d.gps.lon)}` +
              (d.gps.alt ? ` &nbsp;${esc(d.gps.alt)}m` : '');
  } else {
    gpsHtml = `<span class="gps-dot" style="background:var(--muted)"></span><span style="color:var(--muted)">No fix</span>`;
  }

  const rows = [
    ['Hostname', esc(d.hostname || '-')],
    ['Mesh IP',  esc(d.ip       || '-')],
    ['Uptime',   esc(d.uptime   || '-')],
    ['Version',  esc(d.version  || '-')],
    ['Battery',  battHtml],
    ['GPS',      gpsHtml],
    ['EUD Mode', esc(d.eud_mode || '-')],
  ];
  if (d.power && d.power.available) {
    const ps = d.power.state;
    const col = ps === 'critical' ? 'var(--bad)' : ps === 'ok' ? 'var(--good)' : 'var(--warn)';
    const txt = ps === 'critical' ? 'UNDER-VOLTAGE NOW'
              : ps === 'warning'  ? (d.power.undervoltage_ever ? 'under-voltage since boot' : 'throttled since boot')
              : ps === 'notice'   ? 'throttling since boot'
              : 'OK';
    rows.push(['Power', `<span class="gps-dot" style="background:${col}"></span>${txt}` +
      (ps === 'ok' ? '' : ` <span style="font-size:var(--small-text);color:var(--muted)">${esc(d.power.raw)}</span>`)]);
  }
  if (d.eud_mode !== 'wired' && d.ap_ssid) {
    rows.push(['AP SSID', esc(d.ap_ssid)]);
  }

  html += rows.map(([label, val]) =>
    `<div class="local-row"><span class="local-label">${esc(label)}</span><span class="local-val">${val}</span></div>`
  ).join('');

  // ── Interfaces ──
  if (d.interfaces && d.interfaces.length) {
    const faultCount = d.interfaces.filter(i => i.health === 'fault').length;
    const warnCount  = d.interfaces.filter(i => i.health === 'warn').length;
    let ifaceHdr = `<div class="section-hdr" style="font-size:var(--small-text);position:static">INTERFACES`;
    if (faultCount) ifaceHdr += `<span class="fault-count">⚠ ${faultCount} FAULT${faultCount>1?'S':''}</span>`;
    else if (warnCount) ifaceHdr += `<span class="warn-count">⚠ ${warnCount} WARN${warnCount>1?'S':''}</span>`;
    ifaceHdr += `</div>`;
    html += ifaceHdr;

    const roleLabel = {
      bat: 'BATMAN', mesh: 'MESH', ap: 'EUD AP', gateway: 'GATEWAY',
      'eud-bridge': 'EUD', bridge: 'BRIDGE', other: ''
    };
    html += d.interfaces.map(iface => {
      const label = roleLabel[iface.role] || iface.role.toUpperCase();
      const stateCls = iface.state === 'UP' ? 'up' : iface.state === 'DOWN' ? 'down' : 'unknown';
      const stateLabel = iface.state || '?';
      const addrs = iface.addrs && iface.addrs.length
        ? `<div class="iface-addrs">${iface.addrs.map(esc).join(' &nbsp; ')}</div>` : '';
      const mcs = (iface.tx_mcs || iface.rx_mcs)
        ? `<div class="iface-addrs">TX ${esc(iface.tx_mcs || '-')} &nbsp; RX ${esc(iface.rx_mcs || '-')}</div>` : '';
      const faultLines = (iface.faults || []).map(f =>
        `<div class="${iface.health === 'fault' ? 'iface-fault' : 'iface-warn'}">${esc(f)}</div>`
      ).join('');
      return `<div class="iface-row health-${esc(iface.health)}">
        <div class="iface-header">
          <span class="iface-name">${esc(iface.name)}</span>
          <span class="iface-state iface-state-${stateCls}">${esc(stateLabel)}</span>
          ${label ? `<span class="iface-role role-${esc(iface.role)}">${esc(label)}</span>` : ''}
        </div>
        ${iface.detail ? `<div class="iface-detail">${esc(iface.detail)}</div>` : ''}
        ${addrs}
        ${mcs}
        ${faultLines}
      </div>`;
    }).join('');
  }

  // ── Connected EUDs ──
  html += atakPanel(d.atak);
  html += `<div class="section-hdr" style="font-size:var(--small-text);position:static">CONNECTED EUDS (${d.euds ? d.euds.length : 0})</div>`;
  if (d.euds && d.euds.length) {
    html += d.euds.map(e =>
      `<div class="eud-row">
        <span class="eud-name">${e.hostname ? esc(e.hostname) : '<i style="color:var(--muted)">unknown</i>'}</span>
        &nbsp;<span class="eud-ip">${esc(e.ip)}</span>
        <div class="eud-mac">${esc(e.mac)}</div>
      </div>`
    ).join('');
  } else {
    html += `<div style="padding:5px 10px;font-size:var(--small-text);color:var(--muted)">None</div>`;
  }

  // ── Services ──
  html += `<div class="section-hdr" style="font-size:var(--small-text);position:static">SERVICES</div>`;
  const svcLabels = {
    mumble: 'Mumble', mediamtx: 'MediaMTX', ntp: 'NTP', syncthing: 'Syncthing', tak: 'TAK'
  };
  html += `<div class="svc-grid">`;
  for (const [key, label] of Object.entries(svcLabels)) {
    const on = d.services && d.services[key];
    html += `<span class="svc-pill ${on ? 'svc-on' : 'svc-off'}">${esc(label)}</span>`;
  }
  html += `</div>`;

  return html;
}

async function fetchLocal() {
  if (localBusy || document.hidden) return;
  localBusy = true;
  try {
    const r = await statusFetch('/api/local');
    if (!r.ok) throw new Error(r.status);
    const d = await r.json();
    updateHealthPill(d);
    updatePowerBanner(d);
    LOCAL_DETAIL_HTML = renderLocalPanel(d);
    if (DATA) renderNodeList(DATA.nodes);
  } catch (err) {
    LOCAL_DETAIL_HTML = `<div class="peer-loading" style="color:var(--bad)">Error: ${esc(err.message)}</div>`;
    if (DATA) renderNodeList(DATA.nodes);
  } finally { localBusy = false; }
}

// ── Data Fetching ─────────────────────────────────────────────────────────────
async function fetchData() {
  if (dataBusy || document.hidden || deviceNameSaving) return;
  dataBusy = true;
  const revision = deviceNameRevision;
  try {
    const r = await statusFetch('/api/data');
    if (!r.ok) throw new Error(r.status);
    const data = await r.json();
    if (revision !== deviceNameRevision) return;
    DATA = data;
    updateDeviceNameForm();
    document.getElementById('status-message').hidden = true;
    document.getElementById('loading').style.display = 'none';
    updateHeader(DATA);
    renderNodeList(DATA.nodes);
    startSim(DATA);
  } catch (err) {
    const message = document.getElementById('status-message');
    message.textContent = DATA
      ? 'Connection lost. Showing the last received status; retrying automatically.'
      : 'Unable to reach the radio. Check your connection; retrying automatically.';
    message.hidden = false;
    document.getElementById('loading').textContent = 'Waiting for the radio…';
  } finally { dataBusy = false; }
}

fetchData();
fetchLocal();
setInterval(fetchData, POLL_INTERVAL_MS);
setInterval(fetchLocal, POLL_INTERVAL_MS);
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) {
    fetchData();
    fetchLocal();
  }
});

document.getElementById('node-list').addEventListener('click', e => {
  const summary = e.target.closest('.node-summary');
  if (!summary) return;
  const row = summary.closest('.node-row');
  const id = row.dataset.id;
  if (!id || !DATA) return;
  const node = DATA.nodes.find(n => n.id === id);
  if (!node) return;
  if (EXPANDED_NODE_IDS.has(id)) {
    collapseNodeDetail(id);
    return;
  }
  if (node.is_me) { showLocalInDrawer(); return; }
  openPeerDrawer(node);
});

function collapseNodeDetail(id) {
  EXPANDED_NODE_IDS.delete(id);
  PEER_LOADING_IDS.delete(id);
  if (DATA) renderNodeList(DATA.nodes);
  if (!SIM.running) drawTopo();
}

function openPeerDrawer(node) {
  EXPANDED_NODE_IDS.add(node.id);
  PEER_LOADING_IDS.add(node.id);
  if (DATA) renderNodeList(DATA.nodes);
  const listRow = document.querySelector(`#node-list .node-row[data-id="${CSS.escape(node.id)}"]`);
  if (listRow) listRow.scrollIntoView({ block: 'nearest' });
  if (!SIM.running) drawTopo();
  if (!node.ip) {
    PEER_DETAIL_CACHE[node.id] = '<div class="peer-loading" style="color:var(--muted)">No IP known for this node</div>';
    PEER_LOADING_IDS.delete(node.id);
    if (DATA) renderNodeList(DATA.nodes);
    return;
  }
  fetchPeer(node.ip, node.hostname);
}

function showLocalInDrawer() {
  const localId = getLocalNodeId();
  if (!localId) return;
  EXPANDED_NODE_IDS.add(localId);
  PEER_LOADING_IDS.delete(localId);
  if (DATA) renderNodeList(DATA.nodes);
  const listRow = document.querySelector(`#node-list .node-row[data-id="${CSS.escape(localId)}"]`);
  if (listRow) listRow.scrollIntoView({ block: 'nearest' });
  if (!SIM.running) drawTopo();
  fetchLocal();
}

async function fetchPeer(ip, hostname) {
  const node = DATA && DATA.nodes
    ? (DATA.nodes.find(n => n.ip === ip && n.hostname === hostname) || DATA.nodes.find(n => n.ip === ip))
    : null;
  const nodeId = node ? node.id : null;
  try {
    const r = await statusFetch('/api/peer/' + encodeURIComponent(ip));
    const d = await r.json();
    if (!r.ok || d.error) throw new Error(d.error || r.status);
    if (nodeId) PEER_DETAIL_CACHE[nodeId] = renderPeerDrawer(d, hostname);
  } catch (err) {
    if (nodeId) PEER_DETAIL_CACHE[nodeId] =
      '<div class="peer-loading" style="color:var(--bad)">Error: ' + esc(err.message) + '</div>';
  } finally {
    PEER_LOADING_IDS.delete(nodeId);
    if (DATA) renderNodeList(DATA.nodes);
  }
}

function renderPeerDrawer(d, hostname) {
  let html = '';

  // Battery
  let battHtml = '-';
  if (d.battery != null) {
    const b = d.battery, pct = b.percentage, col = battColor(pct);
    const icon = b.charging === true ? ' ⚡' : (pct <= 15 ? ' ⚠' : '');
    let extra = '';
    if (b.voltage_v != null) {
      const mAstr = b.current_ma != null ? ` ${b.current_ma > 0 ? '+' : ''}${esc(b.current_ma)}mA` : '';
      const mWstr = b.power_w   != null ? ` ${esc(b.power_w)}W` : '';
      const stIcon = b.status === 'charging' ? ' ⚡' : '';
      extra = `<span style="font-size:var(--small-text);color:var(--muted)"> ${b.voltage_v.toFixed(3)}V${mAstr}${mWstr}${stIcon}</span>`;
    }
    battHtml = `${esc(pct)}%<span class="batt-bar-wrap"><span class="batt-bar" style="width:${Math.max(0, Math.min(100, Number(pct) || 0))}%;background:${col}"></span></span>${icon}${extra}`;
  }

  let gpsHtml;
  if (d.gps && d.gps.available) {
    gpsHtml = `<span class="gps-dot" style="background:var(--good)"></span>${esc(d.gps.lat)}, ${esc(d.gps.lon)}` +
              (d.gps.alt ? ` &nbsp;${esc(d.gps.alt)}m` : '');
  } else {
    gpsHtml = `<span class="gps-dot" style="background:var(--muted)"></span><span style="color:var(--muted)">No fix</span>`;
  }

  const rows = [
    ['Hostname', esc(d.hostname || '-')],
    ['Mesh IP',  esc(d.ip       || '-')],
    ['Uptime',   esc(d.uptime   || '-')],
    ['Battery',  battHtml],
    ['GPS',      gpsHtml],
    ['EUD Mode', esc(d.eud_mode || '-')],
  ];
  if (d.ap_ssid) rows.push(['AP SSID', esc(d.ap_ssid)]);

  html += rows.map(([label, val]) =>
    `<div class="local-row"><span class="local-label">${esc(label)}</span><span class="local-val">${val}</span></div>`
  ).join('');

  // Interfaces
  if (d.interfaces && d.interfaces.length) {
    const faults = d.interfaces.filter(i => i.health === 'fault').length;
    const warns  = d.interfaces.filter(i => i.health === 'warn').length;
    let hdr = `<div class="section-hdr" style="font-size:var(--small-text);position:static">INTERFACES`;
    if (faults) hdr += `<span class="fault-count">⚠ ${faults} FAULT${faults>1?'S':''}</span>`;
    else if (warns) hdr += `<span class="warn-count">⚠ ${warns} WARN${warns>1?'S':''}</span>`;
    hdr += `</div>`;
    html += hdr;
    const roleLabel = { uplink:'WI-FI UPLINK', bat:'BATMAN', mesh:'MESH', ap:'EUD AP', gateway:'GATEWAY', 'eud-bridge':'EUD', bridge:'BRIDGE', other:'' };
    html += d.interfaces.map(iface => {
      const label = roleLabel[iface.role] || iface.role.toUpperCase();
      const sc = iface.state === 'UP' ? 'up' : iface.state === 'DOWN' ? 'down' : 'unknown';
      const addrs = iface.addrs && iface.addrs.length ? `<div class="iface-addrs">${iface.addrs.map(esc).join(' &nbsp; ')}</div>` : '';
      const mcs = (iface.tx_mcs || iface.rx_mcs)
        ? `<div class="iface-addrs">TX ${esc(iface.tx_mcs || '-')} &nbsp; RX ${esc(iface.rx_mcs || '-')}</div>` : '';
      const faultLines = (iface.faults || []).map(f => `<div class="${iface.health==='fault'?'iface-fault':'iface-warn'}">${esc(f)}</div>`).join('');
      return `<div class="iface-row health-${esc(iface.health)}">
        <div class="iface-header">
          <span class="iface-name">${esc(iface.name)}</span>
          <span class="iface-state iface-state-${sc}">${esc(iface.state||'?')}</span>
          ${label ? `<span class="iface-role role-${esc(iface.role)}">${esc(label)}</span>` : ''}
        </div>
        ${iface.detail ? `<div class="iface-detail">${esc(iface.detail)}</div>` : ''}
        ${addrs}${mcs}${faultLines}
      </div>`;
    }).join('');
  }

  // Connected EUDs
  const eudCount = (d.euds && d.euds.length) ? d.euds.length : (d.eud_count || 0);
  html += `<div class="section-hdr" style="font-size:var(--small-text);position:static">CONNECTED EUDS (${esc(eudCount)})</div>`;
  if (d.euds && d.euds.length) {
    html += d.euds.map(e => `<div class="eud-row">
      <span class="eud-name">${e.hostname ? esc(e.hostname) : '<i style="color:var(--muted)">unknown</i>'}</span>
      &nbsp;<span class="eud-ip">${esc(e.ip)}</span>
      <div class="eud-mac">${esc(e.mac)}</div></div>`).join('');
  } else if (eudCount) {
    html += `<div style="padding:5px 10px;font-size:var(--small-text);color:var(--muted)">${esc(eudCount)} connected (names not published)</div>`;
  } else {
    html += `<div style="padding:5px 10px;font-size:var(--small-text);color:var(--muted)">None</div>`;
  }

  // Services
  html += `<div class="section-hdr" style="font-size:var(--small-text);position:static">SERVICES</div>`;
  const svcLabels = { mumble:'Mumble', mediamtx:'MediaMTX', ntp:'NTP', syncthing:'Syncthing', tak:'TAK' };
  html += `<div class="svc-grid">`;
  for (const [key, label] of Object.entries(svcLabels)) {
    const on = d.services && d.services[key];
    html += `<span class="svc-pill ${on?'svc-on':'svc-off'}">${esc(label)}</span>`;
  }
  html += `</div>`;

  return html;
}
</script>
</body>
</html>"""


# Admin API helpers

import hashlib

# Type 70 carries encrypted config control; ACKs use CONFIG_ACK_TYPE.
ALFRED_CONFIG_TYPE = 70
PENDING_CONFIG_FILE = '/var/run/mesh_pending_config.json'
ROLLBACK_STATE_FILE = '/var/lib/manet-config-rollback/state'
BOOT_ID_FILE = '/proc/sys/kernel/random/boot_id'
ROLLBACK_GRACE_SECONDS = 300  # mesh-config-rollback.sh GRACE_SECONDS default

def broadcast_config_package(pkg):
    """Write an authenticated, encrypted config package to Alfred type 70."""
    try:
        # Seal before writing to Alfred stdin; a 5 s failure is reported
        # to the caller so staging or activation cannot report success.
        payload = json.dumps(ADMIN.seal(ALFRED_CONFIG_TYPE, pkg), separators=(',', ':'))
        r = subprocess.run(
            ['alfred', '-s', str(ALFRED_CONFIG_TYPE)],
            input=payload, capture_output=True, text=True, timeout=5)
        return r.returncode == 0
    except Exception:
        return False

def get_pending_config():
    """Read pending config package from disk, or None."""
    try:
        with open(PENDING_CONFIG_FILE) as f:
            return json.load(f)
    except Exception:
        return None

def save_pending_config(pkg):
    """Persist a staged package atomically with owner-only permissions."""
    try:
        private_json_write(PENDING_CONFIG_FILE, pkg)
        return True
    except Exception:
        return False

def clear_pending_config():
    """Remove local staging state, tolerating an absent file."""
    try:
        os.remove(PENDING_CONFIG_FILE)
    except Exception:
        pass

def make_config_version():
    """Fresh transaction ID: old ACKs cannot approve a repeated edit."""
    return new_version()


def authenticated_config_acks():
    """Map hostnames to their newest authenticated config ACK versions."""
    try:
        # Bound the ACK read to 5 s; failure means no verified ACKs.
        result = subprocess.run(['alfred', '-r', str(CONFIG_ACK_TYPE)],
                                capture_output=True, text=True, timeout=5)
        if result.returncode != 0:
            return {}
        # The transport decodes Alfred quoting and verifies envelopes.
        # Messages arrive oldest first, so each hostname keeps its newest.
        newest = {message.payload.get('hostname'): message.payload
                  for message in ADMIN.messages(CONFIG_ACK_TYPE, result.stdout)
                  if message.payload.get('kind') == 'config_ack'}
        return {hostname: payload.get('version')
                for hostname, payload in newest.items()
                if payload.get('application_status')
                not in {'rolled_back', 'cancelled'}}
    except Exception:
        return {}


def read_rollback_state():
    """Return whether config rollback is armed and its deadline.

    Journal trials expire immediately when the boot ID changes; unverified
    or unhealthy changes restore their original snapshot on the next pass.
    For an unmigrated legacy trial, parse shell assignments as display data.
    Only that retired controller grants another grace window after one reboot.
    """
    application = config_application_status()
    if application is not None:
        return application['rollback']
    state = load_kv_file(ROLLBACK_STATE_FILE)
    if not state:
        return {'armed': False}
    try:
        deadline = int(state.get('DEADLINE', '0') or 0)
    except ValueError:
        deadline = 0
    try:
        with open(BOOT_ID_FILE) as f:
            boot = f.read().strip()
    except OSError:
        boot = ''
    # Boot-relative deadlines are comparable only within the same boot.
    if boot and state.get('BOOT_ID') == boot:
        left = deadline - time.clock_gettime(time.CLOCK_BOOTTIME)
    elif state.get('REARMED') != '1':
        left = ROLLBACK_GRACE_SECONDS
    else:
        left = 0
    return {
        'armed':        True,
        'version':      state.get('VERSION', ''),
        'seconds_left': max(0, int(left)),
        'peers_before': state.get('PEERS_BEFORE', '0'),
    }


def assemble_admin_status():
    """Return current config, pending config, and per-node ACK status."""
    conf       = load_kv_file(MESH_CONF_FILE)
    nodes_raw  = parse_registry(REGISTRY_FILE)
    pending    = get_pending_config()
    acks       = authenticated_config_acks()

    node_status = []
    for nid, nd in nodes_raw.items():
        node_status.append({
            'hostname':   nd.get('HOSTNAME', 'unknown'),
            'ip':         nd.get('IPV4_ADDRESS', ''),
            'ack':        acks.get(nd.get('HOSTNAME', ''), ''),
            'last_seen':  nd.get('LAST_SEEN_TIMESTAMP', '0'),
            'node_state': node_state(nd),
        })
    # Stable hostname order keeps ACK rows from moving between polls.
    node_status.sort(key=lambda n: n['hostname'])
    try:
        radio_wipe = WipeState(conf=MESH_CONF_FILE).view()
    except (OSError, TypeError, ValueError, KeyError) as error:
        print(f'Could not read wipe status: {error}', file=sys.stderr)
        radio_wipe = {'unavailable': True, 'radios': [], 'orders': [], 'oldest': ''}

    # This response includes credentials; callers must authenticate first.
    return {
        'current_config': {
            'eud':              conf.get('eud', 'wired'),
            'lan_ap_ssid':      conf.get('lan_ap_ssid', ''),
            'ap_ssid':          display_ssid(conf.get('lan_ap_ssid', '')),
            'lan_ap_key':       conf.get('lan_ap_key', ''),
            'max_euds_per_node':conf.get('max_euds_per_node', '0'),
            'mesh_ssid':        conf.get('mesh_ssid', ''),
            'mesh_key':         conf.get('mesh_key', ''),
            'ipv4_network':     conf.get('ipv4_network', ''),
            'regulatory_domain':conf.get('regulatory_domain', 'US'),
            'acs':              conf.get('acs', 'n'),
            'mtx':              conf.get('mtx', 'n'),
            'mumble':           conf.get('mumble', 'n'),
            'auto_update':      conf.get('auto_update', 'n'),
            'admin_password':   conf.get('admin_password', ''),
            'device_name':      conf.get('device_name', ''),
        },
        'application':  config_application_status(),
        'pending':      pending,
        'rollback':     read_rollback_state(),
        'nodes':        node_status,
        'total_nodes':  len(node_status),
        'active_nodes': sum(1 for n in node_status if n['node_state'] == 'ACTIVE'),
        'radio_wipe': radio_wipe,
    }

def render_status_page(nonce=None):
    """Fill the status template with shared scripts and runtime tokens."""
    # Nonce only trusted template tags, before inserting any page data.
    nonce = nonce or new_csp_nonce()
    html = STATUS_HTML.replace('<script>', f'<script nonce="{nonce}">')
    # Insert shared recovery helpers before substituting page settings.
    html = html.replace('__RECOVERY_JS__', RECOVERY_JS)
    html = html.replace('__CSS__',     CSS)
    html = html.replace('__REFRESH__', str(REFRESH_MS))
    html = html.replace('__LOGO_V__',  logo_asset_token())
    html = html.replace('__ATAK_PACKAGE_FORM__', ATAK_PACKAGE_FORM if tak_package.available() else '')
    return html



def send_file_response(handler, path, content_type):
    """Serve an installed asset with a one-hour cache, or return 404."""
    try:
        with open(path, 'rb') as f:
            body = f.read()
    except FileNotFoundError:
        handler.send_response(404)
        handler.end_headers()
        handler.wfile.write(b'Not found')
        return
    handler.send_response(200)
    handler.send_header('Content-Type', content_type)
    handler.send_header('Content-Length', str(len(body)))
    # Logo URL metadata tokens invalidate this one-hour browser cache.
    handler.send_header('Cache-Control', 'public, max-age=3600')
    handler.end_headers()
    handler.wfile.write(body)

def render_perf_auth_page(next_path='/', error='', nonce=None):
    """Render the management login form and escaped return path/error."""
    nonce = nonce or new_csp_nonce()
    # The return path is an attribute value; escape its quotes as well.
    safe_next = html.escape(next_path, quote=True)
    logo_v = logo_asset_token()
    # Report a missing provisioned admin_password before accepting a login.
    if not get_provisioned_manage_password():
        intro = ('No management password is set on this node. Add '
                 '<code>admin_password=&lt;password&gt;</code> to /etc/mesh.conf '
                 'and run <code>systemctl restart mesh-status</code>.')
        error = error or 'No admin_password in /etc/mesh.conf'
    else:
        intro = 'Enter the provisioned management password to continue.'
    safe_error = html.escape(error)
    # Theme selection runs before paint; CSS animation detects password
    # autofill and submits once on the next animation frame.
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>MANET management login</title>
<script nonce="{nonce}">
(() => {{
  const key = 'manetUiTheme';
  const params = new URLSearchParams(window.location.search);
  const forced = params.get('theme');
  let theme = (forced === 'dark' || forced === 'light') ? forced : null;
  if (!theme) {{
    try {{
      const saved = localStorage.getItem(key);
      if (saved === 'dark' || saved === 'light') theme = saved;
    }} catch (e) {{}}
  }}
  if (!theme && window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) theme = 'dark';
  if (!theme) theme = 'light';
  document.documentElement.dataset.theme = theme;
  try {{ localStorage.setItem(key, theme); }} catch (e) {{}}
}})();
</script>
<style>
@keyframes autofill-detect {{ from {{ opacity: 1; }} to {{ opacity: 1; }} }}
body {{
  margin: 0;
  min-height: 100vh;
  min-height: 100svh;
  display: grid;
  place-items: center;
  padding: 18px;
  box-sizing: border-box;
  background:
    radial-gradient(circle at top left, rgba(236,176,0,.18), transparent 28%),
    radial-gradient(circle at top right, rgba(2,0,13,.08), transparent 26%),
    #ebeae8;
  color: #02000d;
  font-family: Roobert, Arial, sans-serif;
}}
.wrap {{
  width: min(460px, calc(100vw - 28px));
  position: fixed;
  left: 50%;
  top: 50%;
  transform: translate(-50%, -50%);
  max-height: calc(100svh - 36px);
  background: rgba(255,255,255,.94);
  border: 1px solid #e7e2da;
  border-radius: 18px;
  box-shadow: 0 24px 60px rgba(2,0,13,.12);
  overflow: auto;
}}
.top {{
  padding: 18px 20px 14px;
  border-bottom: 1px solid #e7e2da;
  background: transparent;
  text-align: center;
}}
/* near-square badge: drive off height so it doesn't tower over the form the
   way a width-driven size would (the old wordmark was ~1.6:1, this is ~0.86:1) */
.logo {{
  width: auto;
  height: min(150px, 38vw);
  max-width: 100%;
  object-fit: contain;
  display: block;
  margin: 0 auto;
  filter: none;
}}
h1 {{ margin: 14px 0 4px; font-size: 18px; }}
p  {{ margin: 0; font-size: 13px; color: #615f68; }}
form {{ padding: 18px 20px 20px; display: grid; gap: 12px; }}
label {{ font-size: 12px; font-weight: 700; color: #02000d; }}
.sr-only {{
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}}
input {{
  width: 100%;
  box-sizing: border-box;
  border: 1px solid #d6d2cb;
  border-radius: 10px;
  padding: 10px 12px;
  font: inherit;
  color: #02000d;
  background: #ffffff;
  animation: autofill-detect 0s both;
}}
input:focus {{
  outline: none;
  border-color: #ecb000;
  box-shadow: 0 0 0 3px rgba(236,176,0,.18);
}}
button {{
  width: 100%;
  box-sizing: border-box;
  border: 1px solid #ecb000;
  background: #ecb000;
  color: #02000d;
  border-radius: 999px;
  padding: 10px 14px;
  font: inherit;
  font-size: 12px;
  font-weight: 800;
  cursor: pointer;
}}
.err {{
  min-height: 18px;
  color: #b42318;
  font-size: 12px;
}}
:root[data-theme="dark"] body {{
  background:
    radial-gradient(circle at top left, rgba(236,176,0,.18), transparent 28%),
    radial-gradient(circle at top right, rgba(255,255,255,.08), transparent 26%),
    #02000d;
  color: #f8f6ef;
}}
:root[data-theme="dark"] .wrap {{
  background: rgba(18,17,24,.94);
  border-color: #24212b;
  box-shadow: 0 24px 60px rgba(0,0,0,.34);
}}
:root[data-theme="dark"] .top {{
  border-bottom-color: #24212b;
  background: transparent;
}}
/* dark mode swaps in the dedicated white asset (see data-dark) rather than
   filtering: brightness(0) invert(1) flattens artwork to a solid silhouette */
:root[data-theme="dark"] p {{
  color: #aaa5b2;
}}
:root[data-theme="dark"] label {{
  color: #f8f6ef;
}}
:root[data-theme="dark"] input {{
  border-color: #34313b;
  color: #f8f6ef;
  background: #121118;
}}
:root[data-theme="dark"] button {{
  border-color: #ecb000;
  background: #ecb000;
  color: #02000d;
}}
:root {{ color-scheme: light; }}
:root[data-theme="dark"] {{ color-scheme: dark; }}
input:not(.sr-only), button {{ min-height:44px; font-size:16px; }}
button:focus-visible {{ outline:3px solid #02000d; outline-offset:3px; }}
:root[data-theme="dark"] button:focus-visible {{ outline-color:#f8f6ef; }}
:root[data-theme="dark"] .err {{ color:#ffaaa4; }}
p, label, .err {{ font-size:14px; line-height:1.4; }}
@media (orientation:landscape) and (max-height:600px) {{
  .wrap {{ width:min(680px,calc(100vw - 28px)); display:grid; grid-template-columns:1fr 1.4fr; }}
  .top {{ border-bottom:0; display:flex; flex-direction:column; justify-content:center; padding:16px; }}
  .logo {{ height:70px; }}
  form {{ padding:20px; gap:10px; }}
}}
</style>
</head>
<body>
  <div class="wrap">
    <div class="top">
      <img class="logo" src="/assets/manet-logo-black?v={logo_v}" data-light="/assets/manet-logo-black?v={logo_v}" data-dark="/assets/manet-logo-white?v={logo_v}" alt="MANET">
      <h1>MANET&#8203;//MANAGE</h1>
      <p>{intro}</p>
    </div>
    <form id="perf-login-form" method="post" action="{MANAGE_PREFIX}/login" autocomplete="on">
      <input type="hidden" name="next" value="{safe_next}">
      <label class="sr-only" for="username">Username</label>
      <input class="sr-only" id="username" name="username" type="text" value="admin" autocomplete="username" tabindex="-1" aria-hidden="true">
      <label for="password">Management password</label>
      <input id="password" name="password" type="password" autocomplete="current-password" autofocus>
      <div class="err">{safe_error}</div>
      <button type="submit">Login</button>
    </form>
  </div>
  <script nonce="{nonce}">
    (() => {{
      const form = document.getElementById('perf-login-form');
      const password = document.getElementById('password');
      if (!form || !password) return;
      let submitted = false;
      password.addEventListener('animationstart', () => {{
        if (submitted || !password.value) return;
        submitted = true;
        requestAnimationFrame(() => form.requestSubmit());
      }});
    }})();
  </script>
</body>
</html>"""


# HTTP Handler

# RequestLimits validates bodies before routing and supplies bounded reads;
# ManageRoutes supplies actions dispatched after session authentication.
class MeshHandler(RequestLimits, ManageRoutes, http.server.BaseHTTPRequestHandler):

    """Serve open status routes and session-gated management requests."""
    def log_message(self, fmt, *args):
        """Suppress the base handler's access and error log messages."""
        # BaseHTTPRequestHandler routes access and error logs here.
        pass

    def send_403(self):
        """Deny a request from outside the allowed client subnet."""
        self.send_response(403)
        self.send_header('Content-Type', 'text/plain')
        self.end_headers()
        self.wfile.write(b'Forbidden')

    def send_401_json(self, error='Management password required'):
        """Return an XHR response that redirects the UI to the login form."""
        body = json.dumps({'ok': False, 'auth_required': True, 'error': error}).encode('utf-8')
        self.send_response(401)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self):
        """Protect every response, including BaseHTTPRequestHandler errors."""
        nonce = getattr(self, '_response_nonce', None) or new_csp_nonce()
        self._response_nonce = None
        self.send_header('Content-Security-Policy',
                         content_security_policy(nonce))
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'same-origin')
        super().end_headers()

    def send_html(self, renderer, status=200, **values):
        """Render trusted scripts with a fresh nonce and disable HTML caching."""
        nonce = new_csp_nonce()
        body = renderer(nonce=nonce, **values) if callable(renderer) else renderer
        encoded = body.encode('utf-8')
        self.send_response(status)
        self._response_nonce = nonce
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(encoded)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(encoded)

    def _send_login_throttled(self, error):
        """Return the shared login budget's retry delay as HTTP 429."""
        data = json.dumps({'ok': False, 'error': str(error),
                           'retry_after': error.retry_after}).encode()
        self.send_response(429)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Retry-After', str(error.retry_after))
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, obj, status=200):
        """Send uncached JSON with the node's wall clock for countdowns."""
        body = json.dumps(obj, default=str).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        # Dynamic status and credentials must not persist in browser caches.
        self.send_header('Cache-Control', 'no-store')
        # The mesh's wall clock, which can differ from the browser's: a mesh
        # without GPS or internet keeps its own shared time. Pages count down
        # to mesh times (activate_at) against this, never Date.now().
        self.send_header('X-Mesh-Time', f'{time.time():.3f}')
        self.end_headers()
        self.wfile.write(body)

    def read_form_body(self):
        """Decode a bounded URL-encoded form, preserving empty values."""
        raw = self.read_body()
        # Keep blank fields so login can distinguish empty form values.
        return parse_qs(raw.decode('utf-8'), keep_blank_values=True)

    def _perf_cookie_token(self):
        """Extract this browser's management session token."""
        cookies = parse_cookie_header(self.headers.get('Cookie', ''))
        return cookies.get(PERF_AUTH_COOKIE, '')

    def _perf_cookie_valid(self):
        """Validate the token against current credentials and session expiry."""
        return WEB_SESSIONS.valid(self._perf_cookie_token())

    def _set_perf_cookie(self, token):
        """Set the shared management cookie for the server session lifetime."""
        # Root scope shares login across /manage and /api/admin. HttpOnly
        # hides the cookie from scripts; SameSite limits cross-site use.
        self.send_header(
            'Set-Cookie',
            f'{PERF_AUTH_COOKIE}={token}; Path=/; Max-Age={WEB_SESSIONS.lifetime}; '
            'HttpOnly; SameSite=Lax'
        )

    def _send_perf_cookie_redirect(self, target_path, token):
        """Set the login cookie and redirect the browser to a local GET."""
        target_path = normalize_local_redirect(target_path)
        # POST/redirect/GET avoids resubmitting the password on refresh.
        self.send_response(303)
        self.send_header('Location', target_path or MANAGE_PREFIX + '/')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', '0')
        self._set_perf_cookie(token)
        self.end_headers()

    def _send_perf_login_json(self, token):
        """Return the new session token and set its browser cookie."""
        body = json.dumps({'ok': True, 'token': token,
                           'expires_in': WEB_SESSIONS.lifetime}).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self._set_perf_cookie(token)
        self.end_headers()
        self.wfile.write(body)

    def _send_perf_auth_required(self, next_path='/', error=''):
        """Return the login form as HTTP 401 with a local return path."""
        next_path = normalize_local_redirect(next_path)
        self.send_html(render_perf_auth_page, status=401,
                       next_path=next_path, error=error)

    def _send_perf_logout_redirect(self):
        """Revoke this session, clear its cookie, and return to login."""
        WEB_SESSIONS.logout(self._perf_cookie_token())
        self.send_response(303)
        self.send_header('Location', MANAGE_PREFIX + '/login')
        self.send_header('Set-Cookie', f'{PERF_AUTH_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', '0')
        self.end_headers()

    def _send_redirect(self, location):
        """Redirect to a caller-supplied location with an empty response."""
        self.send_response(302)
        self.send_header('Location', location)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def _is_manage_path(self, path):
        """Match the management prefix only at a path boundary."""
        return path == MANAGE_PREFIX or path.startswith(MANAGE_PREFIX + '/')

    def _pin_eud_management(self, parsed):
        """Move local phone HTML to this node's address before logging in.

        Cookies stay host-only and node-local. A reconnect cannot send the
        management page to a different responder for the shared mDNS name.
        """
        host = self.headers.get('Host', '').lower()
        if (not re.fullmatch(r'manet\.local\.?(?::\d{1,5})?', host) or
                not local_eud(self.client_address[0]) or
                '/api/' in parsed.path or parsed.path.endswith('/logout')):
            return False
        try:
            lines = ATAK_DHCP_CONF.read_text().splitlines()
            gateway = next(line.split(',', 1)[1] for line in lines
                           if line.startswith('dhcp-option=3,'))
            address = ipaddress.IPv4Address(gateway)
            start = next(line.split('=', 1)[1].split(',')[0]
                         for line in lines if line.startswith('dhcp-range='))
            if int(address) + 1 != int(ipaddress.IPv4Address(start)):
                return False
        except (OSError, ValueError, StopIteration):
            return False
        port = getattr(self.server, 'server_port', 80)
        authority = str(address) + (f':{port}' if port != 80 else '')
        path = parsed.path + ('?' + parsed.query if parsed.query else '')
        path = normalize_local_redirect(path)
        self.send_response(302)
        self.send_header('Location', f'http://{authority}{path}')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', '0')
        self.end_headers()
        return True

    def _handle_manage(self, parsed):
        """Login, logout, or a management route once the password has been given."""
        path = parsed.path
        if path == MANAGE_PREFIX:
            self._send_redirect(MANAGE_PREFIX + '/')
            return
        if path in (MANAGE_PREFIX + '/logout', '/auth/perf-logout'):
            self._send_perf_logout_redirect()
            return
        # Both form-login aliases share session expiry and failure limits.
        if path in (MANAGE_PREFIX + '/login', '/auth/perf-login'):
            if self.command == 'POST':
                form = self.read_form_body()
                password = (form.get('password', [''])[0] or '').strip()
                next_path = normalize_local_redirect((form.get('next', [''])[0] or '').strip())
                # Login destinations remain within the management UI.
                if not self._is_manage_path(next_path):
                    next_path = MANAGE_PREFIX + '/'
                try:
                    token = WEB_SESSIONS.login(password, self._perf_cookie_token(), self.client_address[0])
                except LoginThrottled as error:
                    self._send_login_throttled(error)
                    return
                if token:
                    self._send_perf_cookie_redirect(next_path, token)
                else:
                    self._send_perf_auth_required(next_path=next_path,
                                                  error='Wrong management password')
                return
            next_path = parse_qs(parsed.query).get('next', [MANAGE_PREFIX + '/'])[0]
            if not self._is_manage_path(normalize_local_redirect(next_path)):
                next_path = MANAGE_PREFIX + '/'
            self._send_perf_auth_required(next_path=next_path)
            return

        # Require a valid password cookie before dispatching management routes.
        if not self._perf_cookie_valid():
            if path.startswith(MANAGE_PREFIX + '/api/'):
                self.send_401_json()
                return
            next_path = path
            if parsed.query:
                next_path += '?' + parsed.query
            self._send_perf_auth_required(next_path=next_path)
            return

        self._dispatch_manage()

    def _dispatch_manage(self):
        """Dispatch a /manage request with the prefix stripped.

        The mixin routes expect paths relative to the site root.
        """
        original = self.path
        stripped = original[len(MANAGE_PREFIX):] or '/'
        self.path = stripped if stripped.startswith('/') else '/' + stripped
        try:
            handler = {
                'GET': self.manage_do_GET,
                'POST': self.manage_do_POST,
                'DELETE': self.manage_do_DELETE,
            }.get(self.command)
            if handler is None:
                self.send_response(405)
                self.end_headers()
                return
            handler()
        # Restore the public path even when a mixin handler raises.
        finally:
            self.path = original

    def do_GET(self):
        """Translate status-collection contention into an HTTP 503 response."""
        try:
            self._do_GET()
        except Busy as exc:
            self.send_busy(exc)

    def send_busy(self, error):
        """Return HTTP 503 with a five-second browser retry delay."""
        body = json.dumps({'error': str(error)}).encode()
        self.send_response(503)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        # Match the browser's 5 s backoff when collection or writes are busy.
        self.send_header('Retry-After', '5')
        self.end_headers()
        self.wfile.write(body)

    def _do_GET(self):
        """Route reads through asset, subnet, and management access gates."""
        parsed = urlparse(self.path)
        # Allowlisted static logos are served before the subnet gate.
        logo_file = logo_asset_file(parsed.path)
        if logo_file:
            send_file_response(self, logo_file, asset_content_type(logo_file))
            return

        client_ip  = self.client_address[0]

        # Allow loopback and this radio's EUD pool, without lease checks.
        if not is_allowed_ip(client_ip):
            self.send_403()
            return

        if self._is_manage_path(parsed.path) or parsed.path.startswith('/auth/perf-'):
            if self._pin_eud_management(parsed):
                return
            self._handle_manage(parsed)
            return

        # Status endpoints accept trailing slashes; management uses its
        # original path so query strings survive login and dispatch.
        path = parsed.path.rstrip('/') or '/'

        # Redirect the config form to the management UI Node config tab.
        if path == '/admin':
            self._send_redirect(MANAGE_PREFIX + '/#config')
            return

        if path in ('/', '/index.html'):
            self.send_html(render_status_page)

        elif path == tak_package.CERTIFICATE_PATH:
            self.send_mesh_certificate()

        elif path == '/api/data':
            try:
                # Fixed keys share results for 5 s and cap concurrent
                # collections at two across all requesting clients.
                data = STATUS_CACHE.get('status', assemble_status_data)
                self.send_json(data)
            except Busy:
                raise
            except Exception as e:
                self.send_response(500)
                self.end_headers()
                self.wfile.write(str(e).encode())


        elif path == '/api/local':
            try:
                data = STATUS_CACHE.get('local', assemble_local_data)
                self.send_json(data)
            except Busy:
                raise
            except Exception as e:
                self.send_response(500)
                self.end_headers()
                self.wfile.write(str(e).encode())

        elif path.startswith('/api/peer/'):
            # The IP selects a registry record; it never starts a peer HTTP
            # request or creates a client-controlled status cache key.
            peer_ip = path[len('/api/peer/'):]
            try:
                ipaddress.ip_address(peer_ip)
            except ValueError:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b'Bad IP')
                return
            data = assemble_peer_data(peer_ip)
            if data is None:
                self.send_response(404)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps({'error': f'No registry entry for {peer_ip}'}).encode())
                return
            self.send_json(data)

        elif path == '/api/debug':
            try:
                debug = STATUS_CACHE.get('debug', assemble_debug_data)
                self.send_json(debug)
            except Busy:
                raise
            except Exception as e:
                self.send_response(500)
                self.end_headers()
                self.wfile.write(str(e).encode())
        elif path == '/api/admin/status':
            # Hands out the mesh SAE key and admin password: same gate as /manage.
            if not self._perf_cookie_valid():
                self.send_401_json()
                return
            try:
                # Check auth before cache access; ACK progress uses a 2 s TTL.
                # Copy before adding request data to the shared cache value.
                data = dict(STATUS_CACHE.get('admin', assemble_admin_status, ttl=2))
                data['my_hostname'] = get_my_hostname()
                self.send_json(data)
            except Busy:
                raise
            except Exception as e:
                self.send_response(500)
                self.end_headers()
                self.wfile.write(str(e).encode())

        else:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b'Not found')

    def do_DELETE(self):
        """Route management deletions through EUD pool and session checks."""
        parsed = urlparse(self.path)
        if not is_allowed_ip(self.client_address[0]):
            self.send_403()
            return
        if self._is_manage_path(parsed.path):
            self._handle_manage(parsed)
            return

        self.send_response(404)
        self.end_headers()
        self.wfile.write(b'Not found')

    def do_POST(self):
        """Serialize management changes and expire cached observations."""
        path = urlparse(self.path).path
        changing = (path.startswith('/manage/api/')
                    or path.startswith('/api/admin/')
                    or path.rstrip('/') in (
                        '/api/atak/controller', '/api/atak/release',
                        '/api/device-name'))
        # One writer at a time; reject contention without blocking a worker.
        if changing and not MANAGEMENT_WRITE.acquire(blocking=False):
            self.send_busy('Another management change is running; retry when it finishes')
            return
        try:
            self._do_POST()
        finally:
            if changing:
                # Even failed changes can apply partially; expire readings
                # before another writer enters and always release the lock.
                STATUS_CACHE.invalidate()
                MANAGEMENT_WRITE.release()

    def allow_same_origin_json(self):
        """Admit bounded JSON writes from this origin."""
        # JSON requires a browser preflight across origins; no CORS permission
        # is offered here. Also reject explicit foreign Origin/Referer headers.
        if self.headers.get('Content-Type', '').split(';')[0].strip().lower() != 'application/json':
            self.send_json({'error': 'JSON body required'}, status=415)
            return False
        host = self.headers.get('Host', '').lower()
        for name in ('Origin', 'Referer'):
            value = self.headers.get(name)
            if value is not None:
                try:
                    origin = urlparse(value)
                except ValueError:
                    self.send_json({'error': 'Same-origin request required'}, status=403)
                    return False
                if (origin.scheme != 'http' or origin.netloc.lower() != host
                        or origin.username is not None or origin.password is not None):
                    self.send_json({'error': 'Same-origin request required'}, status=403)
                    return False
        if self._body_length > 2048:
            self.send_json({'error': 'Choice exceeds size limit'}, status=413)
            return False
        return True

    def allow_local_json_write(self):
        """Admit bounded same-origin JSON writes from this radio's EUD pool."""
        if not local_eud(self.client_address[0]):
            self.send_json({'error': 'Connect to this radio as an EUD'}, status=403)
            return False
        return self.allow_same_origin_json()

    def post_radio_wipe(self, body):
        """Require the selected certificate and exact typed radio name."""
        if not self.allow_same_origin_json():
            return
        try:
            request = json.loads(body)
            if not isinstance(request, dict) or set(request) != {'fingerprint', 'name', 'replace_oldest'}:
                raise ValueError('Choose a radio and confirm its name')
            WipeState(conf=MESH_CONF_FILE).issue(
                request['fingerprint'], request['name'], request['replace_oldest'])
        except (AdminError, ValueError) as error:
            self.send_json({'error': str(error)}, status=400)
            return
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            print(f'Radio wipe request needs attention: {error}', file=sys.stderr)
            self.send_json({'error': 'Could not finish applying the wipe order. Check the order list.'}, status=503)
            return
        self.send_json({'ok': True}, status=202)

    def post_device_name(self):
        """Save only this radio's display label without an admin session."""
        if not self.allow_local_json_write():
            return
        try:
            request = json.loads(self.read_body())
            if not isinstance(request, dict) or set(request) != {'device_name'}:
                raise ValueError('Provide only a Radio Device Name')
            ok, why = validate_config(request, local=True)
            if not ok:
                # Name the field as the page does, not by its config key.
                raise ValueError('Radio Device Name ' + why.removeprefix('device_name: '))
            apply_local_to_conf(request, MESH_CONF_FILE)
            self.send_json({'ok': True,
                            'device_name': request['device_name']})
        except (ValueError, TypeError) as error:
            self.send_json({'error': str(error)}, status=400)
        except OSError:
            self.send_json({'error': 'Radio Device Name could not be saved'},
                           status=503)

    def post_atak_controller(self, conf, *, release=False):
        """Stage a bounded same-origin local EUD choice without an admin cookie."""
        if not self.allow_local_json_write():
            return
        try:
            request = json.loads(self.read_body())
            uid = request.get('uid') if isinstance(request, dict) else None
            if not isinstance(uid, str) or not 1 <= len(uid) <= 128:
                raise ValueError('Choose a present phone')
            snapshot = atak_snapshot(conf)
            if not snapshot or not snapshot.get('running'):
                self.send_json({'error': 'ATAK is unavailable'}, status=409)
                return
            if not any(p.get('uid') == uid for p in snapshot['phones']):
                self.send_json({'error': 'Phone is no longer present'}, status=409)
                return
            extra = {}
            if release:
                peer = next((p for p in snapshot['phones'] if p.get('controller') and p.get('uid') == uid
                             and p.get('ip') == self.client_address[0]), None)
                if peer is None:
                    self.send_json({'error': 'Only the controlling phone can release the point'}, status=403)
                    return
                if (not snapshot.get('manual_release_id')
                        or request.get('manual_id') != snapshot['manual_release_id']):
                    self.send_json({'error': 'Held point changed or is no longer available'}, status=409)
                    return
                extra = {'ip': peer['ip'], 'mac': peer['mac'], 'manual_id': request['manual_id']}
            private_json_write(ATAK_RUNTIME / ('release.json' if release else 'controller.json'), {
                'schema': 1, 'id': str(uuid.uuid4()), 'uid': uid,
                'session': snapshot['session'], 'boot_id': snapshot['boot_id'],
                'written_boot': time.clock_gettime(time.CLOCK_BOOTTIME), **extra})
            self.send_json({'queued': True}, status=202)
        except (ValueError, TypeError, KeyError):
            self.send_json({'error': 'Choose a present phone'}, status=400)
        except OSError:
            self.send_json({'error': 'ATAK choice could not be saved'}, status=503)

    def send_mesh_certificate(self):
        """Give a device the public certificate that this mesh's servers use."""
        try:
            if not tak_package.available():
                raise FileNotFoundError('This mesh has no TAK server')
            body = tak_package.mesh_certificate()
        except (OSError, ValueError) as error:
            print(f'Mesh certificate not available: {error}', file=sys.stderr)
            self.send_json({'error': 'This radio has no mesh certificate'}, status=404)
            return
        self.send_response(200)
        self.send_header('Content-Type', 'application/x-x509-ca-cert')
        self.send_header('Content-Length', str(len(body)))
        # Radios of different meshes answer at the same address.
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def post_atak_package(self):
        """Issue an ATAK connection package to a phone on this radio's EUD pool."""
        if not self.allow_local_json_write():
            return
        if not tak_package.available():
            self.send_json({'error': 'This mesh has no TAK server'}, status=409)
            return
        if not TAK_PACKAGE_BUILD.acquire(blocking=False):
            self.send_busy('Another package is being made; retry when it finishes')
            return
        try:
            request = json.loads(self.read_body())
            if not isinstance(request, dict) or set(request) != {'callsign'}:
                raise ValueError('Provide only a callsign')
            filename, data = tak_package.build_package(request['callsign'])
        except tak_package.peer.PeerError as error:
            print(f'ATAK package refused: {error}', file=sys.stderr)
            self.send_json({'error': 'This radio cannot issue ATAK certificates'}, status=503)
            return
        except (ValueError, TypeError) as error:
            self.send_json({'error': str(error)}, status=400)
            return
        except OSError as error:
            print(f'ATAK package failed: {error}', file=sys.stderr)
            self.send_json({'error': 'This radio cannot issue ATAK certificates'}, status=503)
            return
        finally:
            TAK_PACKAGE_BUILD.release()
        self.send_response(200)
        self.send_header('Content-Type', 'application/zip')
        self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
        self.send_header('Content-Length', str(len(data)))
        # The package holds a private key.
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)

    def _do_POST(self):
        """Route login, local public choices and authenticated configuration."""
        conf      = load_kv_file(MESH_CONF_FILE)
        client_ip = self.client_address[0]
        parsed    = urlparse(self.path)

        if not is_allowed_ip(client_ip):
            self.send_403()
            return

        if self._is_manage_path(parsed.path) or parsed.path.startswith('/auth/perf-'):
            self._handle_manage(parsed)
            return

        path      = parsed.path.rstrip('/') or '/'
        if path == '/api/device-name':
            self.post_device_name()
            return
        if path in ('/api/atak/controller', '/api/atak/release'):
            self.post_atak_controller(conf, release=path == '/api/atak/release')
            return
        if path == '/api/atak/package':
            self.post_atak_package()
            return
        # Bounded body reads also apply to login and config API requests.
        body = self.read_body() or b'{}'

        # JSON login shares the form-login session store and throttle.
        if path == '/api/perf-auth':
            try:
                req = json.loads(body)
            except Exception:
                req = {}
            password = req.get('password', '') if isinstance(req, dict) else ''
            password = password.strip() if isinstance(password, str) else ''
            try:
                token = WEB_SESSIONS.login(password, self._perf_cookie_token(), client_ip)
            except LoginThrottled as error:
                self._send_login_throttled(error)
                return
            if token:
                self._send_perf_login_json(token)
            else:
                self.send_401_json('Wrong management password')
            return

        # Mesh SAE key, SSID and IP range changes require the admin password.
        if path.startswith('/api/admin/') and not self._perf_cookie_valid():
            self.send_401_json()
            return

        if path == '/api/admin/radio-wipe':
            self.post_radio_wipe(body)
        elif path == '/api/admin/stage':
            try:
                req    = json.loads(body)
                config = req.get('config', {})
                if not config:
                    self.send_json({'ok': False, 'error': 'No config provided'})
                    return

                if not isinstance(config, dict):
                    self.send_json({'ok': False, 'error': 'Config must be an object'}, 400)
                    return
                # Validate actual changes; untouched fields need not pass
                # current validation when editing an unrelated setting.
                config = submitted_changes(config, conf)
                mesh_cfg = strip_local_keys(config)
                local_cfg = {key: value for key, value in config.items() if key in LOCAL_KEYS}
                ok, why = validate_eud_mode(local_cfg, conf)
                if not ok:
                    self.send_json({'ok': False, 'error': why}, 400)
                    return
                for settings, local_only in ((mesh_cfg, False), (local_cfg, True)):
                    if settings:
                        ok, why = validate_config(settings, current=conf, local=local_only)
                        if not ok:
                            self.send_json({'ok': False, 'error': why}, 400)
                            return
                # Check mesh clock readiness before any local side effects
                # when a form also contains changes for the whole mesh.
                if mesh_cfg:
                    require_clock()
                epoch = None
                if 'lan_ap_ssid' in mesh_cfg:
                    epoch = EudSsid(MESH_CONF_FILE).next_epoch(parse_registry(REGISTRY_FILE).values())

                applied_local = local_changes(config, conf)
                if applied_local:
                    apply_local_settings(applied_local, MESH_CONF_FILE)

                if not mesh_cfg:
                    self.send_json({
                        'ok': True,
                        'local_only': True,
                        'applied': sorted(applied_local.keys()),
                    })
                    return

                # SSID, key, or CIDR changes can disconnect peers and need
                # the rollback policy carried with the staged package.
                # Detect dangerous fields
                cur_ssid = conf.get('mesh_ssid', '')
                cur_key  = conf.get('mesh_key', '')
                cur_cidr = conf.get('ipv4_network', '')
                dangerous = (
                    (mesh_cfg.get('mesh_ssid',    cur_ssid) != cur_ssid) or
                    (mesh_cfg.get('mesh_key',     cur_key)  != cur_key)  or
                    (mesh_cfg.get('ipv4_network', cur_cidr) != cur_cidr)
                )

                version = make_config_version()
                pkg = {
                    'kind':       'mesh_config',
                    'version':    version,
                    'issued_by':  get_my_hostname(),
                    'issued_at':  int(__import__('time').time()),
                    'activate_at': 0,   # 0 = stage only
                    'dangerous':  dangerous,
                    'config':     mesh_cfg,
                }
                if epoch is not None:
                    pkg['eud_ssid_epoch'] = epoch
                if not broadcast_config_package(pkg):
                    self.send_json({'ok': False, 'error': 'Cannot publish an authenticated admin change. Check the admin password and node setup log.'})
                    return
                # Persist only after publication succeeds; activation reads
                # this exact version from the local staging file.
                if not save_pending_config(pkg):
                    self.send_json({'ok': False, 'error': 'Cannot save pending configuration'})
                    return

                # This node ACKs through the same authenticated receive and
                # validation path as its peers on the next manager pass.

                self.send_json({
                    'ok': True,
                    'version': version,
                    'dangerous': dangerous,
                    'applied': sorted(applied_local.keys()),
                })
            except Exception as e:
                self.send_json({'ok': False, 'error': str(e)})

        elif path == '/api/admin/activate':
            try:
                require_clock()
                req   = json.loads(body)
                force = req.get('force', False)
                # Package apply terms for every node.
                no_rollback = bool(req.get('no_rollback', False))
                pkg   = get_pending_config()
                if not pkg:
                    self.send_json({'ok': False, 'error': 'No pending config'})
                    return

                # Check all nodes have ACKed (unless force)
                # Force bypasses missing ACKs, not authentication or clock
                # readiness. Every registry node participates in this check.
                if not force:
                    nodes_raw = parse_registry(REGISTRY_FILE)
                    version   = pkg['version']
                    acks      = authenticated_config_acks()
                    not_acked = [
                        nd.get('HOSTNAME', nid)
                        for nid, nd in nodes_raw.items()
                        if acks.get(nd.get('HOSTNAME', '')) != version
                    ]
                    if not_acked:
                        self.send_json({
                            'ok': False,
                            'error': f'{len(not_acked)} nodes have not ACKed: {", ".join(not_acked)}'
                        })
                        return

                # Leave a one-minute delivery window for Alfred replication
                # before nodes apply against their shared mesh clock.
                # Set activate_at to now + 60 seconds
                activate_at = int(time.time()) + 60
                pkg['activate_at'] = activate_at
                pkg['no_rollback'] = no_rollback
                if not broadcast_config_package(pkg):
                    self.send_json({'ok': False, 'error': 'Cannot encrypt or publish activation'})
                    return
                save_pending_config(pkg)
                self.send_json({'ok': True, 'activate_at': activate_at,
                                'no_rollback': no_rollback})
            except Exception as e:
                self.send_json({'ok': False, 'error': str(e)})

        elif path == '/api/admin/cancel':
            try:
                require_clock()
                # Broadcast cancellation as the radio path does. Deleting local
                # files leaves the Alfred package available for every node to
                # stage again.
                pending = get_pending_config() or {}
                sent = broadcast_config_package({
                    'kind':      'mesh_config_cancel',
                    'version':   pending.get('version', ''),
                    'issued_by': get_my_hostname(),
                    'issued_at': int(time.time()),
                })
                if not sent:
                    self.send_json({'ok': False, 'error': 'Cannot encrypt or publish cancellation'})
                    return
                clear_pending_config()
                try:
                    os.remove('/var/run/mesh_config_ack_version')
                except Exception:
                    pass
                self.send_json({'ok': True})
            except Exception as e:
                self.send_json({'ok': False, 'error': str(e)})

        else:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b'Not found')


# Entry Point

class ThreadedServer(BoundedHTTPServer):
    """Use the shared bounded worker pool for concurrent HTTP clients."""
    next_issuer_check = 0

    def service_actions(self):
        """Use the HTTP server's idle tick to learn issuers on the TAK host."""
        now = time.monotonic()
        if now >= self.next_issuer_check:
            self.next_issuer_check = now + 5
            manet_ots_trust.fetcher.kick()

if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='MANET status web server')
    parser.add_argument('port', nargs='?', type=int, default=PORT)
    args = parser.parse_args()
    port = args.port
    if not 1 <= port <= 65535:
        parser.error('port must be between 1 and 65535')
    # Bind IPv4 on all interfaces; route handlers enforce the client subnet.
    # The shared server permits eight workers with 10 s socket read limits.
    try:
        server = ThreadedServer(('0.0.0.0', port), MeshHandler)
    except OSError as error:
        parser.exit(1, f'{parser.prog}: {error}\n')
    print(f'MANET Status Server listening on port {port}')
    print(f'  Status:  http://localhost:{port}/          (no password)')
    print(f'  Manage:  http://localhost:{port}{MANAGE_PREFIX}/    (admin_password from /etc/mesh.conf)')
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nShutdown.')
        server.shutdown()
