"""Password-authenticated, encrypted Alfred control messages.

Status/telemetry remains public. Control, cancellation and ACK messages use
AES-256-GCM with a scrypt key derived from the shared *admin* password. No mesh
SAE/AP key fallback is allowed. Persistent receive state prevents an applied
or cancelled command from becoming new again after reboot or rollback.
"""

import base64
from contextlib import contextmanager, nullcontext
from collections import OrderedDict
from dataclasses import dataclass
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import threading
import time
from manet_admin_limits import ReceiveLimits
import manet_clock


MESH_CONF = '/etc/mesh.conf'
STATE_DIR = '/var/lib/manet-admin'
CONFIG_ACK_TYPE = 73
# Alfred type IDs restrict each authenticated payload to its protocol role.
KINDS = {70: {'mesh_config', 'mesh_config_cancel'},
         71: {'radio_state', 'radio_cancel'},
         72: {'radio_ack'}, 73: {'config_ack'},
         74: {'acs_state'}, 75: {'acs_helper'}}
# 78/79 travel only over the radio-to-radio OTS replication connection.
CHALLENGE_KINDS = {76: {'acs_probe'}, 77: {'acs_probe_reply'},
                   78: {'ots_peer_request'}, 79: {'ots_peer_reply'}}
MAX_MESSAGE_BYTES = 16384
MAX_AGE_SECONDS = 900
# Message IDs voided by a clock jump, per control channel. Alfred keeps one
# record per publisher, so this bounds a mesh of many more nodes than it holds.
MAX_VOIDED = 256
FUTURE_SKEW_SECONDS = 60
ENVELOPE_KIND = 'manet_admin_v1'


class AdminError(ValueError):
    """Reject unavailable credentials or invalid admin control state."""
    pass


def clock_ready():
    """Check the local marker for initial verified time synchronization."""
    directory = os.environ.get('MANET_TIME_RUN_DIR', os.environ.get('MANET_ACS_RUN_DIR', '/run'))
    return (Path(directory) / 'initial_time_synced').is_file()


def require_clock():
    """Refuse timed control until the local clock is marked ready."""
    if not clock_ready():
        raise AdminError('Waiting for initial GPS/NTP synchronization before timed mesh control')


def password_from_conf(path=MESH_CONF):
    """Read the admin password and reject missing credentials."""
    password = ''
    with open(path) as source:
        for line in source:
            key, sep, value = line.partition('=')
            if sep and key.strip() == 'admin_password':
                password = value.strip().strip('\"\'')
    if not password:
        raise AdminError('No admin_password configured; admin control is disabled')
    return password


def private_json_write(path, value):
    """Write atomic, owner-only staging/security state. Never log contents."""
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as target:
            json.dump(value, target, separators=(',', ':'), allow_nan=False)
            target.flush()
            os.fsync(target.fileno())
        # Flush contents before replacement and persist the directory entry.
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _read_json(path):
    """Read persistent object state, returning empty state if absent."""
    try:
        with open(path) as source:
            value = json.load(source)
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise AdminError('Invalid persistent admin state')
    return value


def _b64(data):
    """Encode bytes as printable base64 for the Alfred envelope."""
    return base64.b64encode(data).decode('ascii')


def _unb64(text, length=None):
    """Decode a bounded base64 field and enforce its optional byte length."""
    if not isinstance(text, str) or len(text) > MAX_MESSAGE_BYTES * 2:
        raise AdminError('Invalid encrypted message field')
    data = base64.b64decode(text, validate=True)
    if length is not None and len(data) != length:
        raise AdminError('Invalid encrypted message field length')
    return data


_KEYS = OrderedDict()
_KEY_LOCK = threading.RLock()


def derive_publisher_key(password, salt):
    """Derive a publisher key with scrypt and a random publisher salt."""
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    # The KDF uses 32 MiB. Callers choose how to cache its output.
    return Scrypt(salt=b'MANET admin v1\0' + salt, length=32,
                  n=2**15, r=8, p=1).derive(password.encode('utf-8'))


