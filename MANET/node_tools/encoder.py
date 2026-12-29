#!/usr/bin/env python3
"""Encode an Alfred payload for this node.

Two subcommands, matching the two Alfred types:

  encoder.py identity   -> NodeIdentity  (type 67, republished slowly)
  encoder.py telemetry  -> NodeTelemetry (types 68 and 69, every cycle)

Both print base64 on stdout. Splitting them keeps the ~90 bytes of unchanging
identity out of the packet that repeats every few minutes.
"""

import sys
import base64
import argparse
import json
import math
import os
from pathlib import Path
import re
import time

import NodeInfo_pb2
from manet_ids import mac_to_bytes, syncthing_id_to_bytes, ipv4_to_int
from manet_config_io import load_kv_file
from manet_eud_ap import EudSsid
from mesh_config import valid_value


def emit(message):
    """Print protobuf bytes as base64 without a trailing newline."""
    print(base64.b64encode(message.SerializeToString()).decode('utf-8'), end='')


def radio_cert_fingerprint(value):
    """Decode a 16-byte certificate fingerprint passed as hex."""
    if not re.fullmatch(r'[0-9a-fA-F]{32}', value):
        raise argparse.ArgumentTypeError('Expected 32 hexadecimal digits')
    return bytes.fromhex(value)


def build_identity(args):
    """Build the stable identity record from command-line fields."""
    ident = NodeInfo_pb2.NodeIdentity()
    ident.hostname = args.hostname

    # Alfred's `-i br0` record key carries the first MAC. Omit its six bytes
    # here and restore them from the record key in decoder.py.
    for mac in args.mac_addresses[1:]:
        raw = mac_to_bytes(mac)
        if raw:
            ident.mac_addresses.append(raw)

    if args.syncthing_id:
        raw = syncthing_id_to_bytes(args.syncthing_id)
        if raw:
            ident.syncthing_id = raw
        else:
            print(f'warning: unparseable syncthing id {args.syncthing_id!r}',
                  file=sys.stderr)

    ident.ipv4_chunk = args.ipv4_chunk
    ident.ipv4_address = ipv4_to_int(args.ipv4_address)
    ident.ipv4_chunk_size = args.ipv4_chunk_size
    ident.radio_cert_fp = args.radio_cert_fp
    return ident


