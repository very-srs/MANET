#!/usr/bin/env python3
"""Keep live copies of this OTS service on other radios.

The OTS host checks a radio, creates a replication slot for it and asks it to
prepare. The copy records the host, issues itself a replication client
certificate, and seeds its database with pg_basebackup through the pinned
relay. It then keeps streaming in standby and holds the host's files until it
is promoted or removed. The host reads each copy's progress from its own
PostgreSQL statistics without asking the copies.

During the initial copy each MT7916 radio raises its thermal duty trigger to
the stock firmware values and restores the MANET values afterward. A timer
restores them even if the copy is interrupted.
"""

import datetime
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import time

from manet_admin import private_json_write
from manet_radio_wipe import revoked_fingerprints
import manet_ots_package as package
import manet_ots_peer as peer
import manet_ots_relay as relay
import manet_ots_replica as replica


STATE = replica.STATE
REPLICAS = relay.REPLICAS
REPLICA = relay.REPLICA
CLIENT = relay.CLIENT
COMPOSE = ['docker', 'compose', '--env-file', str(STATE / 'compose.env'),
           '-f', str(package.PACKAGE / 'compose.yml')]
DB_CONTAINER = 'manet-ots-db-1'
COPY_UNIT = 'manet-ots-copy.service'
LINK_UNIT = 'manet-ots-upstream.service'
SEED_UNIT = 'manet-ots-seed.service'
RADIO_ID = re.compile(r'[0-9a-f]{32}')
# MT7916 thermal duty thresholds in millidegrees: stock firmware while copying.
PHYS = Path('/sys/class/ieee80211')
AIRTIME_STATE = Path('/run/manet-ots-airtime.json')
AIRTIME_TIMER = 'manet-ots-airtime-restore'
LIFTED = (120000, 110000)
# Assume at least 2 MB/s for the initial copy, plus five minutes.
SEED_RATE = 2 << 20


