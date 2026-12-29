#!/usr/bin/env python3
"""Authenticated requests between radios for OTS replication and phone trust.

A source radio connects to TCP 8190 on a destination's mesh address. Each
radio signs a statement with the intermediate certificate issued to it when
it was flashed. The statements cover a nonce from each side, so a reply
belongs to one connection and an old reply cannot be replayed. The shared
admin password authorizes the request and encrypts both directions. Mesh
membership alone authorizes nothing.

Registry hostnames, MAC addresses and IPv4 addresses only locate a radio.
Callers bind later operations to the radio ID proven on the connection.
"""

import base64
from dataclasses import dataclass, field
import datetime
import hashlib
import io
import ipaddress
import json
from pathlib import Path
import re
import secrets
import socket
import time

from manet_admin import AdminError, AdminTransport, clock_ready
from manet_admin_limits import ReceiveBusy
from manet_radio_wipe import revoked_fingerprints


PORT = 8190
PKI = Path('/etc/manet/tak-pki')
BRIDGE = 'br0'
PROTOCOL = 1
MAX_LINE = 64 * 1024
MAX_CHAIN = 8192
HELLO_TIMEOUT = 8
# Nonce-bound admin envelopes. These types are never published to Alfred.
REQUEST_TYPE = 78
REPLY_TYPE = 79
RADIO_CN = re.compile(r'MANET Radio ([0-9a-f]{32})')
NONCE = re.compile(r'[0-9a-f]{64}')
MAC = re.compile(r'[0-9a-f]{2}(?::[0-9a-f]{2}){5}')
OPERATION = re.compile(r'[a-z][a-z0-9_]{0,31}')
HELLO_FIELDS = {'radio_id', 'hostname', 'bridge_mac', 'nonce_c', 'nonce_s'}
REQUEST_FIELDS = HELLO_FIELDS | {'peer', 'request'}


class PeerError(ValueError):
    """Reject an unauthenticated, mismatched or failed peer exchange."""
    pass


@dataclass(frozen=True)
class RadioIdentity:
    """Hold this radio's flash-time identity and signing key."""
    radio_id: str
    root: object
    chain: str
    key: object
    hostname: str
    bridge_mac: str


@dataclass(frozen=True)
class PeerRadio:
    """Describe the radio proven on the other end of a connection."""
    radio_id: str
    hostname: str
    bridge_mac: str
    chain: str = field(default='', compare=False, repr=False)
    fingerprint: str = field(default='', compare=False, repr=False)


def load_radio(pki=PKI, hostname=None, bridge=BRIDGE, mac=None):
    """Load the local root, radio intermediate and key from first boot."""
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    pki = Path(pki)
    root = x509.load_pem_x509_certificate((pki / 'root.pem').read_bytes())
    chain = (pki / 'issuer.pem').read_text(encoding='ascii')
    radio_id, certificate = verify_radio(chain, root)
    if (pki / 'radio-id').read_text(encoding='ascii').strip() != radio_id:
        raise PeerError('The radio certificate does not match this radio ID')
    key = load_pem_private_key((pki / 'issuer.key').read_bytes(), password=None)
    if key.public_key().public_numbers() != certificate.public_key().public_numbers():
        raise PeerError('The radio key does not match its certificate')
    mac = (mac or (Path('/sys/class/net') / bridge / 'address').read_text(encoding='ascii')).strip().lower()
    name = hostname or socket.gethostname()
    if not MAC.fullmatch(mac) or not valid_hostname(name):
        raise PeerError('This radio has no usable bridge address or hostname')
    return RadioIdentity(radio_id, root, chain, key, name, mac)


def valid_hostname(name):
    """Accept the printable display names that the registry accepts."""
    return isinstance(name, str) and 0 < len(name) <= 253 and name.isprintable() and bool(name.strip())


def utc_now():
    """Return the current UTC time for certificate validity checks."""
    return datetime.datetime.now(datetime.timezone.utc)