def build_telemetry(args):
    """Build telemetry, including optional position and radio reports."""
    t = NodeInfo_pb2.NodeTelemetry()

    t.mean_throughput_mbps = args.mean_throughput_mbps
    t.is_internet_gateway = args.is_internet_gateway
    t.gateway_iface = args.gateway_iface

    t.is_mumble_server = args.is_mumble_server
    t.is_ntp_server = args.is_ntp_server
    t.is_tak_server = args.is_tak_server
    t.is_mediamtx_server = args.is_mediamtx_server

    t.uptime_seconds = args.uptime_seconds
    t.battery_percentage = args.battery_percentage
    t.cpu_load_average = args.cpu_load_average

    # Only set with an actual fix. gps-reader reports 0/0 when it has none.
    if args.latitude != 0.0 or args.longitude != 0.0:
        t.location.latitude_e7 = int(round(args.latitude * 1e7))
        t.location.longitude_e7 = int(round(args.longitude * 1e7))
        t.location.altitude_m = int(round(args.altitude))
    # When opted in, the service can replace or suppress GNSS. Without a
    # usable verdict, raw GNSS remains visible but cannot serve as an anchor.
    apply_positioning_location(t, getattr(args, 'position_file', '/run/manet-position.json'),
                               getattr(args, 'mesh_config', '/etc/mesh.conf'))
    # Both channel managers use this encoder, including ACS discovery.
    # Read on each publication so edits and clearing need no manager restart.
    device_name = args.device_name
    if device_name is None:
        conf = load_kv_file(getattr(args, 'mesh_config', '/etc/mesh.conf'))
        device_name = conf.get('device_name', '')
        if not valid_value('device_name', device_name)[0]:
            device_name = ''
    if device_name:
        t.device_name = device_name
    try:
        announcement = EudSsid(getattr(args, 'mesh_config', '/etc/mesh.conf')).announcement()
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        print(f'warning: EUD Wi-Fi name announcement unavailable ({type(error).__name__})',
              file=sys.stderr)
        announcement = None
    if announcement:
        t.eud_ssid_epoch, t.eud_ssid_base, t.eud_ssid_tag = announcement
    try:
        from manet_radio_wipe import add_telemetry
        add_telemetry(t)
    except (ImportError, OSError, TypeError, ValueError, KeyError) as error:
        print(f'warning: wipe telemetry unavailable ({type(error).__name__})', file=sys.stderr)

    t.data_channel_2_4 = args.data_channel_2_4
    t.data_channel_5_0 = args.data_channel_5_0

    t.halow_tx_mcs = args.halow_tx_mcs
    t.halow_rx_mcs = args.halow_rx_mcs
    if args.halow_mcs_peer:
        raw = mac_to_bytes(args.halow_mcs_peer)
        if raw:
            t.halow_mcs_peer = raw
    t.wifi_24_tx_mcs = args.wifi_24_tx_mcs
    t.wifi_24_rx_mcs = args.wifi_24_rx_mcs
    t.wifi_5_tx_mcs = args.wifi_5_tx_mcs
    t.wifi_5_rx_mcs = args.wifi_5_rx_mcs

    t.last_seen_timestamp = args.timestamp
    t.is_in_limp_mode = args.is_in_limp_mode
    t.last_tourguide_timestamp = args.last_tourguide_timestamp
    t.last_tourguide_radio = args.last_tourguide_radio
    t.partition_size = args.partition_size
    t.config_ack_version = args.config_ack_version

    t.node_state = {
        'ACTIVE': NodeInfo_pb2.NodeTelemetry.ACTIVE,
        'SHUTTING_DOWN': NodeInfo_pb2.NodeTelemetry.SHUTTING_DOWN,
    }.get(args.node_state, NodeInfo_pb2.NodeTelemetry.ACTIVE)

    t.eud_mode = {
        'wired': NodeInfo_pb2.NodeTelemetry.EUD_WIRED,
        'wireless': NodeInfo_pb2.NodeTelemetry.EUD_WIRELESS,
        'auto': NodeInfo_pb2.NodeTelemetry.EUD_AUTO,
    }.get(args.eud_mode, NodeInfo_pb2.NodeTelemetry.EUD_WIRED)
    t.ap_ssid = args.ap_ssid
    t.eud_count = args.eud_count

    # Structured, not a nested JSON string: see the note in NodeInfo.proto.
    try:
        for r in json.loads(args.channel_report_json).get('results', []):
            result = t.channel_report.results.add()
            result.channel = int(r.get('channel', 0))
            if r.get('noise_floor') is not None:
                result.noise_floor = int(r['noise_floor'])
            result.bss_count = int(r.get('bss_count', 0))
            # Left absent when the scan could not measure it -- see the field
            # comment in NodeInfo.proto.
            if r.get('busy_pct') is not None:
                result.busy_pct = max(0, min(100, int(r['busy_pct'])))
            if r.get('foreign_pct') is not None:
                result.foreign_pct = max(0, min(100, int(r['foreign_pct'])))
            if r.get('window_s') is not None:
                result.window_s = max(0, min(2**32 - 1, int(r['window_s'])))
            if type(r.get('rf_trouble')) is bool:
                result.rf_trouble = r['rf_trouble']
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        pass

    add_dfs_hold(t, args)
    _add_interfaces(t, args.interfaces_json)
    return t


def add_dfs_hold(telemetry, args):
    """Copy optional hold progress without granting unsigned move authority."""
    from manet_acs_agreement import valid_hold, DFS_LEASE_SECONDS
    try:
        report = json.loads(args.channel_report_json)
        hold = report.get('dfs_hold')
        if hold is None:
            path = getattr(args, 'dfs_hold_file', '/run/manet-dfs-hold.json')
            hold = json.loads(Path(path).read_text())
            boot_path = os.environ.get('MANET_BOOT_ID_FILE',
                                       '/proc/sys/kernel/random/boot_id')
            boot = Path(boot_path).read_text().strip().replace('-', '')
            if (hold.get('boot') != boot or
                    not 0 <= time.time() - hold.get('observed_at', 0) <=
                    DFS_LEASE_SECONDS):
                return
        if valid_hold(hold):
            target = telemetry.channel_report.dfs_hold
            for field, value in hold.items():
                setattr(target, field, value)
    except (OSError, ValueError, TypeError, AttributeError):
        return