def state_lock(name):
    """Return a context holding an exclusive lock file in the OTS state directory."""
    import contextlib
    import fcntl

    @contextlib.contextmanager
    def hold():
        with open(STATE / name, 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield
    return hold()


def slot_name(radio_id):
    """Name the replication slot that holds WAL for one copy."""
    if not RADIO_ID.fullmatch(radio_id):
        raise peer.PeerError('Invalid radio ID')
    return 'manet_' + radio_id


def seed_seconds(copy_bytes):
    """Bound the airtime lift to the expected seed time."""
    return min(1800, 300 + copy_bytes // SEED_RATE)


def postgis():
    """Return the installed package's PostgreSQL image."""
    for image in package.images():
        if image.startswith('manet-ots-postgis:'):
            return image
    raise peer.PeerError('OpenTAKServer is not completely installed on this radio')


def step(command, timeout=60, check=True):
    """Run a local step and raise a PeerError with its message on failure."""
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as error:
        raise peer.PeerError(f'{command[0]} failed: {error}') from error
    if check and result.returncode:
        message = (result.stderr or result.stdout).strip().splitlines()
        raise peer.PeerError(f'{command[0]} failed: {message[-1] if message else result.returncode}')
    return result.stdout


# Airtime


def duty_sensors():
    """Yield MT7916 hwmon directories with writable duty thresholds."""
    for phy in sorted(PHYS.glob('phy*')):
        for hwmon in sorted(phy.glob('hwmon*')):
            name = replica.read_value(hwmon / 'name')
            if name.startswith(('mt7915', 'mt7916')) and (hwmon / 'temp1_max').exists() \
                    and (hwmon / 'temp1_crit').exists():
                yield hwmon


AIRTIME_LOCK = Path('/run/manet-ots-airtime.lock')


def airtime_locked():
    """Serialize lifts and restores across processes."""
    import contextlib
    import fcntl

    @contextlib.contextmanager
    def hold():
        with open(AIRTIME_LOCK, 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield
    return hold()


def arm_airtime_timer(seconds):
    """Schedule a restore under a new unit name and return the name.

    A restore running from a timer must be able to arm the next one while
    its own unit still exists.
    """
    name = f'{AIRTIME_TIMER}-{secrets.token_hex(3)}'
    step(['systemd-run', '--unit', name, f'--on-active={int(seconds)}', '--collect',
          '/usr/bin/python3', '/usr/local/bin/manet_ots_replica.py', 'airtime-restore', '--timer', name],
         timeout=10)
    return name


def stop_airtime_timer(name):
    """Cancel one restore timer this code armed."""
    if name:
        subprocess.run(['systemctl', 'stop', name + '.timer'], capture_output=True, timeout=10)


def airtime_lift(seconds):
    """Raise each card's duty trigger until restored or the timer fires.

    The previous values are saved and the restore timer is armed before
    anything is written, so every write has a way back.
    """
    with airtime_locked():
        record = relay.read_record(AIRTIME_STATE)
        saved = record.get('saved', {})
        sensors = list(duty_sensors())
        for hwmon in sensors:
            saved.setdefault(str(hwmon), [int(replica.read_value(hwmon / 'temp1_max')),
                                          int(replica.read_value(hwmon / 'temp1_crit'))])
        if not sensors:
            return
        private_json_write(AIRTIME_STATE, {'saved': saved, 'timer': record.get('timer')})
        timer = arm_airtime_timer(seconds)
        stop_airtime_timer(record.get('timer'))
        private_json_write(AIRTIME_STATE, {'saved': saved, 'timer': timer})
        try:
            for hwmon in sensors:
                # Raise the trigger first: the driver rejects crit above max.
                (hwmon / 'temp1_max').write_text(str(LIFTED[0]))
                (hwmon / 'temp1_crit').write_text(str(LIFTED[1]))
        except OSError:
            restore_saved_airtime()
            raise


def airtime_restore(timer=None):
    """Return each card to the thresholds saved before the lift.

    A restore started by a timer acts only if that timer belongs to the
    current lift. A newer lift has its own timer.
    """
    with airtime_locked():
        if timer and relay.read_record(AIRTIME_STATE).get('timer') != timer:
            return
        restore_saved_airtime()


def restore_saved_airtime():
    """Restore under the airtime lock. Keep and retry what could not be written."""
    record = relay.read_record(AIRTIME_STATE)
    failed = {}
    for key, values in record.get('saved', {}).items():
        hwmon = Path(key)
        try:
            # Lower the restore point first, for the same driver rule.
            (hwmon / 'temp1_crit').write_text(str(int(values[1])))
            (hwmon / 'temp1_max').write_text(str(int(values[0])))
        except FileNotFoundError:
            continue
        except (OSError, ValueError, TypeError, IndexError) as error:
            print(f'OTS airtime restore for {key} failed: {error}', file=sys.stderr)
            failed[key] = values
    if failed:
        # Keep what could not be restored and try again in five minutes.
        timer = arm_airtime_timer(300)
        private_json_write(AIRTIME_STATE, {'saved': failed, 'timer': timer})
        stop_airtime_timer(record.get('timer'))
        return
    AIRTIME_STATE.unlink(missing_ok=True)
    stop_airtime_timer(record.get('timer'))


def lift_airtime_outside_sandbox(seconds):
    """Ask systemd to raise the duty trigger. The web service cannot write /sys."""
    subprocess.run(['systemd-run', '--collect', '--quiet', '/usr/bin/python3',
                    '/usr/local/bin/manet_ots_replica.py', 'airtime-lift', '--seconds', str(int(seconds))],
                   capture_output=True, timeout=10)


def restore_airtime_outside_sandbox():
    """Ask systemd to restore the duty thresholds."""
    subprocess.run(['systemd-run', '--collect', '--quiet', '/usr/bin/python3',
                    '/usr/local/bin/manet_ots_replica.py', 'airtime-restore'], capture_output=True, timeout=10)


# Host side


def host_sql(sql):
    """Run one query in the host's PostgreSQL over its trusted local socket."""
    return step(['docker', 'exec', DB_CONTAINER, 'psql', '-X', '-q', '-At', '-U', 'ots', '-d', 'ots',
                '-c', sql], timeout=20).strip()


def bridge_address():
    """Return this radio's own mesh IPv4 address on br0, not a service address."""
    output = step(['ip', '-j', '-4', 'address', 'show', 'dev', 'br0'], timeout=5)
    for entry in json.loads(output or '[]'):
        for item in entry.get('addr_info', []):
            if item.get('prefixlen', 32) < 32:
                return item['local']
    raise peer.PeerError('This radio has no mesh address on br0')


def server_sha256():
    """Fingerprint this radio's OTS server certificate for the copy to pin."""
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import Encoding
    certificate = x509.load_pem_x509_certificate((replica.PKI / 'ots-server.pem').read_bytes())
    return relay.fingerprint(certificate.public_bytes(Encoding.DER))


def save_copies(copies):
    """Persist the host's copy records for the relay and the panel."""
    private_json_write(REPLICAS, copies)


def update_copies(change):
    """Apply change(copies) to the host's copy records under a lock."""
    import fcntl
    with open(STATE / 'replicas.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        copies = relay.read_record(REPLICAS)
        result = change(copies)
        save_copies(copies)
        return result


def start_copy(address, expect):
    """Check, authorize and prepare one copy from the OTS host. Returns a summary."""
    description = replica.service_description()
    found, checked = peer.call(address, 'preflight', {'service': description}, expect=expect)
    if 'error' in checked or not checked.get('ready'):
        return {'accepted': False, 'error': checked.get('error', 'The radio is not ready for a copy.')}
    fingerprint = found.fingerprint
    slot = slot_name(found.radio_id)
    # A slot that lost WAL cannot serve this copy again. Replace it and reseed.
    reseed = host_sql(f"select wal_status from pg_replication_slots where slot_name = '{slot}'") == 'lost'
    if reseed:
        host_sql(f"select pg_terminate_backend(active_pid) from pg_replication_slots "
                 f"where slot_name = '{slot}' and active_pid is not null")
        host_sql(f"select pg_drop_replication_slot('{slot}')")
    host_sql(f"select pg_create_physical_replication_slot('{slot}') where not exists "
             f"(select 1 from pg_replication_slots where slot_name = '{slot}')")
    def prepare(copies):
        if fingerprint in revoked_fingerprints():
            raise peer.PeerError('The copy radio certificate has been revoked')
        copies[found.radio_id] = {
            'hostname': found.hostname, 'bridge_mac': found.bridge_mac, 'address': address, 'slot': slot,
            'fingerprint': fingerprint, 'state': 'preparing', 'client_sha256': '', 'since': int(time.time())}
    update_copies(prepare)
    lift_airtime_outside_sandbox(seed_seconds(description['copy_bytes']))
    try:
        _, answer = peer.call(address, 'prepare', {
            'service': description, 'slot': slot, 'reseed': reseed,
            'host': {'address': bridge_address(), 'server_sha256': server_sha256()},
        }, expect={'radio_id': found.radio_id})
    except (peer.PeerError, OSError, ValueError) as error:
        # The copy may have accepted. Asking again is safe and returns its pin.
        answer = {'accepted': False, 'error': f'No answer from the radio ({error}). Copy again to retry.'}
    def record(copies):
        entry = copies.get(found.radio_id)
        if not entry or fingerprint in revoked_fingerprints():
            return {'state': 'removed', 'error': 'The copy radio certificate has been revoked'}
        if answer.get('accepted') and isinstance(answer.get('client_sha256'), str) \
                and replica.SHA256.fullmatch(answer['client_sha256']):
            entry.update(state='seeding', client_sha256=answer['client_sha256'], error=None)
        else:
            entry.update(state='failed', error=str(answer.get('error') or 'The radio declined the copy.')[:300])
        return dict(entry)
    entry = update_copies(record)
    if entry['state'] != 'seeding':
        restore_airtime_outside_sandbox()
    return {'accepted': entry['state'] == 'seeding', 'radio_id': found.radio_id, 'error': entry.get('error')}


def retire_copy_slot(radio_id):
    """Disconnect a copy from PostgreSQL and release its retained WAL."""
    slot = slot_name(radio_id)
    host_sql(f"select pg_terminate_backend(pid) from pg_stat_activity where application_name = '{radio_id}'")
    host_sql(f"select pg_terminate_backend(active_pid) from pg_replication_slots "
             f"where slot_name = '{slot}' and active_pid is not null")
    for attempt in range(10):
        try:
            host_sql(f"select pg_drop_replication_slot(slot_name) from pg_replication_slots "
                     f"where slot_name = '{slot}'")
            return
        except peer.PeerError:
            if attempt == 9:
                raise
            time.sleep(0.5)


def remove_revoked_copies(fingerprints, radio_ids):
    """Withdraw replication pins and retire matching copies without calling them."""
    with state_lock('replicas.lock'):
        copies = relay.read_record(REPLICAS)
        removed = []
        for radio_id, entry in list(copies.items()):
            if radio_id in radio_ids or entry.get('fingerprint') in fingerprints:
                # Dropping the pin also closes existing streams in the relay.
                removed.append(radio_id)
                del copies[radio_id]
        if removed:
            save_copies(copies)
    for radio_id in removed:
        try:
            retire_copy_slot(radio_id)
        except peer.PeerError as error:
            print(f'OTS revoked copy slot cleanup failed: {error}', file=sys.stderr)


def remove_copy(radio_id):
    """Stop feeding a copy, drop its slot and tell it to stop following."""
    def mark(copies):
        entry = copies.get(radio_id)
        if entry:
            entry['state'] = 'removed'
        return dict(entry or {})
    entry = update_copies(mark)
    if not entry:
        raise peer.PeerError('That radio is not a copy of this service')
    try:
        retire_copy_slot(radio_id)
    except peer.PeerError as error:
        # A stopped database holds no sessions. Its slot goes with the next copy.
        print(f'OTS copy removal could not reach the database: {error}', file=sys.stderr)
    try:
        peer.call(entry['address'], 'remove', {}, expect={'radio_id': radio_id}, timeout=20)
    except peer.PeerError as error:
        return {'removed': True, 'notified': False, 'error': str(error)}
    update_copies(lambda copies: copies.pop(radio_id, None))
    return {'removed': True, 'notified': True}


STATUS_SQL = """select json_build_object(
  'lsn', pg_current_wal_lsn()::text,
  'replication', coalesce((select json_agg(json_build_object(
      'name', application_name, 'state', state,
      'behind', pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn),
      'lag', extract(epoch from replay_lag))) from pg_stat_replication), '[]'),
  'backup', coalesce((select json_agg(json_build_object(
      'name', a.application_name, 'phase', p.phase,
      'total', p.backup_total, 'streamed', p.backup_streamed))
      from pg_stat_progress_basebackup p join pg_stat_activity a using (pid)), '[]'),
  'slots', coalesce((select json_agg(json_build_object('name', slot_name, 'active', active,
      'wal_status', wal_status)) from pg_replication_slots), '[]'))"""
# A copy within 64 KiB of the host's write position counts as current.
CURRENT_BYTES = 64 << 10
HANDOVER = STATE / 'handover.json'
FENCE = STATE / 'fenced.json'
PROMOTED = STATE / 'promoted.json'
# Every promotion this radio made, by former host. Never removed: a former
# host asking much later must learn that the service left it.
HISTORY = STATE / 'promotions.json'


def copies_status():
    """Describe each copy from the host's records and PostgreSQL statistics."""
    copies = relay.read_record(REPLICAS)
    if not copies:
        return []
    try:
        live = json.loads(host_sql(STATUS_SQL))
    except (peer.PeerError, ValueError):
        live = {'replication': [], 'backup': [], 'slots': []}
    streams = {row['name']: row for row in live.get('replication') or []}
    backups = {row['name']: row for row in live.get('backup') or []}
    slots = {row['name']: row for row in live.get('slots') or []}
    result = []
    for radio_id, entry in sorted(copies.items(), key=lambda item: item[1].get('hostname', '')):
        state = entry.get('state', 'failed')
        stream, backup, slot = streams.get(radio_id), backups.get(radio_id), slots.get(entry.get('slot'))
        view = {'radio_id': radio_id, 'hostname': entry.get('hostname', radio_id),
                'bridge_mac': entry.get('bridge_mac', ''), 'state': state, 'error': entry.get('error')}
        if state in ('seeding', 'streaming') and backup:
            total, streamed = backup.get('total') or 0, backup.get('streamed') or 0
            view.update(state='copying', percent=int(100 * streamed / total) if total else None)
        elif state in ('seeding', 'streaming') and stream and stream.get('state') == 'streaming':
            behind = stream.get('behind')
            view.update(state='streaming', behind_bytes=behind, lag_seconds=stream.get('lag'),
                        current=behind is not None and behind <= CURRENT_BYTES)
        elif state in ('seeding', 'streaming') and stream:
            view.update(state='catching_up', behind_bytes=stream.get('behind'))
        elif state in ('seeding', 'streaming'):
            view.update(state='waiting' if state == 'seeding' else 'disconnected')
        if slot and slot.get('wal_status') == 'lost':
            view.update(state='lost', current=False)
        result.append(view)
    if AIRTIME_STATE.exists() and not any(view['state'] in ('preparing', 'copying', 'waiting') for view in result):
        restore_airtime_outside_sandbox()
    return result


# Service identity


SERVICE_IDENTITY = STATE / 'app' / 'service-identity'


def ensure_service_identity():
    """Create the credential that signs OTS tokens and authenticates federation.

    It belongs to the service, not to a radio. The first host issues it from its
    radio certificate, and copies receive it with the application files, so
    tokens and a federation peer keep trusting the service after a move.
    """
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    names = ('service.key', 'service.pem', 'service.pub')
    if all((SERVICE_IDENTITY / name).is_file() for name in names):
        return False
    radio = peer.load_radio(replica.PKI)
    issuer = x509.load_pem_x509_certificate(radio.chain.encode('ascii'))
    mesh_id = replica.read_value(replica.PKI / 'mesh-id')
    # OTS signs RS256 tokens, so the service key is RSA.
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f'MANET OTS service {mesh_id}')]))
        .issuer_name(issuer.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(issuer.not_valid_before_utc)
        .not_valid_after(issuer.not_valid_after_utc)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False),
                       critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer.public_key()),
                       critical=False)
        .sign(radio.key, hashes.SHA256())
    )
    staging = SERVICE_IDENTITY.with_name('.service-identity-' + secrets.token_hex(4))
    staging.mkdir(mode=0o700, parents=True)
    descriptor = os.open(staging / 'service.key', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'wb') as output:
        output.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    # The chain lets a federation peer that trusts the mesh root verify it.
    (staging / 'service.pem').write_bytes(certificate.public_bytes(serialization.Encoding.PEM)
                                          + radio.chain.encode('ascii'))
    (staging / 'service.pub').write_bytes(key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    shutil.rmtree(SERVICE_IDENTITY, ignore_errors=True)
    staging.rename(SERVICE_IDENTITY)
    return True


ADMIN_PASSWORD = Path('/run/manet-ots/admin-password')


def write_admin_password(path=ADMIN_PASSWORD, conf=None):
    """Hand OTS the mesh admin password for its administrator account.

    OTS sets the account to it on every start, so the web UI follows the mesh
    password on whichever radio serves the service.
    """
    import manet_admin
    password = manet_admin.password_from_conf(conf or manet_admin.MESH_CONF)
    staging = path.with_name('.' + path.name + '-' + secrets.token_hex(4))
    descriptor = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'w') as output:
        output.write(password + '\n')
    os.replace(staging, path)