def issuer_fingerprint(certificate):
    """Return the first 16 bytes of the radio issuer's DER SHA-256 as hex."""
    from cryptography.hazmat.primitives.hashes import SHA256

    return certificate.fingerprint(SHA256())[:16].hex()


def refuse_revoked(certificate):
    """Check local revocations at the point of using a proven certificate."""
    fingerprint = issuer_fingerprint(certificate)
    if fingerprint in revoked_fingerprints():
        raise PeerError('The radio certificate has been revoked')
    return fingerprint


def verify_radio(chain, root, *, check_time=True):
    """Return the radio ID of an intermediate issued directly by this mesh root."""
    from cryptography import x509
    from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    if not isinstance(chain, str) or len(chain) > MAX_CHAIN or chain.count('-----BEGIN ') != 1:
        raise PeerError('Expected one radio certificate')
    try:
        certificate = x509.load_pem_x509_certificate(chain.encode('ascii'))
        certificate.verify_directly_issued_by(root)
        constraints = certificate.extensions.get_extension_for_class(x509.BasicConstraints).value
        key_usage = certificate.extensions.get_extension_for_class(x509.KeyUsage).value
        purpose = certificate.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    except (ValueError, TypeError, InvalidSignature, UnsupportedAlgorithm, x509.DuplicateExtension,
            x509.ExtensionNotFound) as error:
        raise PeerError('The radio certificate is not from this mesh') from error
    names = certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    match = RADIO_CN.fullmatch(names[0].value) if len(names) == 1 else None
    if (not match or certificate.subject != x509.Name(names)
            or not constraints.ca or constraints.path_length != 0 or not key_usage.key_cert_sign
            or list(purpose) != [ExtendedKeyUsageOID.CLIENT_AUTH]):
        raise PeerError('The certificate does not identify a mesh radio')
    if check_time and clock_ready():
        now = utc_now()
        if not certificate.not_valid_before_utc <= now <= certificate.not_valid_after_utc:
            raise PeerError('The radio certificate is outside its validity period')
    return match.group(1), certificate


def registry_destination(node_id, node):
    """Locate a registry peer by its mesh IPv4 and bind proof to its bridge MAC."""
    address = str(ipaddress.IPv4Address(node.get('IPV4_ADDRESS', '')))
    expect = ({'bridge_mac': ':'.join(node_id[i:i + 2] for i in range(0, 12, 2)).lower()}
              if re.fullmatch(r'[0-9A-Fa-f]{12}', node_id) else {})
    return address, expect


