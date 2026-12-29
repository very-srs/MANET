"""Learn the public radio certificates needed to verify ATAK phone leaves."""

from collections import defaultdict, deque
import fcntl
import ipaddress
import re
from pathlib import Path
import subprocess
import sys
import threading
import time

from manet_admin import private_json_write
from manet_config_io import atomic_write, load_kv_file, read_json
import manet_ots_peer as peer
from manet_registry import node_state, parse_registry
from manet_radio_wipe import REVOKED_LIMIT, fingerprint_list, revoked_fingerprints


TRUST = Path('app/phone-trust')
RELOAD_PENDING = '.phone-trust-reload'
REVOKE_PENDING = '.phone-trust-revoke'
REVOKED = TRUST / 'revoked.json'
# nginx advertises these subject names in its TLS CertificateRequest.
# With the fixed radio subject format, 1,024 names fit in its 64 KiB list.
MAX_RADIOS = 1024
HASH = re.compile(r'[0-9a-f]{8}')
HASHED_CERT = re.compile(r'[0-9a-f]{8}\.[0-9]+')
FINGERPRINT = re.compile(r'[0-9a-f]{32}')
REGISTRY = Path('/run/mesh_node_registry')
MESH_CONF = Path('/etc/mesh.conf')
FETCHES_PER_PASS = 4
RETRY_MIN = 30
RETRY_MAX = 3600
RELOAD_PROXY = ['docker', 'exec', 'manet-ots-proxy-1', 'nginx', '-s', 'reload']
RESTART_STREAM = ['docker', 'restart', '--time', '5', 'manet-ots-stream-1']


issuer_fingerprint = peer.issuer_fingerprint


def subject_hash(pem):
    """Use the same canonical subject hash as OpenSSL's CA directory lookup."""
    result = subprocess.run(['openssl', 'x509', '-noout', '-subject_hash'],
                            input=pem, capture_output=True, check=True, timeout=5)
    value = result.stdout.decode('ascii').strip()
    if not HASH.fullmatch(value):
        raise peer.PeerError('OpenSSL returned an invalid certificate subject hash')
    return value


def read_issuers(directory, root):
    """Read the bounded set of certificates kept by the OTS service."""
    entries = {}
    for path in sorted(directory.iterdir(), key=lambda path: (
            path.name.split('.')[0], int(path.suffix[1:]) if HASHED_CERT.fullmatch(path.name) else 0)):
        if not HASHED_CERT.fullmatch(path.name):
            continue
        if len(entries) >= MAX_RADIOS or not path.is_file() or path.is_symlink():
            raise peer.PeerError('Invalid or full OTS phone issuer directory')
        with path.open('rb') as source:
            data = source.read(peer.MAX_CHAIN + 1)
        # Already-stored issuers may expire. TLS checks validity when used.
        known_id, known_cert = peer.verify_radio(data.decode('ascii'), root, check_time=False)
        if known_id in entries and known_cert == entries[known_id][1]:
            # A crash can leave the old filename during hash-slot compaction.
            continue
        if known_id in entries:
            raise peer.PeerError('Duplicate OTS phone issuer')
        entries[known_id] = (path, known_cert)
    return entries


def carried_revocations(state):
    """Return the host's copied revocations together with this radio's set."""
    stored = fingerprint_list(read_json(state / REVOKED).get('fingerprints'))
    local = revoked_fingerprints()
    return stored, list(dict.fromkeys([fp for fp in stored if fp not in local] + local))[-REVOKED_LIMIT:]


def write_bundle(directory, root, entries, pending=None):
    """Replace the root-plus-issuers bundle atomically when trust changes."""
    from cryptography.hazmat.primitives.serialization import Encoding

    bundle = directory.parent / 'clients.pem'
    data = root.public_bytes(Encoding.PEM) + b''.join(
        entries[key][1].public_bytes(Encoding.PEM) for key in sorted(entries))
    try:
        with bundle.open('rb') as source:
            previous = source.read(len(data) + 1)
    except FileNotFoundError:
        previous = None
    if data != previous:
        if pending is not None and not pending.exists():
            atomic_write(pending, '', mode=0o600)
        atomic_write(bundle, data, mode=0o644)


