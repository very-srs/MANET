#!/usr/bin/env python3
"""Check whether another radio can hold a maintained copy of this OTS service.

The active host sends a description of its service to the destination over
the authenticated peer connection. The destination compares that with its
own installation and returns each check. It refuses a copy that would
replace its own separate OTS data. Preflight changes nothing.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys

from manet_admin import AdminTransport, clock_ready
from manet_config_io import atomic_write
import manet_ots_package as package
import manet_ots_peer as peer
import manet_ots_trust as trust


STATE = Path('/var/lib/manet-ots')
ASSETS = Path('/usr/local/share/manet/ots')
PKI = peer.PKI
VIP = Path('/run/manet-ots/vip')
VERSION_FILE = Path('/etc/manet_version.txt')
UNIT = 'manet-ots.service'
VOLUME = 'manet-ots_postgres'
# PGDATA of the packaged PostgreSQL 18 image, relative to its volume.
PGDATA = Path('18/docker')
# A copy needs its own size plus room to keep receiving updates.
HEADROOM_BYTES = 1 << 30
SHA256 = re.compile(r'[0-9a-f]{64}')
IMAGE_NAME = re.compile(r'manet-ots[a-z-]*:[A-Za-z0-9._-]{1,64}')
IMAGE_ID = re.compile(r'sha256:[0-9a-f]{64}')
SYSTEM_ID = re.compile(r'[0-9]{1,20}')
# PostgreSQL 18 pg_control layout (version 1800): state at byte 16, last
# checkpoint at 32, its timeline at 48, minRecoveryPoint at 136. DBState values:
CONTROL_VERSION = 1800
SHUT_DOWN, SHUT_DOWN_IN_RECOVERY, IN_ARCHIVE_RECOVERY = 1, 2, 5
ENDIAN = '<' if sys.byteorder == 'little' else '>'


def query(command, timeout=10):
    """Run a local query and return stdout, or None if it fails."""
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def read_value(path):
    """Return a stripped small text file, or '' when it is absent."""
    try:
        return Path(path).read_text(encoding='utf-8').strip()
    except (OSError, UnicodeError):
        return ''


def file_sha256(path):
    """Hash a packaged file, or return '' when it is absent."""
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ''


def service_state():
    """Read the local unit's active state and whether it starts at boot."""
    output = query(['systemctl', 'show', '--property=ActiveState,UnitFileState', UNIT], timeout=5)
    state = dict(line.split('=', 1) for line in (output or '').splitlines() if '=' in line)
    return {'active': state.get('ActiveState', 'unknown'),
            'enabled': state.get('UnitFileState') == 'enabled'}


def image_ids():
    """Return the installed package's image IDs, or None when Docker is unavailable."""
    if query(['docker', 'info', '--format', '{{.ServerVersion}}']) is None:
        return None
    images = {}
    for image in package.images():
        output = (query(['docker', 'image', 'inspect', '--format', '{{.Id}}', image]) or '').strip()
        images[image] = output if IMAGE_ID.fullmatch(output) else ''
    return images


def volume_mountpoint():
    """Return the packaged PostgreSQL volume path, '' if absent, None if unknown."""
    listed = query(['docker', 'volume', 'ls', '--quiet', '--filter', f'name=^{VOLUME}$'])
    if listed is None:
        return None
    if not listed.strip():
        return ''
    mountpoint = (query(['docker', 'volume', 'inspect', '--format', '{{.Mountpoint}}', VOLUME]) or '').strip()
    return mountpoint if mountpoint.startswith('/') else None


def holds_files(root):
    """Return whether any non-directory entry exists below root."""
    for path, directories, names in os.walk(root):
        if names or any(os.path.islink(os.path.join(path, name)) for name in directories):
            return True
    return False