# Copy side


def issue_client_certificate():
    """Issue this copy's replication client certificate from its radio certificate."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    radio = peer.load_radio(replica.PKI)
    issuer = x509.load_pem_x509_certificate(radio.chain.encode('ascii'))
    key = ec.generate_private_key(ec.SECP256R1())
    certificate = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,
                                                    f'MANET Radio {radio.radio_id} replication')]))
        .issuer_name(issuer.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        # Valid whenever the radio certificate is, so clock drift cannot strand it.
        .not_valid_before(issuer.not_valid_before_utc)
        .not_valid_after(issuer.not_valid_after_utc)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False),
                       critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer.public_key()),
                       critical=False)
        .sign(radio.key, hashes.SHA256())
    )
    CLIENT.mkdir(mode=0o700, exist_ok=True)
    key_path = CLIENT / 'client.key'
    staged = CLIENT / ('.client.key-' + secrets.token_hex(4))
    descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'wb') as output:
        output.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    staged.replace(key_path)
    (CLIENT / 'client.pem').write_bytes(certificate.public_bytes(serialization.Encoding.PEM)
                                        + radio.chain.encode('ascii'))
    return relay.fingerprint(certificate.public_bytes(serialization.Encoding.DER))


def valid_host(host):
    """Check the host's address and certificate fingerprint for this copy."""
    if not isinstance(host, dict) or not isinstance(host.get('server_sha256'), str) \
            or not replica.SHA256.fullmatch(host['server_sha256']):
        return False
    try:
        ipaddress.IPv4Address(host.get('address'))
    except (ValueError, TypeError):
        return False
    return True