def apply_revocations(state, root, *, running=False, copy_removal=None):
    """Prune both trust stores, then repair live processes and remove revoked copies."""
    from cryptography.hazmat.primitives.serialization import Encoding

    stored, revoked = carried_revocations(state)
    directory = state / TRUST / 'issuers'
    marker = state / REVOKE_PENDING
    if not revoked and not marker.exists():
        return
    directory.mkdir(mode=0o755, parents=True, exist_ok=True)
    entries = read_issuers(directory, root)
    removed = {key for key, (_, cert) in entries.items() if issuer_fingerprint(cert) in revoked}
    ids = set(read_json(marker).get('radio_ids', [])) | removed
    if stored != revoked or removed or marker.exists():
        if running or ids:
            private_json_write(marker, {'radio_ids': sorted(ids)})
        if stored != revoked:
            private_json_write(state / REVOKED, {'fingerprints': revoked})
        entries = {key: item for key, item in entries.items() if key not in removed}
        write_bundle(directory, root, entries)
        if removed or marker.exists():
            # OpenSSL stops at the first gap in a subject's numbered hash files.
            groups = defaultdict(list)
            for path, cert in entries.values():
                name, number = path.name.split('.')
                groups[name].append((int(number), path, cert))
            keep = set()
            for name, group in groups.items():
                for index, (_, path, cert) in enumerate(sorted(group)):
                    target = directory / f'{name}.{index}'
                    if target != path:
                        atomic_write(target, cert.public_bytes(Encoding.PEM), mode=0o644)
                    keep.add(target)
            for path in directory.iterdir():
                if HASHED_CERT.fullmatch(path.name) and path not in keep:
                    path.unlink()
    try:
        if running and marker.exists():
            try:
                subprocess.run(RELOAD_PROXY, capture_output=True, check=True, timeout=5)
            finally:
                subprocess.run(RESTART_STREAM, capture_output=True, check=True, timeout=30)
            (state / RELOAD_PENDING).unlink(missing_ok=True)
    finally:
        if copy_removal is not None:
            copy_removal(set(revoked), ids)
    if running or not ids:
        marker.unlink(missing_ok=True)


def store_radio(state, root, radio_id, chain, *, reload_proxy=False):
    """Update the hashed issuer directory and nginx bundle under the caller's lock."""
    from cryptography.hazmat.primitives.serialization import Encoding

    cert_id, certificate = peer.verify_radio(chain, root)
    if cert_id != radio_id:
        raise peer.PeerError('The phone issuer does not match the proven radio')
    if issuer_fingerprint(certificate) in carried_revocations(state)[1]:
        raise peer.PeerError('The phone issuer has been revoked')
    pem = certificate.public_bytes(Encoding.PEM)
    directory = state / TRUST / 'issuers'
    directory.mkdir(mode=0o755, parents=True, exist_ok=True)
    entries = read_issuers(directory, root)

    if radio_id in entries:
        location, previous = entries[radio_id]
    else:
        if len(entries) >= MAX_RADIOS:
            raise peer.PeerError('OTS phone issuer directory is full')
        name = subject_hash(pem)
        used = {path.name for path, _ in entries.values()}
        suffix = 0
        while f'{name}.{suffix}' in used:
            suffix += 1
        location, previous = directory / f'{name}.{suffix}', None
    pending = state / RELOAD_PENDING
    if certificate != previous:
        if reload_proxy:
            atomic_write(pending, '', mode=0o600)
        atomic_write(location, pem, mode=0o644)
    entries[radio_id] = (location, certificate)

    write_bundle(directory, root, entries, pending if reload_proxy else None)
    if reload_proxy and pending.exists():
        subprocess.run(RELOAD_PROXY, capture_output=True, check=True, timeout=5)
    # On startup nginx will read the bundle as part of starting.
    pending.unlink(missing_ok=True)
    return issuer_fingerprint(certificate)


def file_change_stamp(path):
    """Detect both atomic replacements and in-place writes."""
    try:
        info = path.stat()
        return info.st_ino, info.st_mtime_ns, info.st_ctime_ns
    except FileNotFoundError:
        return None