def apply_positioning_location(telemetry, path, config_path, *, now_boot=None, boot_id=None):
    """Read an opt-in verdict, retaining unchecked raw GNSS when unavailable.

    Check this OS boot, service heartbeat and solution age, never Alfred time.
    Only fresh explicit distrust suppresses GNSS. Disabled operation leaves
    wire bytes unchanged.
    """
    try:
        settings = {}
        for line in Path(config_path).read_text().splitlines():
            if '=' in line and not line.lstrip().startswith('#'):
                key, value = line.split('=', 1)
                settings[key.strip()] = value.strip().strip('\"\'')
        enabled = settings.get('positioning', 'n').lower() == 'y'
    except OSError:
        enabled = False
    if not enabled:
        return
    old_altitude = telemetry.location.altitude_m if telemetry.HasField('location') else None
    if telemetry.HasField('location'):
        raw = telemetry.location
        # Rebuild from only the manager's raw fields: no ranged provenance or
        # invented accuracy/age survives. quality is a protobuf string.
        # 'unchecked' needs no enum/schema change and is telemetry-only.
        telemetry.location.CopyFrom(NodeInfo_pb2.NodeTelemetry.GpsLocation(
            latitude_e7=raw.latitude_e7, longitude_e7=raw.longitude_e7,
            altitude_m=raw.altitude_m, source=raw.GNSS, valid=False, quality='unchecked'))
    try:
        # Read one byte beyond the 128 KiB limit to detect oversized JSON.
        with open(path, 'rb') as stream:
            raw = stream.read(131073)
        if len(raw) > 131072:
            return
        doc = json.loads(raw, parse_constant=_finite)
        boot_id = Path('/proc/sys/kernel/random/boot_id').read_text().strip() if boot_id is None else boot_id
        now_boot = time.clock_gettime(time.CLOCK_BOOTTIME) if now_boot is None else now_boot
        # Accept only this boot and a heartbeat less than five seconds old.
        if (type(doc.get('schema')) is not int or doc['schema'] != 1 or
                doc.get('boot_id') != boot_id or
                not 0 <= now_boot - _finite(doc.get('written_boot')) < 5 or
                doc.get('gnss_state') not in ('NO_FIX', 'UNCHECKED', 'RANGE_CONSISTENT',
                                             'GNSS_SUSPECTED', 'INCONSISTENT_UNATTRIBUTED')):
            return
        # Validate before changing the fallback: malformed geometry/provenance
        # is not an explicit usable verdict. An aged solution is absent.
        # A current distrust verdict still suppresses GNSS in that case.
        p = _positioning_point(doc, now_boot - doc['written_boot'], old_altitude)
        distrusted = doc['gnss_state'] in ('GNSS_SUSPECTED', 'INCONSISTENT_UNATTRIBUTED')
        if distrusted:
            telemetry.ClearField('location')
        if p is not None and not (distrusted and p.source == p.GNSS):
            telemetry.location.CopyFrom(p)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return


def _finite(value):
    """Require a finite int or float, excluding booleans."""
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError('finite number required')
    return value