def handle_prepare(arguments, source):
    """Accept a copy of the source's service after rechecking this radio."""
    description, host = arguments.get('service'), arguments.get('host')
    radio_id = peer.load_radio(replica.PKI).radio_id
    if not isinstance(description, dict) or not replica.valid_description(description) \
            or not valid_host(host) or arguments.get('slot') != slot_name(radio_id) \
            or not re.fullmatch(r'[0-9a-f]{32}', source.fingerprint or ''):
        raise peer.PeerError('Invalid copy request')
    current = relay.read_record(REPLICA)
    if arguments.get('reseed') is True and current.get('source') == source.radio_id:
        # The host replaced a slot that lost WAL. Seed again from the start.
        current = {}
    if current.get('source') == source.radio_id and current.get('state') in ('seeding', 'streaming'):
        # A retried request after a lost reply gets the same answer. A seed
        # that stopped with the radio starts again.
        if current['state'] == 'seeding':
            step(['systemctl', 'enable', '--now', '--no-block', SEED_UNIT], timeout=30)
        return {'accepted': True, 'client_sha256': current['client_sha256']}
    checked = replica.evaluate(description, source.radio_id)
    if not checked['ready']:
        return {'accepted': False, 'error': 'This radio is not ready for a copy.', **checked}
    client = issue_client_certificate()
    # Enable before recording, so a power loss after the record still seeds at
    # boot. Without the record the unit's condition keeps it idle.
    step(['systemctl', 'enable', SEED_UNIT], timeout=30)
    # /etc may be on another filesystem than the record.
    os.sync()
    # A former host becomes a copy of the radio that replaced it, and its old
    # move is settled: the service is evidently elsewhere.
    if relay.read_record(HANDOVER).get('phase') not in (None, 'moved', 'resumed'):
        save_handover(phase='moved', error=None)
    FENCE.unlink(missing_ok=True)
    PROMOTED.unlink(missing_ok=True)
    private_json_write(REPLICA, {
        'source': source.radio_id, 'source_hostname': source.hostname, 'source_mac': source.bridge_mac,
        'source_fingerprint': source.fingerprint,
        'source_address': host['address'], 'server_sha256': host['server_sha256'],
        'slot': arguments['slot'], 'system_identifier': description['system_identifier'],
        'copy_bytes': description['copy_bytes'], 'client_sha256': client, 'state': 'seeding',
        'since': int(time.time())})
    step(['systemctl', 'start', '--no-block', SEED_UNIT], timeout=30)
    return {'accepted': True, 'client_sha256': client}


def handle_remove(arguments, source):
    """Stop following the source. Keep the data as an earlier copy."""
    current = relay.read_record(REPLICA)
    if current.get('source') != source.radio_id:
        raise peer.PeerError('This radio is not a copy of that OTS host')
    step(['systemctl', 'disable', '--now', COPY_UNIT, LINK_UNIT, SEED_UNIT], timeout=60, check=False)
    current.update(state='removed', since=int(time.time()))
    private_json_write(REPLICA, current)
    return {'removed': True}


def promoted_for(source_id, final_lsn):
    """Return whether this radio promoted from that host at that final checkpoint."""
    entry = relay.read_record(HISTORY).get(source_id)
    return isinstance(entry, dict) and final_lsn is not None and entry.get('final_lsn') == final_lsn


def promotion_pending(source_id):
    """Return whether a promotion from that host has not finished starting OTS here."""
    current = relay.read_record(REPLICA)
    return current.get('source') == source_id and current.get('state') == 'promoting' or \
        relay.read_record(PROMOTED).get('source') == source_id and REPLICA.exists()