def store_on_host(radio, issuer, host_stamp):
    """Keep issuer writes out of the app tree while a move takes its final copy."""
    from manet_ots_copy import HANDOVER_LOCK, state_lock
    from manet_ots_replica import STATE, VIP

    with HANDOVER_LOCK.open('a') as handover:
        fcntl.flock(handover, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with state_lock('phone-trust.lock'):
            if file_change_stamp(VIP) != host_stamp:
                raise peer.PeerError('OpenTAKServer is no longer serving on this radio')
            return store_radio(STATE, radio.root, issuer.radio_id, issuer.chain, reload_proxy=True)


class PhoneIssuerFetch:
    """Learn issuers on the active OTS host from Alfred identity hints."""

    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.host_stamp = None
        self.registry_stamp = None
        self.revocation_stamp = None
        self.issuer_stamp = None
        self.known = {}
        self.queued = deque()
        self.retry = {}
        self.next_retry = float('inf')
        self.resume_at = 0

    def kick(self):
        """Start a single background pass from mesh-status's existing tick."""
        from manet_ots_replica import VIP

        with self.lock:
            if self.running:
                return
            try:
                host_stamp = file_change_stamp(VIP)
                if host_stamp is None:
                    return
                registry_stamp = file_change_stamp(REGISTRY)
                revocation_stamp = tuple(revoked_fingerprints())
            except (OSError, ValueError):
                return
            now = time.monotonic()
            scan = (host_stamp != self.host_stamp or registry_stamp != self.registry_stamp
                    or revocation_stamp != self.revocation_stamp
                    or now >= self.next_retry)
            if now < self.resume_at or not (scan or self.queued):
                return
            self.running = True
            try:
                threading.Thread(target=self.fetch, args=(host_stamp, registry_stamp, scan),
                                 daemon=True).start()
            except RuntimeError:
                self.running = False

    def scan(self, radio, network):
        """Queue active, in-subnet peers with missing issuers and expired backoffs."""
        queued = deque()
        own = radio.bridge_mac.replace(':', '')
        from manet_ots_replica import STATE
        known = set(self.known.values()) | set(carried_revocations(STATE)[1])
        now = time.monotonic()
        self.next_retry = float('inf')
        expired = {mac for mac, (deadline, _) in self.retry.items() if deadline <= now}
        for node_id, node in parse_registry(REGISTRY).items():
            announced = node.get('RADIO_CERT_FP', '')
            if node_id.lower() == own or node_state(node) != 'ACTIVE' or not FINGERPRINT.fullmatch(announced):
                continue
            try:
                address, expect = peer.registry_destination(node_id, node)
            except ValueError:
                continue
            mac = expect.get('bridge_mac')
            if not mac or ipaddress.IPv4Address(address) not in network:
                continue
            if announced in known:
                self.retry.pop(mac, None)
                continue
            expired.discard(mac)
            deadline, _ = self.retry.get(mac, (0, 0))
            if deadline > now:
                self.next_retry = min(self.next_retry, deadline)
            else:
                queued.append((node, address, expect, announced))
        for mac in expired:
            self.retry.pop(mac, None)
        self.queued = queued

    def back_off(self, mac):
        """Record a failed attempt with a bounded per-radio retry table."""
        _, previous = self.retry.get(mac, (0, 0))
        if mac not in self.retry and len(self.retry) >= MAX_RADIOS:
            oldest = min(self.retry, key=lambda tracked: self.retry[tracked][0])
            del self.retry[oldest]
        delay = min(RETRY_MAX, max(RETRY_MIN, previous * 2))
        deadline = time.monotonic() + delay
        self.retry[mac] = (deadline, delay)
        self.next_retry = min(self.next_retry, deadline)

    def fetch(self, host_stamp, registry_stamp, scan):
        """Run at most four hello exchanges and store their proven issuers."""
        from manet_ots_copy import HANDOVER_LOCK, remove_revoked_copies, state_lock
        from manet_ots_replica import STATE, VIP

        try:
            if file_change_stamp(VIP) != host_stamp:
                return
            radio = peer.load_radio()
            network = ipaddress.IPv4Network(load_kv_file(MESH_CONF).get('ipv4_network', ''), strict=False)
            revocation_stamp = tuple(revoked_fingerprints())
            if revocation_stamp or (STATE / REVOKED).exists() or (STATE / REVOKE_PENDING).exists():
                with HANDOVER_LOCK.open('a') as handover:
                    fcntl.flock(handover, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    with state_lock('phone-trust.lock'):
                        if file_change_stamp(VIP) != host_stamp:
                            return
                        apply_revocations(STATE, radio.root, running=True, copy_removal=remove_revoked_copies)
            # Repair a bundle write or nginx reload even when its issuer is already stored.
            if (STATE / RELOAD_PENDING).exists():
                store_on_host(radio, radio, host_stamp)
            directory = STATE / TRUST / 'issuers'
            stamp = file_change_stamp(directory)
            if stamp != self.issuer_stamp or host_stamp != self.host_stamp:
                entries = read_issuers(directory, radio.root) if stamp is not None else {}
                self.known = {key: issuer_fingerprint(cert) for key, (_, cert) in entries.items()}
                self.issuer_stamp = stamp
            if scan:
                self.scan(radio, network)
                self.host_stamp = host_stamp
                self.registry_stamp = registry_stamp
                self.revocation_stamp = revocation_stamp
            known = set(self.known.values())
            attempts = 0
            while self.queued and attempts < FETCHES_PER_PASS:
                if file_change_stamp(VIP) != host_stamp:
                    return
                node, address, expect, announced = self.queued.popleft()
                mac = expect['bridge_mac']
                now = time.monotonic()
                if (announced in known or announced in carried_revocations(STATE)[1]
                        or node_state(node) != 'ACTIVE'
                        or ipaddress.IPv4Address(address) not in network
                        or self.retry.get(mac, (0, 0))[0] > now):
                    continue
                # Never discard an unexpired backoff to admit a new MAC.
                if mac not in self.retry and len(self.retry) >= MAX_RADIOS:
                    earliest = min(deadline for deadline, _ in self.retry.values())
                    if earliest > now:
                        self.next_retry = min(self.next_retry, earliest)
                        continue
                attempts += 1
                try:
                    found = peer.fetch_radio(address, radio=radio, expect=expect)
                    actual = store_on_host(radio, found, host_stamp)
                    self.known[found.radio_id] = actual
                    known = set(self.known.values())
                    if actual != announced:
                        raise peer.PeerError('Proven certificate differs from announced fingerprint')
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    self.back_off(mac)
                    print(f'OTS phone issuer fetch from {mac} failed: {error}', file=sys.stderr)
                else:
                    self.retry.pop(mac, None)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            self.resume_at = time.monotonic() + RETRY_MIN
            self.next_retry = min(self.next_retry, self.resume_at)
            print(f'OTS phone issuer fetch deferred: {error}', file=sys.stderr)
        finally:
            with self.lock:
                self.running = False


fetcher = PhoneIssuerFetch()