def _derive_key(password, salt, guard=nullcontext):
    """Derive or reuse a password key in process memory."""
    with _KEY_LOCK:
        cache_key = (password, salt)
        if cache_key in _KEYS:
            _KEYS.move_to_end(cache_key)
            return _KEYS[cache_key]
        with guard():
            key = derive_publisher_key(password, salt)
        _KEYS[cache_key] = key
        # Access order evicts the least recently accessed key at capacity.
        while len(_KEYS) > 64:
            _KEYS.popitem(last=False)
        return key


def publisher_tag(password, salt, statement, derive=_derive_key):
    """Authenticate a domain-separated statement with a 16-byte publisher salt."""
    return publisher_mac(derive(password, salt), statement)


def publisher_mac(key, statement):
    """Return the truncated HMAC of a domain-separated statement."""
    return hmac.digest(key, statement, 'sha256')[:16]


def verify_publisher_tag(password, statement, signed, seen, *, derive=_derive_key):
    """Cache only bounded verification results. Publisher keys stay in memory."""
    if len(signed) != 32:
        return False
    fingerprint = hashlib.sha256(signed + statement).hexdigest()
    if fingerprint not in seen:
        seen[fingerprint] = hmac.compare_digest(
            publisher_tag(password, signed[:16], statement, derive), signed[16:])
        if len(seen) > 1024:
            del seen[next(iter(seen))]
    return seen[fingerprint]


@contextmanager
def publisher_auth_cache(path, password):
    """Share a password-scoped, owner-only tag result cache in the runtime directory."""
    from manet_ap_mesh import locked
    from manet_config_io import read_json

    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with locked(path.with_name('lock')):
        state = read_json(path)
        if 'key' in state:
            path.unlink()
            state = {}
        before = json.dumps(state)
        token = state.get('token') or os.urandom(16).hex()
        identity = hmac.digest(bytes.fromhex(token), password.encode('utf-8'), 'sha256').hex()
        if identity != state.get('identity'):
            state = {'token': token, 'identity': identity, 'seen': {}}
        yield state
        if json.dumps(state) != before:
            private_json_write(path, state)


@dataclass(frozen=True)
class Message:
    """Hold an authenticated payload with its timestamp and message ID."""
    payload: dict
    sent_ns: int
    message_id: str

    @property
    def order(self):
        """Return the timestamp and ID pair used to order control messages."""
        return [self.sent_ns, self.message_id]