def handle_status(arguments, source):
    """Report this copy's state and handover progress to its source.

    safe_to_resume is true only while this radio still follows the asking
    host as a standby and has not promoted from it for this move.
    """
    current = relay.read_record(REPLICA)
    final_lsn = arguments.get('final_lsn')
    if promotion_pending(source.radio_id):
        # Finishing after an interruption. Make sure it is running.
        try:
            launch_promotion()
        except (peer.PeerError, OSError, subprocess.SubprocessError):
            pass
        return {'state': 'promoting'}
    if promoted_for(source.radio_id, final_lsn) or (
            final_lsn is None and relay.read_record(PROMOTED).get('source') == source.radio_id):
        serving = replica.service_state()['active'] == 'active' and replica.VIP.exists()
        here = relay.read_record(PROMOTED).get('source') == source.radio_id
        # moved_on only once this radio has finished and later followed another host.
        return {'state': 'serving' if serving and here else 'promoted' if here else 'moved_on',
                'error': relay.read_record(PROMOTED).get('error') if here else None}
    if current.get('source') != source.radio_id:
        return {'state': 'none'}
    view = {key: current.get(key) for key in ('state', 'error', 'files_state', 'files_digest')}
    view['safe_to_resume'] = current.get('state') == 'streaming'
    view['bundle'] = replica.read_value(package.PACKAGE / package.BUNDLE)
    return view


FILES_WORKER = 'files-worker.lock'


def files_worker_running():
    """Return whether a file worker holds its lock. Call with files.lock held."""
    import fcntl
    with open(STATE / FILES_WORKER, 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def handle_sync_files(arguments, source):
    """Start fetching the quiesced host's files and checking them against its digest.

    The handler and the worker hand off under files.lock: either the worker
    sees the new digest before it finishes, or the handler sees no worker
    and starts one.
    """
    digest = arguments.get('digest')
    current = relay.read_record(REPLICA)
    if current.get('source') != source.radio_id or current.get('state') != 'streaming' \
            or not isinstance(digest, str) or not replica.SHA256.fullmatch(digest):
        raise peer.PeerError('This radio is not a streaming copy of that OTS host')
    with state_lock('files.lock'):
        current = relay.read_record(REPLICA)
        if current.get('files_digest') == digest and current.get('files_state') == 'done':
            return {'started': True}
        set_state(files_digest=digest, files_state='running', error=None)
        if not files_worker_running():
            step(['systemd-run', '--unit', f'manet-ots-files-{secrets.token_hex(3)}', '--collect', '--no-block',
                  '/usr/bin/python3', '/usr/local/bin/manet_ots_replica.py', 'fetch-files'], timeout=10)
    return {'started': True}


def launch_promotion():
    """Start the promotion job once. systemd refuses a second job of the same name."""
    if subprocess.run(['systemctl', 'is-active', '--quiet', 'manet-ots-promote.service'],
                      timeout=10).returncode == 0:
        return
    step(['systemd-run', '--unit', 'manet-ots-promote', '--collect', '--no-block', '/usr/bin/python3',
          '/usr/local/bin/manet_ots_replica.py', 'promote'], timeout=10)


def handle_promote(arguments, source):
    """Start promotion after the host has stopped and fenced itself.

    A refusal carries safe_to_resume only when this radio is still the
    host's standby and nothing was launched, so the host can serve again.
    Once a promotion may run, the answer is accepted and the outcome comes
    from status.
    """
    current = relay.read_record(REPLICA)
    final_lsn, digest = arguments.get('final_lsn'), arguments.get('digest')
    if promoted_for(source.radio_id, final_lsn) and not promotion_pending(source.radio_id):
        return {'accepted': True}
    if current.get('source') == source.radio_id and current.get('state') == 'promoting' \
            and current.get('final_lsn') == final_lsn:
        try:
            launch_promotion()
        except (peer.PeerError, OSError, subprocess.SubprocessError) as error:
            print(f'OTS promotion relaunch uncertain: {error}', file=sys.stderr)
        return {'accepted': True}
    if current.get('source') != source.radio_id:
        return {'error': 'This radio is not a copy of that OTS host', 'safe_to_resume': False}
    if current.get('state') != 'streaming':
        return {'error': 'This radio is not a streaming copy', 'safe_to_resume': True}
    if type(final_lsn) is not int or not 0 < final_lsn < 1 << 64 or digest != current.get('files_digest') \
            or current.get('files_state') != 'done':
        return {'error': 'The copy does not hold the host\'s final files', 'safe_to_resume': True}
    ancestors = arguments.get('ancestors', [])
    if not isinstance(ancestors, list) or len(ancestors) > 64 or \
            not all(isinstance(item, str) and RADIO_ID.fullmatch(item) for item in ancestors):
        ancestors = []
    set_state(final_lsn=final_lsn, error=None, ancestors=ancestors)
    try:
        launch_promotion()
    except (peer.PeerError, OSError, subprocess.SubprocessError) as error:
        # systemd may still run the job. The host asks again and reads status.
        print(f'OTS promotion launch uncertain: {error}', file=sys.stderr)
    return {'accepted': True}


HANDLERS = {'prepare': handle_prepare, 'remove': handle_remove, 'status': handle_status,
            'sync_files': handle_sync_files, 'promote': handle_promote}


def set_state(**changes):
    """Update this copy's record."""
    current = relay.read_record(REPLICA)
    current.update(changes, since=int(time.time()))
    private_json_write(REPLICA, current)


def recover_trees():
    """Put back the app tree left aside when power was lost during install_files."""
    current, old = STATE / 'app', STATE / '.app.old'
    if not current.exists() and old.exists():
        old.rename(current)


def install_files(staging):
    """Replace the local app tree with the staged copy."""
    recover_trees()
    current, old = STATE / 'app', STATE / '.app.old'
    shutil.rmtree(old, ignore_errors=True)
    if current.exists():
        current.rename(old)
    (staging / 'app').rename(current)
    shutil.rmtree(old, ignore_errors=True)


def copy_started():
    """Mark a fully seeded copy as streaming when its standby starts."""
    copy = relay.read_record(REPLICA)
    if copy and (copy.get('state') == 'promoting'
                 or relay.read_record(PROMOTED).get('source') == copy.get('source')):
        # Power was lost during promotion. Settle and finish outside this
        # unit, which the finishing steps stop.
        launch_promotion()
        return
    recover_trees()
    if copy.get('seeded') and copy.get('state') in ('seeding', 'streaming', 'failed'):
        set_state(state='streaming', error=None)


def wait_for_link(seconds=30):
    """Wait until the copy's relay socket exists for the standby."""
    path = relay.UPSTREAM / '.s.PGSQL.5432'
    for _ in range(seconds * 2):
        if path.is_socket():
            return
        time.sleep(0.5)
    raise peer.PeerError('The copy relay did not start')


def seed():
    """Make this radio a streaming copy of the recorded OTS host."""
    copy = relay.read_record(REPLICA)
    if copy.get('state') != 'seeding':
        return
    airtime_lift(seed_seconds(int(copy.get('copy_bytes', 0))))
    staging = None
    try:
        # A partial seed must never start as a standby at boot.
        set_state(seeded=None)
        step(['systemctl', 'disable', '--now', COPY_UNIT], timeout=120, check=False)
        step([*COMPOSE, 'rm', '--stop', '--force', 'db'], timeout=120, check=False)
        # The request checked this volume. Refuse only a readable unrelated
        # cluster that appeared since. An unreadable one is an earlier partial seed.
        described = replica.database(replica.volume_mountpoint())
        if described['state'] == 'initialized' and described['system_identifier'] != copy['system_identifier']:
            raise peer.PeerError('This radio holds separate OTS data')
        step(['docker', 'volume', 'rm', '--force', replica.VOLUME], timeout=120)
        step(['docker', 'volume', 'create', '--label', 'com.docker.compose.project=manet-ots',
             '--label', 'com.docker.compose.volume=postgres', replica.VOLUME], timeout=60)
        step(['systemctl', 'restart', LINK_UNIT], timeout=60)
        wait_for_link()
        radio_id = peer.load_radio(replica.PKI).radio_id
        connection = f'host=/run/upstream user=ots application_name={radio_id}'
        step(['docker', 'run', '--rm', '--network', 'none', '--user', 'postgres',
             '-v', f'{replica.VOLUME}:/var/lib/postgresql', '-v', f'{relay.UPSTREAM}:/run/upstream',
             '--entrypoint', 'sh', postgis(), '-ec',
             'mkdir -p /var/lib/postgresql/18/docker && chmod 0700 /var/lib/postgresql/18/docker && '
             'exec pg_basebackup -d "$1" -D /var/lib/postgresql/18/docker -X stream -R -S "$2" -c fast',
             'seed', connection, copy['slot']], timeout=None)
        staging = Path(STATE / ('.staging-' + secrets.token_hex(4)))
        staging.mkdir(mode=0o700)
        relay.fetch_files(staging)
        install_files(staging)
        os.sync()
        set_state(seeded=int(time.time()))
        step(['systemctl', 'enable', '--now', COPY_UNIT], timeout=360)
        set_state(state='streaming', error=None)
        step(['systemctl', 'disable', SEED_UNIT], timeout=30, check=False)
    except (peer.PeerError, OSError, ValueError) as error:
        set_state(state='failed', error=str(error)[:300])
        raise
    finally:
        if staging:
            shutil.rmtree(staging, ignore_errors=True)
        airtime_restore()


def files_digest(state=None):
    """Digest the app tree the way the copy will check it."""
    import hashlib
    import importlib.util
    spec = importlib.util.spec_from_file_location('ots_state_manifest', replica.ASSETS / 'state-manifest.py')
    manifest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(manifest)
    files = manifest.inventory(Path(state or STATE))
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode('ascii')).hexdigest()