def statement(role, fields):
    """Encode signed fields with a role label that separates protocol steps."""
    body = json.dumps(fields, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return f'MANET OTS peer v{PROTOCOL} {role}\n'.encode('ascii') + body.encode('utf-8')


def sign(key, role, fields):
    """Sign a protocol statement with the local radio key."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
    data = statement(role, fields)
    if isinstance(key, rsa.RSAPrivateKey):
        signature = key.sign(data, padding.PSS(padding.MGF1(hashes.SHA256()), padding.PSS.DIGEST_LENGTH),
                             hashes.SHA256())
    elif isinstance(key, ec.EllipticCurvePrivateKey):
        signature = key.sign(data, ec.ECDSA(hashes.SHA256()))
    else:
        raise PeerError('Unsupported radio key type')
    return base64.b64encode(signature).decode('ascii')


def check_signature(certificate, role, fields, signature):
    """Verify a peer statement against its already verified certificate."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
    try:
        raw = base64.b64decode(signature, validate=True)
        public = certificate.public_key()
        data = statement(role, fields)
        if isinstance(public, rsa.RSAPublicKey):
            public.verify(raw, data, padding.PSS(padding.MGF1(hashes.SHA256()), padding.PSS.DIGEST_LENGTH),
                          hashes.SHA256())
        elif isinstance(public, ec.EllipticCurvePublicKey):
            public.verify(raw, data, ec.ECDSA(hashes.SHA256()))
        else:
            raise PeerError('Unsupported radio key type')
    except (TypeError, ValueError, InvalidSignature) as error:
        raise PeerError('The radio signature does not verify') from error


def envelope_digest(envelope):
    """Hash an encrypted envelope as it was serialized for signing."""
    encoded = json.dumps(envelope, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(encoded.encode('ascii')).hexdigest()


def message_bytes(message):
    """Encode one bounded JSON line."""
    data = json.dumps(message, separators=(',', ':'), allow_nan=False).encode('utf-8') + b'\n'
    if len(data) > MAX_LINE:
        raise PeerError('Peer message too large')
    return data


def write_message(stream, message):
    """Write one bounded JSON line."""
    stream.write(message_bytes(message))
    stream.flush()


def read_message(stream, *, allow_eof=False):
    """Read one bounded JSON object line."""
    line = stream.readline(MAX_LINE + 1)
    if allow_eof and not line:
        return None
    if not line.endswith(b'\n'):
        raise PeerError('The other radio closed the connection' if len(line) <= MAX_LINE
                        else 'Peer message too large')
    try:
        message = json.loads(line)
    except (ValueError, UnicodeError) as error:
        raise PeerError('Invalid peer message') from error
    if not isinstance(message, dict):
        raise PeerError('Invalid peer message')
    return message


def identity_fields(message, expected):
    """Return signed identity fields with exactly the expected keys."""
    fields = message.get('identity')
    if not isinstance(fields, dict) or set(fields) != expected:
        raise PeerError('Invalid radio identity statement')
    if not valid_hostname(fields['hostname']) or not isinstance(fields['bridge_mac'], str) \
            or not MAC.fullmatch(fields['bridge_mac']):
        raise PeerError('Invalid radio identity statement')
    return fields


def refused(message):
    """Raise the other radio's unauthenticated refusal, bounded for display."""
    reason = message.get('error')
    if isinstance(reason, str) and reason.isprintable():
        raise PeerError('The other radio refused the request: ' + reason[:200])
    raise PeerError('The other radio refused the request')


def open_envelope(transport, type_id, envelope):
    """Decrypt an admin envelope, separating a busy receiver from a bad key."""
    from cryptography.exceptions import InvalidTag
    try:
        return transport.open_challenge(type_id, envelope).payload
    except ReceiveBusy as error:
        raise PeerError('This radio is busy checking other requests. Try again shortly.') from error
    except (InvalidTag, AdminError, ValueError, KeyError, TypeError) as error:
        raise PeerError('The admin password does not match this radio') from error


def verify_hello(hello, radio, nonce_c, expect):
    """Verify the certificate and its signed, connection-specific radio identity."""
    expect = expect or {}
    if 'error' in hello:
        refused(hello)
    if hello.get('v') != PROTOCOL:
        raise PeerError('The other radio runs an incompatible replication protocol')
    peer_id, certificate = verify_radio(hello.get('chain'), radio.root)
    claim = identity_fields(hello, HELLO_FIELDS)
    nonce_s = hello.get('nonce')
    if claim['radio_id'] != peer_id or claim['nonce_c'] != nonce_c or claim['nonce_s'] != nonce_s \
            or not isinstance(nonce_s, str) or not NONCE.fullmatch(nonce_s):
        raise PeerError('The other radio sent a mismatched identity statement')
    check_signature(certificate, 'hello', claim, hello.get('signature'))
    fingerprint = refuse_revoked(certificate)
    if peer_id == radio.radio_id:
        raise PeerError('This address belongs to this radio')
    for field in ('radio_id', 'bridge_mac', 'hostname'):
        wanted = expect.get(field)
        if wanted and claim[field] != (wanted.lower() if field == 'bridge_mac' else wanted):
            raise PeerError(f"The radio at this address is {claim['hostname']} ({claim['bridge_mac']}), "
                            'not the selected radio')
    return PeerRadio(peer_id, claim['hostname'], claim['bridge_mac'], hello['chain'],
                     fingerprint), certificate, nonce_s


def exchange(stream, radio, transport, operation, arguments, expect=None):
    """Run one authenticated request as the initiating source radio."""
    nonce_c = secrets.token_hex(32)
    write_message(stream, {'v': PROTOCOL, 'nonce': nonce_c})
    found, certificate, nonce_s = verify_hello(read_message(stream), radio, nonce_c, expect)
    peer_id = found.radio_id
    payload = {'kind': 'ots_peer_request', 'nonce_c': nonce_c, 'nonce_s': nonce_s,
               'source': radio.radio_id, 'target': peer_id, 'op': operation, 'args': arguments}
    sealed = transport.seal_challenge(REQUEST_TYPE, payload)
    mine = {'radio_id': radio.radio_id, 'hostname': radio.hostname, 'bridge_mac': radio.bridge_mac,
            'nonce_c': nonce_c, 'nonce_s': nonce_s, 'peer': peer_id, 'request': envelope_digest(sealed)}
    write_message(stream, {'chain': radio.chain, 'identity': mine, 'signature': sign(radio.key, 'request', mine),
                  'request': sealed})
    answer = read_message(stream)
    if 'error' in answer:
        refused(answer)
    envelope = answer.get('reply')
    check_signature(certificate, 'reply', {'nonce_c': nonce_c, 'nonce_s': nonce_s, 'peer': radio.radio_id,
                                           'reply': envelope_digest(envelope)}, answer.get('signature'))
    reply = open_envelope(transport, REPLY_TYPE, envelope)
    if (reply.get('nonce_c'), reply.get('nonce_s'), reply.get('source'), reply.get('target'),
            reply.get('op')) != (nonce_c, nonce_s, radio.radio_id, peer_id, operation) \
            or not isinstance(reply.get('result'), dict):
        raise PeerError('The other radio sent a reply for a different request')
    refuse_revoked(certificate)
    return found, reply['result']


def hello_time_left(deadline):
    """Bound the whole hello, including every read of a fragmented reply."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('Radio hello deadline expired')
    return remaining


class HelloReader(io.RawIOBase):
    """Apply the same deadline to each underlying socket read."""

    def __init__(self, connection, deadline):
        self.connection = connection
        self.deadline = deadline

    def readable(self):
        return True

    def readinto(self, buffer):
        self.connection.settimeout(hello_time_left(self.deadline))
        return self.connection.recv_into(buffer)


def fetch_radio(address, *, radio, expect, port=PORT):
    """Fetch only the public radio certificate proven in the peer hello."""
    if not expect.get('bridge_mac'):
        raise PeerError('A radio certificate fetch requires an expected bridge MAC')
    address = str(ipaddress.IPv4Address(address))
    nonce_c = secrets.token_hex(32)
    deadline = time.monotonic() + HELLO_TIMEOUT
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as connection:
            connection.settimeout(hello_time_left(deadline))
            connection.connect((address, port))
            connection.settimeout(hello_time_left(deadline))
            connection.sendall(message_bytes({'v': PROTOCOL, 'nonce': nonce_c}))
            with io.BufferedReader(HelloReader(connection, deadline)) as stream:
                found, _, _ = verify_hello(read_message(stream), radio, nonce_c, expect)
            hello_time_left(deadline)
            return found
    except TimeoutError as error:
        raise PeerError('The other radio did not answer the hello in time') from error
    except OSError as error:
        raise PeerError('Could not fetch the radio certificate over the mesh') from error
    except RecursionError as error:
        raise PeerError('Invalid radio hello') from error


def call(address, operation, arguments, expect=None, radio=None, transport=None,
            port=PORT, timeout=30):
    """Connect to another radio and run one authenticated operation."""
    radio = radio or load_radio()
    transport = transport or AdminTransport()
    try:
        with socket.create_connection((address, port), timeout=timeout) as connection, \
                connection.makefile('rwb') as stream:
            return exchange(stream, radio, transport, operation, arguments, expect)
    except (socket.timeout, TimeoutError) as error:
        raise PeerError('The other radio did not answer in time') from error
    except ConnectionRefusedError as error:
        raise PeerError('The other radio is not accepting OTS replication requests') from error
    except OSError as error:
        raise PeerError('Could not reach the other radio over the mesh') from error


def serve_request(stream, radio, transport, handlers, log=print):
    """Answer one request as the destination radio.

    Handlers receive the decrypted arguments and the proven source Peer and
    return a JSON object. A PeerError from a handler is returned to the
    authenticated source as {'error': message}.
    """
    try:
        hello = read_message(stream)
        if hello.get('v') != PROTOCOL:
            write_message(stream, {'error': 'Unsupported replication protocol version'})
            return
        nonce_c = hello.get('nonce')
        if not isinstance(nonce_c, str) or not NONCE.fullmatch(nonce_c):
            raise PeerError('Invalid nonce')
        nonce_s = secrets.token_hex(32)
        mine = {'radio_id': radio.radio_id, 'hostname': radio.hostname,
                'bridge_mac': radio.bridge_mac, 'nonce_c': nonce_c, 'nonce_s': nonce_s}
        write_message(stream, {'v': PROTOCOL, 'nonce': nonce_s, 'chain': radio.chain, 'identity': mine,
                      'signature': sign(radio.key, 'hello', mine)})
        message = read_message(stream, allow_eof=True)
        if message is None:
            log('OTS peer hello completed')
            return
        chain = message.get('chain')
        peer_id, certificate = verify_radio(chain, radio.root)
        claim = identity_fields(message, REQUEST_FIELDS)
        envelope = message.get('request')
        if (claim['radio_id'], claim['nonce_c'], claim['nonce_s'], claim['peer']) != \
                (peer_id, nonce_c, nonce_s, radio.radio_id) or claim['request'] != envelope_digest(envelope):
            raise PeerError('Mismatched request statement')
        check_signature(certificate, 'request', claim, message.get('signature'))
        fingerprint = refuse_revoked(certificate)
        if peer_id == radio.radio_id:
            raise PeerError('A radio cannot copy the service to itself')
        payload = open_envelope(transport, REQUEST_TYPE, envelope)
        operation = payload.get('op')
        if (payload.get('nonce_c'), payload.get('nonce_s'), payload.get('source'),
                payload.get('target')) != (nonce_c, nonce_s, peer_id, radio.radio_id) \
                or not isinstance(operation, str) or not OPERATION.fullmatch(operation) \
                or not isinstance(payload.get('args'), dict):
            raise PeerError('Mismatched request')
        if operation not in handlers:
            raise PeerError('Unsupported replication request')
        source = PeerRadio(peer_id, claim['hostname'], claim['bridge_mac'], chain, fingerprint)
        log(f'OTS peer request {operation} from {source.hostname} ({source.bridge_mac}, radio {peer_id})')
        try:
            result = handlers[operation](payload['args'], source)
        except PeerError as error:
            result = {'error': str(error)}
        reply = {'kind': 'ots_peer_reply', 'nonce_c': nonce_c, 'nonce_s': nonce_s,
                 'source': peer_id, 'target': radio.radio_id, 'op': operation, 'result': result}
        sealed = transport.seal_challenge(REPLY_TYPE, reply)
        fields = {'nonce_c': nonce_c, 'nonce_s': nonce_s, 'peer': peer_id, 'reply': envelope_digest(sealed)}
        write_message(stream, {'reply': sealed, 'signature': sign(radio.key, 'reply', fields)})
    except (PeerError, AdminError) as error:
        log(f'OTS peer request rejected: {error}')
        try:
            write_message(stream, {'error': str(error)})
        except (OSError, PeerError, ValueError):
            pass
    except (OSError, ValueError) as error:
        log(f'OTS peer request failed: {error}')
