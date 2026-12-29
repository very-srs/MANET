"""Authenticate, carry and apply certificate-bound radio wipe orders."""

import hashlib
import json
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import time

from manet_admin import (AdminError, password_from_conf, private_json_write,
                         publisher_auth_cache, publisher_tag, verify_publisher_tag)
from manet_ap_mesh import locked
from manet_config_io import load_kv_file, read_json

ORDER = b'MANET radio wipe v1\0'
CONFIRMATION = b'MANET radio wiped v1\0'
CONFIRMATION_TYPE = 80
ORDER_LIMIT = 8
REVOKED_LIMIT = 64
ROSTER_LIMIT = 256
CARRY_SECONDS = 30 * 24 * 60 * 60
CHECKPOINT_SECONDS = 600
FINGERPRINT = re.compile(r'[0-9a-f]{32}')
ENTRY = re.compile(r'[0-9a-f]{96}')
ISSUER = Path('/etc/manet/tak-pki/issuer.pem')


def fingerprint_of_issuer(path=ISSUER):
    """Read the same DER SHA-256 prefix that the node managers announce."""
    try:
        der = ssl.PEM_cert_to_DER_cert(path.read_text())
    except FileNotFoundError:
        return ''
    return hashlib.sha256(der).hexdigest()[:32]


def fingerprint_list(entries):
    """Read a bounded list of fingerprints in oldest-first order."""
    if not isinstance(entries, list):
        return []
    return [fp for fp in entries if isinstance(fp, str) and FINGERPRINT.fullmatch(fp)][-REVOKED_LIMIT:]


def record(password, fingerprint, domain, salt=None):
    """Build a fingerprint, salt and tag with fixed 16-byte components."""
    if not FINGERPRINT.fullmatch(fingerprint):
        raise ValueError('Invalid radio certificate fingerprint')
    target = bytes.fromhex(fingerprint)
    salt = os.urandom(16) if salt is None else salt
    if len(salt) != 16:
        raise ValueError('Invalid publisher salt')
    return target + salt + publisher_tag(password, salt, domain + target)


def parse_wipe_entries(value):
    """Read the validated hex entries exposed by the registry."""
    return [entry for entry in value.split() if ENTRY.fullmatch(entry)][:ORDER_LIMIT]


def target_name(node):
    """Select the same display label a user sees for a radio."""
    for key in ('DEVICE_NAME', 'HOSTNAME'):
        name = node.get(key, '')
        if name.strip() and len(name) <= 253 and name.isprintable():
            return name.strip()
    return ''


def root_disk():
    """Resolve the directly attached whole disk backing the root filesystem."""
    device = os.stat('/').st_dev
    path = Path(f'/sys/dev/block/{os.major(device)}:{os.minor(device)}').resolve(strict=True)
    if (path / 'partition').exists():
        path = path.parent
    name = path.name
    if not re.fullmatch(r'(?:mmcblk[0-9]+|sd[a-z]+|nvme[0-9]+n[0-9]+)', name):
        raise ValueError('Root does not reside on a supported physical disk')
    return Path('/dev') / name, path