def fetch_final_files():
    """Fetch the quiesced host's files and accept them only if they match its digest.

    A newer request can replace the digest while this runs. The worker
    finishes only when the files it installed match the digest still
    requested, checked under the same lock the request handler uses.
    """
    import fcntl
    with open(STATE / FILES_WORKER, 'a') as worker:
        fcntl.flock(worker, fcntl.LOCK_EX)
        with state_lock('files.lock'):
            if relay.read_record(REPLICA).get('files_state') == 'done':
                # An earlier worker already installed the requested files.
                fcntl.flock(worker, fcntl.LOCK_UN)
                return
        for _ in range(5):
            target = relay.read_record(REPLICA).get('files_digest')
            staging = Path(STATE / ('.staging-' + secrets.token_hex(4)))
            try:
                staging.mkdir(mode=0o700)
                relay.fetch_files(staging)
                # Check before installing, so a mismatch leaves the current trees alone.
                if files_digest(staging) != target:
                    if relay.read_record(REPLICA).get('files_digest') != target:
                        continue
                    raise peer.PeerError('The copied files do not match the OTS host')
                install_files(staging)
                # Flush the installed files before the record says they are complete.
                os.sync()
            except (peer.PeerError, OSError, ValueError) as error:
                with state_lock('files.lock'):
                    if relay.read_record(REPLICA).get('files_digest') == target:
                        set_state(files_state='failed', error=str(error)[:300])
                        fcntl.flock(worker, fcntl.LOCK_UN)
                        raise
                continue
            finally:
                shutil.rmtree(staging, ignore_errors=True)
            with state_lock('files.lock'):
                if relay.read_record(REPLICA).get('files_digest') == target:
                    set_state(files_state='done')
                    # Release while files.lock is held: a request after this starts a new worker.
                    fcntl.flock(worker, fcntl.LOCK_UN)
                    return
        with state_lock('files.lock'):
            set_state(files_state='failed', error='The OTS host\'s files kept changing')
            fcntl.flock(worker, fcntl.LOCK_UN)


def copy_sql(sql):
    """Query this copy's standby database."""
    return step(['docker', 'exec', DB_CONTAINER, 'psql', '-X', '-q', '-At', '-U', 'ots', '-d', 'ots',
                 '-c', sql], timeout=20).strip()


PGDATA_IN_CONTAINER = '/var/lib/postgresql/18/docker'


def in_recovery():
    """Return whether this copy's PostgreSQL is still a standby."""
    return copy_sql('select pg_is_in_recovery()') == 't'