class AdminTransport:
    """Encrypt Alfred control messages and persist receive progress."""
    def __init__(self, conf=MESH_CONF, state_dir=STATE_DIR):
        """Select credential, persistent state and receive-limit paths."""
        self.conf = conf
        self.state_dir = Path(state_dir)
        directory = (Path('/run/manet-admin-receive') if self.state_dir == Path(STATE_DIR)
                     else self.state_dir / 'receive-limits')
        self.receive_limits = ReceiveLimits(directory)

    @contextmanager
    def _locked(self):
        """Serialize persistent sender and receiver updates across processes."""
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.state_dir.chmod(0o700)
        fd = os.open(self.state_dir / '.lock', os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, 'w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def seal(self, type_id, payload):
        """Encrypt a timed payload after reserving its persistent timestamp."""
        require_clock()
        if payload.get('kind') not in KINDS.get(type_id, set()):
            raise AdminError('Wrong admin message kind for Alfred type')
        password = password_from_conf(self.conf)
        with self._locked():
            path = self.state_dir / 'sender.json'
            sender = _read_json(path)
            salt = _unb64(sender['salt'], 16) if sender else os.urandom(16)
            received = self._received(type_id)
            clock = manet_clock.epoch_id()
            if _jumped(sender.get('clock'), clock):
                sender.pop('sent_ns', None)  # History from the old timeline.
            now = time.time_ns()
            # Nanosecond timestamps advance beyond both local send history and
            # the latest accepted command, even after a small backward step.
            sent_ns = max(now, int(sender.get('sent_ns', 0)) + 1,
                          int(received.get('order', [0])[0]) + 1)
            if sent_ns > now + FUTURE_SKEW_SECONDS * 10**9:
                raise AdminError('Clock behind admin history; synchronize time before changing settings')
            private_json_write(path, {'salt': _b64(salt), 'sent_ns': sent_ns, 'clock': clock})
        return self._encrypt(type_id, payload, password, salt, sent_ns)

    def seal_challenge(self, type_id, payload):
        """Clock-independent messages requiring a caller-bound nonce.

        This has separate salt state and never advances timed sender/replay
        history. No Alfred command can use this transport. OTS replication
        requests (78) must carry the receiving radio's fresh connection nonce.
        """
        if payload.get('kind') not in CHALLENGE_KINDS.get(type_id, set()):
            raise AdminError('Wrong bootstrap message kind for Alfred type')
        password = password_from_conf(self.conf)
        with self._locked():
            path = self.state_dir / 'bootstrap-sender.json'
            sender = _read_json(path)
            salt = _unb64(sender['salt'], 16) if sender else os.urandom(16)
            if not sender:
                private_json_write(path, {'salt': _b64(salt)})
        return self._encrypt(type_id, payload, password, salt, 0)

    @staticmethod
    def _encrypt(type_id, payload, password, salt, sent_ns):
        """Bind an encrypted payload to its Alfred channel with fresh IDs."""
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        body = json.dumps({'payload': payload, 'sent_ns': sent_ns,
                           'message_id': secrets.token_hex(16)},
                          separators=(',', ':'), allow_nan=False).encode()
        if len(body) > MAX_MESSAGE_BYTES:
            raise AdminError('Admin message too large')
        # A fresh 96-bit GCM nonce permits reuse of the publisher's salt/key.
        # Authenticated channel text prevents moving ciphertext between types.
        nonce = os.urandom(12)
        ciphertext = AESGCM(_derive_key(password, salt)).encrypt(
            nonce, body, f'MANET admin v1 Alfred {type_id}'.encode())
        return {'kind': ENVELOPE_KIND, 'salt': _b64(salt),
                'nonce': _b64(nonce), 'ciphertext': _b64(ciphertext)}

    def open(self, type_id, envelope):
        """Authenticate a timed message and enforce its clock window."""
        require_clock()
        return self._fresh(self._decrypt(type_id, envelope, KINDS))

    @staticmethod
    def _fresh(message):
        """Accept at most 15 minutes of age or 60 seconds of future clock skew."""
        age = (time.time_ns() - message.sent_ns) / 10**9
        if not -FUTURE_SKEW_SECONDS <= age <= MAX_AGE_SECONDS:
            raise AdminError('Expired admin message or clocks out of sync')
        return message

    def open_challenge(self, type_id, envelope):
        """Authenticate type 76/77 only. Freshness requires the caller's nonce."""
        message = self._decrypt(type_id, envelope, CHALLENGE_KINDS)
        if message.sent_ns != 0:
            raise AdminError('Invalid bootstrap timestamp')
        return message

    def _decrypt(self, type_id, envelope, kinds):
        """Validate and authenticate an envelope within receive limits."""
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        if not isinstance(envelope, dict) or envelope.get('kind') != ENVELOPE_KIND:
            raise AdminError('Unsigned admin message')
        if type_id not in kinds:
            raise AdminError('Unknown admin channel')
        salt = _unb64(envelope.get('salt'), 16)
        nonce = _unb64(envelope.get('nonce'), 12)
        ciphertext = _unb64(envelope.get('ciphertext'))
        # GCM appends a 16-byte authentication tag to the bounded plaintext.
        if not 16 <= len(ciphertext) <= MAX_MESSAGE_BYTES + 16:
            raise AdminError('Invalid admin ciphertext length')
        password = password_from_conf(self.conf)
        metadata = os.stat(self.conf)
        # Never cache a rejection by salt or sender. A forged ciphertext can
        # reuse a legitimate salt. Bind to the exact envelope and credential
        # file generation, without persisting a password verifier or key.
        generation = f'{os.path.realpath(self.conf)}:{metadata.st_ino}:{metadata.st_mtime_ns}:{metadata.st_ctime_ns}'
        salt_identity = hashlib.sha256(generation.encode() + salt).hexdigest()
        fingerprint = hashlib.sha256(generation.encode() + bytes([type_id]) + salt + nonce + ciphertext).hexdigest()
        if self.receive_limits.rejected(fingerprint):
            raise InvalidTag
        try:
            guard = lambda: self.receive_limits.derivation(salt_identity)
            plaintext = AESGCM(_derive_key(password, salt, guard)).decrypt(
                nonce, ciphertext, f'MANET admin v1 Alfred {type_id}'.encode())
        except InvalidTag:
            self.receive_limits.reject(fingerprint)
            raise
        body = json.loads(plaintext)
        payload, sent_ns, message_id = body['payload'], body['sent_ns'], body['message_id']
        # Message IDs are 16 random bytes encoded as 32 lowercase hex digits.
        if (not isinstance(payload, dict) or payload.get('kind') not in kinds[type_id]
                or type(sent_ns) is not int or not isinstance(message_id, str)
                or not re.fullmatch('[0-9a-f]{32}', message_id)):
            raise AdminError('Invalid authenticated message')
        self.receive_limits.authenticate(salt_identity)
        return Message(payload, sent_ns, message_id)

    def messages(self, type_id, raw):
        """Authenticate before comparing versions/timestamps or inspecting actions."""
        from cryptography.exceptions import InvalidTag
        if not clock_ready():
            return []
        authenticated = []
        # The wire envelope is printable ASCII. Alfred escapes quotes and
        # backslashes. Decode quoted payload only, never network text as code.
        for match in re.finditer(r'\{\s*"[0-9a-fA-F:]{17}"\s*,\s*("(?:\\.|[^"\\])*")\s*\}', raw):
            try:
                envelope = json.loads(json.loads(match.group(1)))
                authenticated.append(self._decrypt(type_id, envelope, KINDS))
            except (ValueError, KeyError, TypeError, InvalidTag):
                continue
        if type_id in (70, 71):
            # Commands still in Alfred when the clock jumps are void. That
            # includes ones the new clock places in the future: they become
            # fresh once it catches up, and must not be accepted then.
            with self._locked():
                voided = set(self._received(type_id, authenticated).get('void', []))
            authenticated = [m for m in authenticated if m.message_id not in voided]
        messages = []
        for message in authenticated:
            try:
                messages.append(self._fresh(message))
            except AdminError:
                continue
        return sorted(messages, key=lambda message: message.order)

    def _received(self, type_id, present=()):
        """Return a control channel's receive state, voided by a clock jump.

        Commands sent before the jump are void, so ordering restarts at the
        jump. Present messages are voided by ID. Hold the state lock.
        """
        path = self.state_dir / f'received-{type_id}.json'
        state = _read_json(path)
        if type_id not in (70, 71):
            return state
        epoch = manet_clock.observe()
        clock = manet_clock.epoch_id(epoch)
        if _jumped(state.get('clock'), clock):
            state = {'order': [epoch['jump_ns'], ''], 'done': True, 'clock': clock,
                     'void': [message.message_id for message in present][-MAX_VOIDED:]}
        elif state.get('clock') != clock:
            # A new boot keeps its replay history. Its first sync step came
            # before any timed control, so no command spans it.
            state['clock'] = clock
        else:
            return state
        private_json_write(path, state)
        return state

    def accept(self, type_id, message):
        """Persist the newest control message before staging or applying it.

        Repeated delivery of the current pending message is normal in Alfred.
        An older message or a consumed one cannot be staged again. Receivers
        consume activations before applying, since applying may stop them.
        """
        if type_id not in (70, 71):
            raise AdminError('Replay tracking is only for control channels')
        with self._locked():
            path = self.state_dir / f'received-{type_id}.json'
            state = self._received(type_id)
            previous = state.get('order', [0, ''])
            if (message.order < previous or (message.order == previous and state.get('done'))
                    or message.message_id in state.get('void', [])):
                return False
            if message.order != previous:
                private_json_write(path, {'order': message.order, 'done': False,
                                          'clock': state['clock'], 'void': state.get('void', [])})
        return True

    def complete(self, type_id, message):
        """Mark the matching pending message consumed in persistent state."""
        with self._locked():
            path = self.state_dir / f'received-{type_id}.json'
            state = _read_json(path)
            if state.get('order') == message.order:
                state['done'] = True
                private_json_write(path, state)


def _jumped(saved, current):
    """Return whether saved state comes from an earlier epoch of this boot."""
    return isinstance(saved, list) and len(saved) == 2 and saved[0] == current[0] and saved != current


def new_version():
    """Create a fresh transaction identifier for control and ACK matching."""
    # A fresh transaction ID prevents old ACKs authorizing an identical edit.
    return secrets.token_hex(16)