def _positioning_point(doc, heartbeat_age, old_altitude):
    """Validate a service selection. None is a valid absent/expired point."""
    source, quality, point = doc['source'], doc['quality'], doc['point']
    age = _finite(doc['age_s'])
    if age < 0:
        raise ValueError('negative position age')
    # Account for time elapsed since the service wrote its solution age.
    age += heartbeat_age
    if quality in ('candidates', 'ring', 'none'):
        if point is not None or source not in ('none', 'ranged'):
            raise ValueError('invalid non-point selection')
        return None
    if quality not in ('good', 'best_guess') or source not in ('gnss', 'manual', 'ranged'):
        raise ValueError('invalid point selection')
    lat, lon = _finite(point['lat']), _finite(point['lon'])
    radius = _finite(doc['radius_m'])
    generation, ancestry = doc['generation'], doc['ancestry']
    # Bound radius to 100 km and ancestry to 16 distinct IDs, depth at most 3.
    if (not -90 <= lat <= 90 or not -180 <= lon <= 180 or not 0 <= radius <= 100000 or
            type(generation) is not int or not 0 <= generation <= 3 or
            not isinstance(ancestry, list) or len(ancestry) > 16 or
            any(not isinstance(n, str) or not 0 < len(n.encode()) <= 32 for n in ancestry) or
            len(set(ancestry)) != len(ancestry) or
            (source == 'ranged' and (not generation or not ancestry)) or
            (source != 'ranged' and (generation or ancestry))):
        raise ValueError('invalid geography/uncertainty/provenance')
    # GNSS expires at 5 s, manual and ranged selections at 90 s.
    if age >= (5 if source == 'gnss' else 90):
        return None
    # Wire coordinates use 1e-7 degrees and age uses milliseconds.
    p = NodeInfo_pb2.NodeTelemetry.GpsLocation(
        latitude_e7=round(lat * 1e7), longitude_e7=round(lon * 1e7),
        source={'gnss': 1, 'ranged': 2, 'manual': 3}[source],
        valid=True, uncertainty_m=radius, quality=quality,
        age_ms=round(age * 1000), generation=generation, used_node_ids=ancestry,
        # Ranged anchors also need good quality and age below 15 seconds.
        anchor_eligible=doc.get('anchor_eligible') is True and
                        (source != 'ranged' or quality == 'good' and age < 15))
    if source == 'gnss' and old_altitude is not None:
        p.altitude_m = old_altitude  # Legacy MSL, never mislabelled HAE.
    if point.get('hae') is not None and source != 'ranged':
        p.hae_m = _finite(point['hae'])
    return p


def _add_interfaces(t, interfaces_json):
    """Populate interface telemetry for peers to render from the registry.

    Viewers derive health/fault text from role and state, saving per-cycle
    transmission of that text.
    """
    roles = {
        'bat': NodeInfo_pb2.NodeTelemetry.ROLE_BAT,
        'mesh': NodeInfo_pb2.NodeTelemetry.ROLE_MESH,
        'ap': NodeInfo_pb2.NodeTelemetry.ROLE_AP,
        'gateway': NodeInfo_pb2.NodeTelemetry.ROLE_GATEWAY,
        'eud-bridge': NodeInfo_pb2.NodeTelemetry.ROLE_EUD_BRIDGE,
        'bridge': NodeInfo_pb2.NodeTelemetry.ROLE_BRIDGE,
    }
    states = {
        'UP': NodeInfo_pb2.NodeTelemetry.STATE_UP,
        'DOWN': NodeInfo_pb2.NodeTelemetry.STATE_DOWN,
    }
    try:
        entries = json.loads(interfaces_json)
    except (json.JSONDecodeError, TypeError):
        return
    if not isinstance(entries, list):
        return
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get('name'):
            continue
        iface = t.interfaces.add()
        iface.name = str(entry['name'])
        iface.role = roles.get(str(entry.get('role', '')).lower(),
                               NodeInfo_pb2.NodeTelemetry.ROLE_OTHER)
        iface.state = states.get(str(entry.get('state', '')).upper(),
                                 NodeInfo_pb2.NodeTelemetry.STATE_UNKNOWN)
        for addr in entry.get('ipv4', []) or []:
            packed = ipv4_to_int(addr)
            if packed:
                iface.ipv4.append(packed)
        iface.tx_mcs = str(entry.get('tx_mcs', '') or '')
        iface.rx_mcs = str(entry.get('rx_mcs', '') or '')
        iface.channel = str(entry.get('channel', '') or '')
        iface.freq_mhz = str(entry.get('freq_mhz', '') or '')
        iface.txpower_dbm = str(entry.get('txpower_dbm', '') or '')
        iface.halow_bw = str(entry.get('halow_bw', '') or '')