def settle_promotion():
    """Decide whether PostgreSQL promoted. Return True if it is now primary.

    A promote request PostgreSQL has not acted on is dropped by stopping it
    and removing promote.signal, so "not promoted" is certain when returned.
    """
    for _ in range(60):
        try:
            if not in_recovery():
                return True
        except peer.PeerError:
            pass
        time.sleep(2)
    step([*COMPOSE, 'stop', 'db'], timeout=180)
    step(['docker', 'run', '--rm', '--network', 'none', '--user', 'postgres', '-v',
          f'{replica.VOLUME}:/var/lib/postgresql', '--entrypoint', 'rm', postgis(), '-f',
          PGDATA_IN_CONTAINER + '/promote.signal'], timeout=120)
    step([*COMPOSE, 'up', '--detach', '--wait', '--wait-timeout', '300', 'db'], timeout=330)
    return not in_recovery()


def promote_here():
    """Promote this copy once it has replayed the host's final checkpoint."""
    copy = relay.read_record(REPLICA)
    if relay.read_record(PROMOTED).get('source') == copy.get('source'):
        if copy.get('final_lsn') is not None:
            record_promotion(copy)
        finish_promotion()
        return
    final_lsn = int(copy['final_lsn'])
    if copy.get('state') != 'promoting':
        if copy.get('state') != 'streaming':
            raise peer.PeerError('This radio is not a streaming copy')
        try:
            # The host's shutdown checkpoint record starts at final_lsn. Replay
            # must pass it, so the copy holds every change the host made.
            for _ in range(60):
                if replica.parse_lsn(copy_sql('select pg_last_wal_replay_lsn()')) > final_lsn:
                    break
                time.sleep(1)
            else:
                raise peer.PeerError('This copy has not replayed the OTS host\'s final changes')
        except (peer.PeerError, ValueError) as error:
            set_state(error=str(error)[:300])
            raise
        # Durable before PostgreSQL is asked, so a power loss is settled at boot.
        set_state(state='promoting', error=None)
        try:
            step(['docker', 'exec', '--user', 'postgres', DB_CONTAINER, 'pg_ctl', 'promote', '-W',
                  '-D', PGDATA_IN_CONTAINER], timeout=60)
        except peer.PeerError as error:
            print(f'OTS promote request uncertain: {error}', file=sys.stderr)
    if not settle_promotion():
        set_state(state='streaming', error='Promotion did not complete. This copy is still a standby.')
        raise peer.PeerError('Promotion did not complete')
    # Past this point the copy is the new primary. Never fall back to standby.
    # History first. Until promoted.json and OTS follow, status reports the
    # promotion as still in progress because the copy record says promoting.
    record_promotion(copy)
    private_json_write(PROMOTED, {'source': copy['source'], 'source_hostname': copy.get('source_hostname'),
                                  'final_lsn': final_lsn, 'at': int(time.time())})
    finish_promotion()


def record_promotion(copy):
    """Add this promotion to the permanent history if it is not there yet."""
    history = relay.read_record(HISTORY)
    entry = history.get(copy['source'])
    if isinstance(entry, dict) and entry.get('final_lsn') == int(copy['final_lsn']):
        return
    history[copy['source']] = {'final_lsn': int(copy['final_lsn']), 'hostname': copy.get('source_hostname'),
                               'ancestors': copy.get('ancestors', []), 'at': int(time.time())}
    private_json_write(HISTORY, history)


def finish_promotion():
    """Turn a promoted copy into the OTS host. Safe to repeat after a power loss."""
    if not relay.read_record(PROMOTED):
        return
    # Ordered so a power loss at any step still boots into OTS: before the
    # record is removed, the copy unit starts and calls back here. After it,
    # the enabled OTS unit's conditions pass.
    step(['systemctl', 'enable', replica.UNIT], timeout=30)
    REPLICA.unlink(missing_ok=True)
    FENCE.unlink(missing_ok=True)
    step(['systemctl', 'disable', COPY_UNIT, LINK_UNIT], timeout=30, check=False)
    try:
        # Starting OTS stops the conflicting copy unit and its standby.
        step(['systemctl', 'start', replica.UNIT], timeout=900)
        step(['systemctl', 'stop', LINK_UNIT], timeout=60, check=False)
    except peer.PeerError as error:
        promoted = relay.read_record(PROMOTED)
        promoted['error'] = str(error)[:300]
        private_json_write(PROMOTED, promoted)
        raise


def save_handover(**changes):
    """Persist the host's handover progress."""
    job = relay.read_record(HANDOVER)
    job.update(changes, updated=int(time.time()))
    private_json_write(HANDOVER, job)
    return job


def wait_for_copy(address, expect, done, seconds, arguments=None):
    """Poll the copy's authenticated status until done(status) is decided."""
    deadline = time.monotonic() + seconds
    status = {}
    while time.monotonic() < deadline:
        try:
            _, status = peer.call(address, 'status', arguments or {}, expect=expect, timeout=20)
        except peer.PeerError as error:
            status = {'state': 'unreachable', 'error': str(error)}
        outcome = done(status)
        if outcome is not None:
            return outcome, status
        time.sleep(3)
    return None, status


def resume_here():
    """Undo a handover the copy did not take: unfence and serve again."""
    FENCE.unlink(missing_ok=True)
    step(['systemctl', 'enable', replica.UNIT], timeout=30)
    # The unit may still be active with its application containers stopped.
    step(['systemctl', 'restart', replica.UNIT], timeout=900)
    save_handover(phase='resumed')


HANDOVER_LOCK = STATE / 'handover.lock'
# Phases before this radio fences itself. Without a live mover they were interrupted.
PRE_FENCE = ('quiescing', 'copying files')