def database(mountpoint):
    """Describe the local cluster from pg_control without starting PostgreSQL.

    A replica and a promoted replica keep the system identifier of the
    cluster they came from. The timeline and last checkpoint show how far
    this copy got along that history.
    """
    if mountpoint is None:
        return {'state': 'unknown'}
    if not mountpoint:
        return {'state': 'absent'}
    directory = Path(mountpoint) / PGDATA
    if not (directory / 'PG_VERSION').is_file():
        return {'state': 'unreadable' if holds_files(Path(mountpoint)) else 'empty'}
    try:
        with open(directory / 'global' / 'pg_control', 'rb') as control:
            data = control.read(152)
        identifier, version, _, cluster_state = struct.unpack_from(ENDIAN + 'QIIi', data, 0)
        checkpoint, = struct.unpack_from(ENDIAN + 'Q', data, 32)
        timeline, = struct.unpack_from(ENDIAN + 'I', data, 48)
        # A standby can replay past its last restartpoint. minRecoveryPoint
        # records how far, and is zero on a primary.
        min_recovery, = struct.unpack_from(ENDIAN + 'Q', data, 136)
    except (OSError, struct.error):
        return {'state': 'unreadable'}
    if version != CONTROL_VERSION:
        return {'state': 'unreadable'}
    return {'state': 'initialized', 'system_identifier': str(identifier), 'cluster_state': cluster_state,
            'timeline': timeline, 'checkpoint_lsn': checkpoint, 'min_recovery_lsn': min_recovery,
            'base_backup': (directory / 'backup_label').is_file()}


def parse_lsn(text):
    """Convert PostgreSQL's X/Y notation to an integer position."""
    high, low = text.split('/')
    return (int(high, 16) << 32) | int(low, 16)


def timeline_history(mountpoint, timeline):
    """Return each ancestor timeline's switch position for the current timeline."""
    if timeline == 1:
        return {}
    history = Path(mountpoint) / PGDATA / 'pg_wal' / f'{timeline:08X}.history'
    switches = {}
    for line in history.read_text(encoding='ascii').splitlines():
        fields = line.split()
        if fields and not fields[0].startswith('#'):
            switches[str(int(fields[0]))] = parse_lsn(fields[1])
    return switches


def tree_bytes(root):
    """Sum regular file sizes below a directory without following links."""
    total = 0
    for path, _, names in os.walk(root):
        for name in names:
            try:
                total += os.lstat(os.path.join(path, name)).st_size
            except OSError:
                continue
    return total


# The settings the installer writes. Any other content was saved on this radio.
INSTALLER_SETTINGS = {'OTS_ENABLE_PLUGINS', 'OTS_NODE_ID', 'SECRET_KEY', 'SECURITY_PASSWORD_SALT'}


def separate_files(state):
    """Count OTS files that a replica copy would replace.

    The installer creates config.yml. Uploads and other saved settings
    belong to a separate service.
    """
    count = 0
    app = state / 'app'
    for path, directories, names in os.walk(app):
        if Path(path) == app:
            directories[:] = [name for name in directories if name != 'logs']
            names = [name for name in names if name not in ('config.yml', 'logs')]
        # Linked directories are not walked. Count them as data.
        count += len(names) + sum(os.path.islink(os.path.join(path, name)) for name in directories)
    try:
        content = (app / 'config.yml').read_bytes()
        installed = read_value(state / 'installer-config.sha256')
        settings = json.loads(content)
        if installed and hashlib.sha256(content).hexdigest() != installed:
            count += 1
        elif not isinstance(settings, dict) or set(settings) != INSTALLER_SETTINGS \
                or settings['OTS_ENABLE_PLUGINS'] is not False:
            count += 1
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        count += 1
    return count


def free_bytes(state):
    """Return the smaller free space of the OTS state and Docker filesystems."""
    sizes = []
    for path in (state, Path('/var/lib/docker')):
        try:
            sizes.append(os.statvfs(path).f_bavail * os.statvfs(path).f_frsize)
        except OSError:
            continue
    return min(sizes) if sizes else 0