def main():
    """Parse identity or telemetry fields and emit the encoded record."""
    parser = argparse.ArgumentParser(description='Encode an Alfred payload.')
    sub = parser.add_subparsers(dest='kind', required=True)

    # identity (Alfred type 67)
    p = sub.add_parser('identity', help='static node identity')
    p.add_argument('--hostname', required=True)
    p.add_argument('--mac-addresses', nargs='+', type=str, required=True,
                   help="All interface MACs, br0's first (it is dropped: "
                        "Alfred's record key already carries it).")
    p.add_argument('--ipv4-address', default='')
    p.add_argument('--syncthing-id', default='')
    p.add_argument('--ipv4-chunk', type=int, default=0)
    p.add_argument('--ipv4-chunk-size', type=int, default=0,
                   help='Addresses in the claimed block (max_euds_per_node + 2).')
    p.add_argument('--radio-cert-fp', type=radio_cert_fingerprint, default=b'',
                   help='First 16 bytes of the radio certificate SHA-256 fingerprint, in hex.')

    # telemetry (Alfred types 68 and 69)
    p = sub.add_parser('telemetry', help='volatile node state')
    p.add_argument('--timestamp', type=int, required=True)

    p.add_argument('--mean-throughput-mbps', type=float, default=0.0,
                   help='Mean BATMAN_V throughput across originators, Mbit/s.')
    p.add_argument('--is-internet-gateway', action='store_true')
    p.add_argument('--gateway-iface', type=str, default='')

    p.add_argument('--is-mumble-server', action='store_true')
    p.add_argument('--is-ntp-server', action='store_true')
    p.add_argument('--is-tak-server', action='store_true')
    p.add_argument('--is-mediamtx-server', action='store_true')

    p.add_argument('--uptime-seconds', type=int, default=0)
    p.add_argument('--battery-percentage', type=int, default=0)
    p.add_argument('--cpu-load-average', type=float, default=0.0)

    p.add_argument('--latitude', type=float, default=0.0)
    p.add_argument('--longitude', type=float, default=0.0)
    p.add_argument('--altitude', type=float, default=0.0)
    p.add_argument('--device-name', type=str, default=None,
                   help='Radio Device Name. Defaults to device_name in '
                        'mesh.conf; an explicit empty value omits it.')
    p.add_argument('--position-file', default='/run/manet-position.json',
                   help='Local R4 position, used only with positioning=y in mesh.conf.')
    p.add_argument('--mesh-config', default='/etc/mesh.conf')

    p.add_argument('--data-channel-2-4', type=int, default=0, help='MHz')
    p.add_argument('--data-channel-5-0', type=int, default=0, help='MHz')
    p.add_argument('--channel-report-json', type=str, default='{}')

    p.add_argument('--halow-tx-mcs', type=str, default='')
    p.add_argument('--halow-rx-mcs', type=str, default='')
    p.add_argument('--halow-mcs-peer', type=str, default='')
    p.add_argument('--wifi-24-tx-mcs', type=str, default='')
    p.add_argument('--wifi-24-rx-mcs', type=str, default='')
    p.add_argument('--wifi-5-tx-mcs', type=str, default='')
    p.add_argument('--wifi-5-rx-mcs', type=str, default='')

    p.add_argument('--interfaces-json', type=str, default='[]',
                   help='[{"name","role","state","ipv4":[],"tx_mcs","rx_mcs",'
                        '"channel","freq_mhz","txpower_dbm","halow_bw"}]')
    p.add_argument('--eud-mode', type=str, default='wired',
                   choices=['wired', 'wireless', 'auto'])
    p.add_argument('--ap-ssid', type=str, default='')
    p.add_argument('--eud-count', type=int, default=0)

    p.add_argument('--is-in-limp-mode', action='store_true')
    p.add_argument('--last-tourguide-timestamp', type=int, default=0)
    p.add_argument('--last-tourguide-radio', type=str, default='')
    p.add_argument('--partition-size', type=int, default=0)
    p.add_argument('--node-state', type=str, default='ACTIVE',
                   choices=['ACTIVE', 'SHUTTING_DOWN'])
    p.add_argument('--config-ack-version', type=str, default='')

    args = parser.parse_args()
    emit(build_identity(args) if args.kind == 'identity' else build_telemetry(args))


if __name__ == '__main__':
    main()