def handover_running():
    """Return whether a move holds the handover lock on this radio."""
    import fcntl
    try:
        with open(HANDOVER_LOCK, 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    return False


def handover_view():
    """Return the move to show, marking an abandoned pre-fence move as interrupted."""
    job = relay.read_record(HANDOVER)
    phase = job.get('phase')
    if phase in (None, 'moved', 'resumed'):
        return None
    view = {key: job.get(key) for key in ('hostname', 'phase', 'error')}
    if not handover_running():
        if phase in PRE_FENCE:
            view['phase'] = 'interrupted'
        elif phase == 'promoting':
            # The request may or may not have reached the copy.
            view['phase'] = 'uncertain'
    return view


def promote_copy(radio_id):
    """Move the OTS service to a current copy. Run on the OTS host."""
    import fcntl
    with open(HANDOVER_LOCK, 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise peer.PeerError('A move of this service is already running') from error
        return move_service(radio_id)


def hand_over_final_state(address, expect):
    """Stop changes here and bring the copy to the final state. Return its digest and checkpoint."""
    # Stop taking changes. The database and relay keep serving the copy.
    step([*COMPOSE, 'stop', 'proxy', 'stream', 'parser', 'ots'], timeout=180)
    step(['python3', '/usr/local/bin/manet_tak_vip.py', 'release'], timeout=30, check=False)
    digest = files_digest()
    save_handover(phase='copying files', digest=digest)
    _, answer = peer.call(address, 'sync_files', {'digest': digest}, expect=expect)
    if 'error' in answer:
        raise peer.PeerError('The copy refused the final files: ' + str(answer['error']))
    outcome, status = wait_for_copy(address, expect, lambda status: None
                                    if status.get('files_digest') != digest
                                    else {'done': True, 'failed': False}.get(status.get('files_state')), 1800)
    if not outcome:
        raise peer.PeerError('The copy could not take the final files: '
                             + str(status.get('error') or status.get('state')))
    # A clean shutdown sends the final WAL, including its checkpoint, to the copy.
    step([*COMPOSE, 'stop', 'db'], timeout=180)
    described = replica.database(replica.volume_mountpoint())
    if described.get('cluster_state') != replica.SHUT_DOWN:
        raise peer.PeerError('This radio\'s database did not shut down cleanly')
    return digest, described['checkpoint_lsn']


def move_service(radio_id):
    """Run the move while the caller holds the handover lock."""
    copies = relay.read_record(REPLICAS)
    entry = copies.get(radio_id)
    view = {item['radio_id']: item for item in copies_status()}.get(radio_id, {})
    if not entry or not view.get('current'):
        raise peer.PeerError('That radio does not hold a current copy of this service')
    address, expect = entry['address'], {'radio_id': radio_id}
    _, status = peer.call(address, 'status', {}, expect=expect)
    if status.get('state') != 'streaming' or status.get('error'):
        raise peer.PeerError('The copy reports ' + str(status.get('error') or status.get('state'))
                             + '. Copy the service there again before moving it.')
    # An older OTS version cannot read a database that a newer one changed.
    if status.get('bundle') != replica.read_value(package.PACKAGE / package.BUNDLE):
        raise peer.PeerError('The two radios have different OpenTAKServer versions. '
                             'Update MANET and OpenTAKServer on both before moving the service.')
    save_handover(target=radio_id, hostname=entry['hostname'], address=address, phase='quiescing',
                  started=int(time.time()), error=None, client_sha256=entry.get('client_sha256'))
    try:
        digest, final_lsn = hand_over_final_state(address, expect)
    except Exception as error:
        # Nothing is fenced yet and the copy has not promoted: serve here again.
        message = str(error)[:300] or type(error).__name__
        save_handover(error=message)
        resume_here()
        raise peer.PeerError('The move stopped before the copy took over: ' + message) from error
    # Fence before asking the copy to promote. A lost reply then cannot leave two hosts.
    private_json_write(FENCE, {'promoted_to': radio_id, 'hostname': entry['hostname'],
                               'final_lsn': final_lsn, 'at': int(time.time())})
    step(['systemctl', 'disable', '--now', replica.UNIT], timeout=180, check=False)
    save_handover(phase='promoting', final_lsn=final_lsn)
    try:
        _, answer = peer.call(address, 'promote', {'final_lsn': final_lsn, 'digest': digest,
                                                   'ancestors': replica.predecessors()}, expect=expect)
    except peer.PeerError as error:
        save_handover(phase='uncertain', error=str(error)[:300])
        raise
    handle_refusal(answer)
    return settle_handover(1200, resend=False)


def handle_refusal(answer):
    """Handle a promotion refusal. Serve here again only if the copy says it is safe."""
    if answer.get('accepted') and 'error' not in answer:
        return
    if answer.get('safe_to_resume') is True:
        resume_here()
        raise peer.PeerError('The copy refused promotion: ' + str(answer.get('error')))
    save_handover(phase='uncertain', error=str(answer.get('error'))[:300])
    raise peer.PeerError('The copy cannot confirm the move: ' + str(answer.get('error'))
                         + '. This radio stays stopped.')


def promotion_outcome(status):
    """True once the copy took over, False if it is certainly still a standby, else None."""
    if status.get('state') in ('serving', 'moved_on'):
        return True
    if status.get('state') == 'streaming' and status.get('error') and status.get('safe_to_resume') is True:
        return False
    return None


def settle_handover(seconds=60, resend=True):
    """Wait for the copy's authenticated answer to a promotion and record it.

    The request is sent again first: it may never have reached the copy, and
    a copy that already promoted or is promoting just confirms.
    """
    job = relay.read_record(HANDOVER)
    radio_id, address = job['target'], job['address']
    if resend:
        try:
            _, answer = peer.call(address, 'promote', {'final_lsn': job['final_lsn'], 'digest': job['digest'],
                                                       'ancestors': replica.predecessors()},
                                  expect={'radio_id': radio_id})
        except peer.PeerError as error:
            save_handover(phase='uncertain', error=str(error)[:300])
            raise
        handle_refusal(answer)
    outcome, status = wait_for_copy(address, {'radio_id': radio_id}, promotion_outcome, seconds,
                                    {'final_lsn': job['final_lsn']})
    if outcome is False:
        # The copy stopped before promoting and is still a standby.
        resume_here()
        raise peer.PeerError('The copy could not promote: ' + str(status.get('error')))
    if outcome is None:
        save_handover(phase='uncertain', error=str(status.get('error') or status.get('state')))
        raise peer.PeerError('The copy has not confirmed that it serves OTS. This radio stays stopped.')
    def forget(copies):
        # Only the copy this move went to. A newer copy on that radio stays.
        if copies.get(radio_id, {}).get('client_sha256') == job.get('client_sha256'):
            copies.pop(radio_id, None)
    update_copies(forget)
    save_handover(phase='moved', error=None)
    return {'moved': True, 'hostname': job['hostname']}