def certificate_problem(host):
    """Check this radio's own OTS server credential for the shared name."""
    from cryptography import x509
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    try:
        root = x509.load_pem_x509_certificate((PKI / 'root.pem').read_bytes())
        leaf = x509.load_pem_x509_certificate((PKI / 'ots-server.pem').read_bytes())
        key = load_pem_private_key((PKI / 'ots-server.key').read_bytes(), password=None)
        leaf.verify_directly_issued_by(root)
        names = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        usage = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    except (OSError, ValueError, TypeError, InvalidSignature, x509.ExtensionNotFound):
        return 'This radio has no valid OTS server certificate from this mesh.'
    if host not in names.get_values_for_type(x509.DNSName) or \
            x509.oid.ExtendedKeyUsageOID.SERVER_AUTH not in usage:
        return f'This radio\'s OTS server certificate is not for {host}.'
    if key.public_key().public_numbers() != leaf.public_key().public_numbers():
        return 'This radio\'s OTS server key does not match its certificate.'
    if clock_ready():
        import datetime
        now = datetime.datetime.now(datetime.timezone.utc)
        if not leaf.not_valid_before_utc <= now <= leaf.not_valid_after_utc:
            return 'This radio\'s OTS server certificate has expired or is not yet valid.'
    return ''


def replica_record():
    """Return this radio's copy record, or {} when it copies no host."""
    try:
        value = json.loads((STATE / 'replica.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def replica_source():
    """Return the radio ID this radio already copies, if any."""
    source = replica_record().get('source', '')
    return source if isinstance(source, str) else ''


def service_description():
    """Describe the active host's service for a destination to compare."""
    mountpoint = volume_mountpoint()
    images = image_ids()
    if not images or not all(images.values()):
        raise peer.PeerError('Docker or a packaged OTS image is unavailable on this radio')
    described = database(mountpoint)
    if described['state'] != 'initialized':
        raise peer.PeerError('This radio has no readable OTS database to copy')
    try:
        history = timeline_history(mountpoint, described['timeline'])
    except (OSError, ValueError, IndexError) as error:
        raise peer.PeerError('This radio cannot read its database timeline history') from error
    return {
        'host': read_value(PKI / 'ots-host'),
        'bundle': read_value(package.PACKAGE / package.BUNDLE),
        'compose': file_sha256(package.PACKAGE / 'compose.yml'),
        'images': images,
        'manet_version': read_value(VERSION_FILE).split('\n')[0],
        'system_identifier': described['system_identifier'],
        # Hosts this one took over from. Their running copies hold nothing newer.
        'predecessors': predecessors(),
        'timeline': described['timeline'],
        'checkpoint_lsn': described['checkpoint_lsn'],
        'history': history,
        'copy_bytes': tree_bytes(mountpoint) + tree_bytes(STATE / 'app'),
    }


def read_promotions():
    """Return the hosts this radio took over from, by radio ID."""
    try:
        value = json.loads((STATE / 'promotions.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def predecessors():
    """Every host this radio took over from, and the hosts those replaced."""
    found = set()
    for source, entry in read_promotions().items():
        found.add(source)
        if isinstance(entry, dict) and isinstance(entry.get('ancestors'), list):
            found.update(item for item in entry['ancestors'] if isinstance(item, str))
    return sorted(item for item in found if re.fullmatch(r'[0-9a-f]{32}', item))[:64]


def valid_description(source):
    """Reject a malformed description before comparing it."""
    images = source.get('images')
    return (isinstance(source.get('host'), str) and 0 < len(source['host']) <= 253
            and all(isinstance(source.get(name), str) and SHA256.fullmatch(source[name])
                    for name in ('bundle', 'compose'))
            and isinstance(images, dict) and 0 < len(images) <= 8 and all(map(IMAGE_NAME.fullmatch, images))
            and all(isinstance(value, str) and IMAGE_ID.fullmatch(value) for value in images.values())
            and isinstance(source.get('manet_version'), str) and len(source['manet_version']) <= 32
            and isinstance(source.get('system_identifier'), str)
            and SYSTEM_ID.fullmatch(source['system_identifier'])
            and type(source.get('timeline')) is int and 0 < source['timeline'] < 1 << 32
            and type(source.get('checkpoint_lsn')) is int and 0 <= source['checkpoint_lsn'] < 1 << 64
            and isinstance(source.get('predecessors'), list) and len(source['predecessors']) <= 64
            and all(isinstance(item, str) and re.fullmatch(r'[0-9a-f]{32}', item) for item in source['predecessors'])
            and isinstance(source.get('history'), dict) and len(source['history']) <= 64
            and all(re.fullmatch(r'[1-9][0-9]{0,9}', key) and type(value) is int and 0 <= value < 1 << 64
                    for key, value in source['history'].items())
            and type(source.get('copy_bytes')) is int and 0 <= source['copy_bytes'] < 1 << 50)


def lineage(described, source, follows=''):
    # follows: the host this radio's copy record names, when it is the same service.
    """Classify an existing cluster against the active host's history.

    Return 'none' for no cluster, 'earlier' when everything it holds is
    already in the host's history, 'diverged' when it may hold other changes,
    'separate' for an unrelated or unreadable cluster, or 'unknown'.
    """
    state = described['state']
    if state in ('absent', 'empty'):
        return 'none'
    if state == 'unknown':
        return 'unknown'
    if state != 'initialized' or described['system_identifier'] != source['system_identifier']:
        return 'separate'
    position = max(described['checkpoint_lsn'], described.get('min_recovery_lsn', 0))
    timeline = described['timeline']
    # A clean shutdown or an unstarted base backup has no changes after its
    # checkpoint. A former primary must come from an ancestor timeline that
    # the host left after that checkpoint. A standby may share the timeline.
    standby = described['cluster_state'] == SHUT_DOWN_IN_RECOVERY or described['base_backup']
    if described['cluster_state'] == IN_ARCHIVE_RECOVERY and follows in (
            *source.get('predecessors', ()), source.get('radio_id')) \
            and (str(timeline) in source['history'] or timeline == source['timeline']):
        # A running standby of a host this one replaced. That host stopped at
        # or before the point this one took over, so the standby cannot be ahead.
        return 'earlier'
    if not standby and described['cluster_state'] != SHUT_DOWN:
        return 'diverged'
    if standby and timeline == source['timeline'] and position <= source['checkpoint_lsn']:
        return 'earlier'
    switch = source['history'].get(str(timeline))
    return 'earlier' if switch is not None and position < switch else 'diverged'


def gib(size):
    """Format a byte count for display."""
    return f'{size / (1 << 30):.1f} GiB'


def evaluate(source, source_radio):
    """Compare this destination with the active host and list each check."""
    checks = []

    def check(code, passed, message, warn=False):
        checks.append({'code': code, 'status': 'ok' if passed else 'warn' if warn else 'fail',
                       'message': message})

    installed = (STATE / 'compose.env').is_file()
    check('installed', installed, 'OpenTAKServer is installed.' if installed
          else 'OpenTAKServer is not installed on this radio.')
    service = service_state()
    serving = service['active'] in ('active', 'activating', 'reloading', 'deactivating') or VIP.exists()
    check('idle', not serving and not service['enabled'],
          'This radio is running OpenTAKServer. Stop it before copying the service here.' if serving
          else 'OpenTAKServer is set to start on this radio. Stop it in this radio\'s admin page.'
          if service['enabled'] else 'OpenTAKServer is stopped here.')
    images = image_ids()
    if images is None:
        check('package', False, 'Docker is not running on this radio.')
    else:
        same = (images == source['images'] and file_sha256(package.PACKAGE / 'compose.yml') == source['compose']
                and read_value(package.PACKAGE / package.BUNDLE) == source['bundle'])
        check('package', same, 'The OTS package matches.' if same
              else 'This radio has a different OTS package. Update MANET and OpenTAKServer on both radios.')
    host = read_value(PKI / 'ots-host')
    problem = (f'This radio is set up for {host or "no OTS name"}, not {source["host"]}.'
               if host != source['host'] else certificate_problem(host))
    check('identity', not problem, problem or f'This radio can serve {host}.')
    free = free_bytes(STATE)
    need = source['copy_bytes'] + HEADROOM_BYTES
    check('storage', free >= need, f'{gib(free)} free for a {gib(source["copy_bytes"])} copy.'
          if free >= need else f'Needs {gib(need)} free for the copy; {gib(free)} is available.')
    described = database(volume_mountpoint())
    record = replica_record()
    # An unfinished seed from this host holds only part of the host's own data.
    relation = ('earlier' if record.get('source') == source_radio and not record.get('seeded')
                else lineage(described, {**source, 'radio_id': source_radio}, record.get('source', '')
                             if record.get('system_identifier') == source['system_identifier'] else ''))
    extra = 0 if relation == 'earlier' else separate_files(STATE)
    check('data', relation in ('earlier', 'none') and not extra, {
        'earlier': 'This radio already has an earlier copy of this service.',
        'diverged': 'This radio holds an older copy of this service that was not stopped cleanly or '
                    'has changes this host does not have. Copying the service here would replace it.',
        'unknown': 'Could not read this radio\'s OTS database volume.',
    }.get(relation, 'This radio holds its own OTS data. Copying the service here would replace it.'
          if relation == 'separate' or extra else 'This radio holds no other OTS data.'))
    other = replica_source()
    # After a move, the new host may take over copies of the same service.
    same_service = other in ('', source_radio) or record.get('system_identifier') == source['system_identifier']
    check('replica', same_service,
          'This radio is not copying another OTS host.' if other in ('', source_radio)
          else 'This radio keeps a copy of this service from an earlier host.' if same_service
          else 'This radio already keeps a copy for another OTS host.')
    version = read_value(VERSION_FILE).split('\n')[0]
    check('version', version == source['manet_version'],
          f'Both radios run MANET {version}.' if version == source['manet_version']
          else f'This radio runs MANET {version or "unknown"}; the OTS host runs {source["manet_version"]}.',
          warn=True)
    return {'ready': all(item['status'] != 'fail' for item in checks), 'checks': checks}


def preflight(arguments, source):
    """Answer a read-only destination check from an authenticated source."""
    description = arguments.get('service')
    if not isinstance(description, dict) or not valid_description(description):
        raise peer.PeerError('Invalid OTS service description')
    return evaluate(description, source.radio_id)


HANDLERS = {'preflight': preflight}


def start_phone_trust():
    """Prepare TLS trust before the OTS containers start."""
    from manet_ots_copy import state_lock

    radio = peer.load_radio(PKI)
    with state_lock('phone-trust.lock'):
        trust.apply_revocations(STATE, radio.root)
        trust.store_radio(STATE, radio.root, radio.radio_id, radio.chain)
        ca = STATE / 'identity' / 'ca.pem'
        root = (PKI / 'root.pem').read_bytes()
        if not ca.is_file() or ca.read_bytes() != root:
            atomic_write(ca, root, mode=0o600)


def serve_peer(connection, radio, transport, log=print):
    """Answer the radio hello and enable copy operations on OTS installations."""
    from manet_ots_copy import HANDLERS as copy_handlers

    handlers = {**HANDLERS, **copy_handlers} if (STATE / 'compose.env').is_file() else {}
    connection.settimeout(30)
    with connection.makefile('rwb') as stream:
        peer.serve_request(stream, radio, transport, handlers, log=log)


def check_destination(address, expect, timeout=30):
    """Run preflight against another radio from the active OTS host."""
    found, result = peer.call(address, 'preflight', {'service': service_description()},
                                 expect=expect, timeout=timeout)
    if 'error' in result:
        raise peer.PeerError(str(result['error'])[:200])
    checks = result.get('checks')
    if not isinstance(checks, list) or not all(
            isinstance(item, dict) and item.get('status') in ('ok', 'warn', 'fail')
            and isinstance(item.get('message'), str) and isinstance(item.get('code'), str)
            for item in checks):
        raise peer.PeerError('The other radio sent an invalid preflight result')
    return {'radio_id': found.radio_id, 'hostname': found.hostname, 'bridge_mac': found.bridge_mac,
            'ready': all(item['status'] != 'fail' for item in checks),
            'checks': [{key: item[key][:300] for key in ('code', 'status', 'message')} for item in checks]}


def main():
    """Serve one socket-activated request, check a radio, or run a copy step."""
    import manet_ots_copy as copy
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('serve', help='answer one request on standard input (socket activation)')
    check = actions.add_parser('check', help='run preflight against another radio')
    check.add_argument('address', help='the other radio\'s mesh IPv4 address')
    check.add_argument('--mac', help='expected bridge MAC address of the other radio')
    start = actions.add_parser('copy', help='start a live copy of this host\'s service on another radio')
    start.add_argument('address', help='the other radio\'s mesh IPv4 address')
    start.add_argument('--mac', help='expected bridge MAC address of the other radio')
    actions.add_parser('copies', help='show this host\'s copies and their streams')
    stop = actions.add_parser('uncopy', help='stop feeding a copy and tell it to stop following')
    stop.add_argument('radio_id')
    handover = actions.add_parser('promote-copy', help='move the OTS service to a current copy')
    handover.add_argument('radio_id')
    actions.add_parser('confirm', help='ask a promoted copy again whether it serves OTS')
    actions.add_parser('seed', help='make this radio a streaming copy of its recorded OTS host')
    actions.add_parser('copy-started', help='record that this copy\'s standby started')
    actions.add_parser('service-identity', help='create the service signing identity if it is missing')
    actions.add_parser('admin-password', help='give OTS the mesh admin password for its administrator')
    actions.add_parser('phone-trust', help='prepare OTS trust for radio-issued phone certificates')
    actions.add_parser('finish-promotion', help='start OTS on a copy that was promoted before a power loss')
    actions.add_parser('fetch-files', help='fetch the quiesced host\'s files into this copy')
    actions.add_parser('promote', help='promote this copy after its host has stopped')
    lift = actions.add_parser('airtime-lift', help='raise the MT7916 duty trigger for a copy')
    lift.add_argument('--seconds', type=int, default=1800)
    restore = actions.add_parser('airtime-restore', help='restore the MT7916 duty thresholds')
    restore.add_argument('--timer', help='restore only for the lift that armed this timer')
    args = parser.parse_args()
    try:
        if args.action == 'seed':
            copy.seed()
        elif args.action == 'copy-started':
            copy.copy_started()
        elif args.action == 'service-identity':
            copy.ensure_service_identity()
        elif args.action == 'admin-password':
            copy.write_admin_password()
        elif args.action == 'phone-trust':
            start_phone_trust()
        elif args.action == 'finish-promotion':
            copy.finish_promotion()
        elif args.action == 'copy':
            result = copy.start_copy(args.address, {'bridge_mac': args.mac} if args.mac else None)
            print(json.dumps(result, indent=2))
            sys.exit(0 if result.get('accepted') else 2)
        elif args.action == 'promote-copy':
            print(json.dumps(copy.promote_copy(args.radio_id), indent=2))
        elif args.action == 'confirm':
            print(json.dumps(copy.settle_handover(), indent=2))
        elif args.action == 'fetch-files':
            copy.fetch_final_files()
        elif args.action == 'promote':
            copy.promote_here()
        elif args.action == 'copies':
            print(json.dumps(copy.copies_status(), indent=2))
        elif args.action == 'uncopy':
            print(json.dumps(copy.remove_copy(args.radio_id), indent=2))
        elif args.action == 'airtime-lift':
            copy.airtime_lift(min(max(args.seconds, 60), 3600))
        elif args.action == 'airtime-restore':
            copy.airtime_restore(args.timer)
        elif args.action == 'serve':
            radio = peer.load_radio(PKI)
            with socket.socket(fileno=sys.stdin.fileno()) as connection:
                serve_peer(connection, radio, AdminTransport(),
                           log=lambda text: print(text, file=sys.stderr, flush=True))
        else:
            found, answer = peer.call(args.address, 'preflight', {'service': service_description()},
                                      expect={'bridge_mac': args.mac} if args.mac else None)
            print(json.dumps({'radio_id': found.radio_id, 'hostname': found.hostname,
                              'bridge_mac': found.bridge_mac, **answer}, indent=2))
            sys.exit(0 if answer.get('ready') else 2)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f'OTS replication: {error}\n')


if __name__ == '__main__':
    main()