class WipeState:
    """Keep one transaction for live orders, receipt times and revocations."""

    def __init__(self, state=None, runtime=None, conf=None, issuer=None):
        """Use the installed or explicitly injected private state paths."""
        self.state = Path(state or os.environ.get('MANET_WIPE_STATE_DIR', '/var/lib/manet-radio-wipe'))
        self.runtime = Path(runtime or Path(os.environ.get('MANET_RUN_DIR', '/run')) / 'manet-radio-wipe')
        self.conf = Path(conf or os.environ.get('MANET_MESH_CONF', '/etc/mesh.conf'))
        self.issuer = Path(issuer or ISSUER)
        self.path = self.state / 'state.json'
        self.roster_path = self.runtime / 'roster.json'
        self.started = self.runtime / 'executor-queued'

    def read(self):
        """Read the last committed wipe transaction."""
        try:
            state = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}
        if not isinstance(state, dict):
            raise ValueError('Invalid radio wipe state')
        return state

    def snapshot(self):
        """Return durable orders, revocations and boot-clock accounting."""
        state = self.read()
        state.setdefault('orders', [])
        state.setdefault('revoked', [])
        state.setdefault('roster', {})
        return state

    def clock(self):
        """Read this boot's ID and running time, excluding suspended time."""
        return (Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                int(time.monotonic()))

    def elapsed(self, state, boot, seconds):
        """Recover elapsed runtime from the previous checkpoint across reboot."""
        previous = state.get('at', 0) if state.get('boot') == boot else 0
        return state.get('elapsed', 0) + max(0, seconds - previous)

    def checkpoint(self, state, boot, seconds, elapsed):
        """Write the current clock, order list and any observations atomically."""
        state.update(boot=boot, at=seconds, elapsed=elapsed)
        state['roster'] = self.roster(state)
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        private_json_write(self.path, state)

    def roster(self, state):
        """Read the live discovery roster or the previous boot's checkpoint."""
        return read_json(self.roster_path) if self.roster_path.exists() else dict(state.get('roster', {}))

    def update_roster(self, state, nodes):
        """Remember recent radio names even after Alfred forgets their records."""
        roster = self.roster(state)
        new = dict(roster)
        for node in nodes:
            fp = node.get('RADIO_CERT_FP', '')
            name = target_name(node)
            seen = node.get('LAST_REGISTRY_UPDATE', '')
            age = node.get('OBSERVED_AGE_SECONDS', '')
            if FINGERPRINT.fullmatch(fp) and name and seen.isdecimal() and age.isdecimal():
                at = int(seen) - int(age)
                if fp not in new or at >= new[fp]['last_seen']:
                    new[fp] = {'name': name, 'last_seen': at}
        newest = dict(sorted(new.items(), key=lambda item: item[1]['last_seen'])[-ROSTER_LIMIT:])
        if newest != roster:
            private_json_write(self.roster_path, newest)

    def targets(self, state):
        """Offer remembered certificates and the local issuer even before discovery."""
        roster = self.roster(state)
        own = fingerprint_of_issuer(self.issuer)
        if own:
            conf = load_kv_file(self.conf)
            name = target_name({'DEVICE_NAME': conf.get('device_name', ''), 'HOSTNAME': socket.gethostname()})
            roster[own] = {'name': name, 'last_seen': int(time.time())}
        return own, roster

    def live(self, state, elapsed):
        """Return orders still within their independently measured carry window."""
        return [order for order in state['orders'] if elapsed - order['first'] < CARRY_SECONDS]

    def view(self):
        """Build the admin list from current orders and observed radio hints."""
        state = self.snapshot()
        own, roster = self.targets(state)
        boot, seconds = self.clock()
        orders = self.live(state, self.elapsed(state, boot, seconds))
        revoked = set(state['revoked'])
        return {
            'radios': [{'fingerprint': fp, **radio, 'local': fp == own}
                       for fp, radio in sorted(roster.items(), key=lambda item: item[1]['name'].casefold())
                       if fp not in revoked],
            'orders': [{'fingerprint': entry['wire'][:32],
                        'name': entry.get('name') or roster.get(entry['wire'][:32], {}).get('name', ''),
                        'confirmed_at': entry.get('confirmed_at')} for entry in orders],
            'oldest': orders[0]['wire'][:32] if len(orders) == ORDER_LIMIT else '',
        }

    def remember(self, state, wire, elapsed, name=''):
        """Append an authenticated order and retire the oldest when full."""
        state['orders'].append({'wire': wire, 'first': elapsed, 'name': name})
        state['orders'] = state['orders'][-ORDER_LIMIT:]
        state['revoked'] = (state['revoked'] + [wire[:32]])[-REVOKED_LIMIT:]

    def queue_executor(self, state, own):
        """Start the one-shot executor for the local certificate once per boot."""
        if not own or self.started.exists() or not any(
                entry['wire'][:32] == own for entry in state['orders']):
            return
        disk, _ = root_disk()
        subprocess.run(['systemctl', 'start', '--no-block', f'manet-radio-wipe@{disk.name}.service'],
                       check=True, timeout=5)
        self.started.touch(mode=0o600)

    def issue(self, fingerprint, name, replace_oldest):
        """Resolve and confirm the selected radio again under the order lock."""
        if not isinstance(fingerprint, str) or not FINGERPRINT.fullmatch(fingerprint):
            raise ValueError('Select a radio certificate')
        if not isinstance(name, str) or not isinstance(replace_oldest, str):
            raise ValueError('Confirm the selected radio by name')
        self.runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
        with locked(self.runtime / 'state.lock'):
            state = self.snapshot()
            own, roster = self.targets(state)
            selected = roster.get(fingerprint)
            if not selected or not name or name != selected['name']:
                raise ValueError('Type the selected radio’s name exactly')
            if fingerprint in state['revoked']:
                raise ValueError('An order has already been issued for this certificate')
            boot, seconds = self.clock()
            elapsed = self.elapsed(state, boot, seconds)
            state['orders'] = self.live(state, elapsed)
            if len(state['orders']) == ORDER_LIMIT and replace_oldest != state['orders'][0]['wire'][:32]:
                raise ValueError('Confirm the current oldest order will be dropped, then retry')
            password = password_from_conf(self.conf)
            self.remember(state, record(password, fingerprint, ORDER).hex(), elapsed, name)
            self.checkpoint(state, boot, seconds, elapsed)
            self.queue_executor(state, own)

    def observe(self, nodes, confirmation_records):
        """Verify telemetry in the registry refresh and apply accepted orders."""
        orders = {entry for node in nodes for entry in parse_wipe_entries(node.get('RADIO_WIPE', ''))}
        confirmations = {entry for node in nodes for entry in parse_wipe_entries(node.get('RADIO_WIPED', ''))}
        for frame in confirmation_records:
            orders.update(parse_wipe_entries(frame.get('RADIO_WIPE', '')))
            confirmations.update(parse_wipe_entries(frame.get('RADIO_WIPED', '')))
        if not orders and not confirmations and not self.path.exists() and not any(
                node.get('RADIO_CERT_FP') for node in nodes):
            return
        self.runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
        with locked(self.runtime / 'state.lock'):
            state = self.snapshot()
            boot, seconds = self.clock()
            elapsed = self.elapsed(state, boot, seconds)
            live = self.live(state, elapsed)
            changed = live != state['orders']
            state['orders'] = live
            self.update_roster(state, nodes)
            targets = self.roster(state)
            own = ''
            if orders or state['orders']:
                own = fingerprint_of_issuer(self.issuer)
            if orders or confirmations:
                try:
                    password = password_from_conf(self.conf)
                except (AdminError, FileNotFoundError):
                    pass
                else:
                    changed |= self.accept(state, orders, confirmations, password, own, elapsed, targets)
            needs_checkpoint = state['orders'] or targets != state['roster']
            checkpoint_due = state.get('boot') != boot or seconds - state.get('at', 0) >= CHECKPOINT_SECONDS
            if changed or (needs_checkpoint and checkpoint_due):
                self.checkpoint(state, boot, seconds, elapsed)
            self.queue_executor(state, own)

    def accept(self, state, orders, confirmations, password, own, elapsed, targets):
        """Deduplicate before authentication and bound new KDF work per refresh."""
        changed = False
        with publisher_auth_cache(self.runtime / 'auth' / 'auth.json', password) as cache:
            seen = cache['seen']
            remaining = 16

            def verify(wire, domain):
                nonlocal remaining
                raw = bytes.fromhex(wire)
                statement = domain + raw[:16]
                key = hashlib.sha256(raw[16:] + statement).hexdigest()
                if key not in seen:
                    if not remaining:
                        return False
                    remaining -= 1
                return verify_publisher_tag(password, statement, raw[16:], seen)

            revoked = set(state['revoked'])
            # Give this radio's order first use of the verification budget.
            accepted = []
            for wire in sorted(orders, key=lambda wire: (wire[:32] != own, wire)):
                if wire[:32] not in revoked and verify(wire, ORDER):
                    accepted.append(wire)
                    revoked.add(wire[:32])
            # Adopt our own order last so a large snapshot cannot evict it.
            for wire in sorted(accepted, key=lambda wire: wire[:32] == own):
                self.remember(state, wire, elapsed, targets.get(wire[:32], {}).get('name', ''))
                changed = True
            pending = {entry['wire'][:32]: entry for entry in state['orders']
                       if 'confirmation' not in entry}
            for wire in sorted(confirmations):
                if wire[:32] in pending and verify(wire, CONFIRMATION):
                    entry = pending.pop(wire[:32])
                    entry.update(confirmation=wire, confirmed_at=int(time.time()))
                    changed = True
        return changed


def revoked_fingerprints():
    """Read local revocations for a new peer exchange or trust update."""
    return fingerprint_list(WipeState().read().get('revoked', []))


def add_telemetry(telemetry):
    """Attach carried wipe orders and receipts to normal telemetry."""
    state = WipeState()
    snapshot = state.snapshot()
    if not snapshot['orders']:
        return
    boot, seconds = state.clock()
    for order in state.live(snapshot, state.elapsed(snapshot, boot, seconds)):
        telemetry.radio_wipe.append(bytes.fromhex(order['wire']))
        if 'confirmation' in order:
            telemetry.radio_wiped.append(bytes.fromhex(order['confirmation']))
