"""Authenticated OTS replication requests between two provisioned radios."""

from contextlib import contextmanager, redirect_stderr
from dataclasses import replace
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives.serialization import load_pem_private_key

from manet_admin import AdminTransport
import manet_ots_copy as copy
import manet_ots_peer as peer
import manet_ots_replica as replica
import manet_ots_trust as trust


PROVISIONING = Path(__file__).resolve().parents[1] / 'provisioning'
PASSPHRASE = b'a disposable test passphrase\n'
BUNDLE = 'ab' * 32


def mesh_pki():
    """Load the flasher's PKI helper as a module."""
    spec = importlib.util.spec_from_file_location('mesh_pki', PROVISIONING / 'mesh-pki.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Wire:
    """Hold both ends of one connection as buffered binary streams."""
    def __init__(self):
        self.client_socket, self.server_socket = socket.socketpair()
        for end in (self.client_socket, self.server_socket):
            end.settimeout(20)
        self.client = self.client_socket.makefile('rwb')
        self.server = self.server_socket.makefile('rwb')

    def close(self):
        for item in (self.client, self.server, self.client_socket, self.server_socket):
            try:
                item.close()
            except OSError:
                pass


@unittest.skipUnless(shutil.which('openssl'), 'OpenSSL is required')
class PeerChannelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory()
        cls.root = Path(cls.scratch.name)
        pki = mesh_pki()
        meshes = {}
        for mesh in ('mesh', 'other'):
            profile = cls.root / mesh
            profile.mkdir(mode=0o700)
            pki.create(profile, PASSPHRASE)
            meshes[mesh] = profile
        cls.pki = {}
        for name, mesh in (('a', 'mesh'), ('b', 'mesh'), ('c', 'other')):
            directory = cls.root / f'pki-{name}'
            directory.mkdir(mode=0o700)
            for file, data in pki.issue(meshes[mesh], PASSPHRASE, 'tak.mesh.local', BUNDLE).items():
                (directory / file).write_bytes(data)
            cls.pki[name] = directory

    @classmethod
    def tearDownClass(cls):
        cls.scratch.cleanup()

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.radios = {name: peer.load_radio(self.pki[name], hostname=f'radio-{name}',
                                             mac=f'02:00:00:00:00:0{index}')
                       for index, name in enumerate('abc', 1)}
        self.handled = []

    def transport(self, name, password='shared admin secret'):
        conf = self.work / f'{name}.conf'
        conf.write_text(f'admin_password={password}\n')
        return AdminTransport(conf=str(conf), state_dir=str(self.work / f'admin-{name}'))

    def handler(self, arguments, source):
        self.handled.append((arguments, source))
        if arguments.get('fail'):
            raise peer.PeerError('Destination says no')
        return {'echo': arguments.get('value'), 'source': source.radio_id}

    def run_pair(self, client='a', server='b', client_password='shared admin secret',
                 server_password='shared admin secret', expect=None, operation='preflight',
                 arguments=None, handlers=None):
        wire = Wire()
        self.addCleanup(wire.close)
        logs = []
        thread = threading.Thread(target=peer.serve_request, args=(
            wire.server, self.radios[server], self.transport(server, server_password),
            handlers or {'preflight': self.handler}, logs.append))
        thread.start()
        try:
            return peer.exchange(wire.client, self.radios[client],
                                 self.transport(client, client_password), operation,
                                 arguments if arguments is not None else {'value': 7}, expect)
        finally:
            wire.client_socket.shutdown(socket.SHUT_RDWR)
            thread.join(20)
            self.assertFalse(thread.is_alive())
            self.logs = logs

    def test_both_radios_prove_identity_and_the_reply_is_bound_to_the_request(self):
        found, result = self.run_pair(expect={'bridge_mac': '02:00:00:00:00:02', 'hostname': 'radio-b'})
        self.assertEqual(found, peer.PeerRadio(self.radios['b'].radio_id, 'radio-b', '02:00:00:00:00:02'))
        self.assertEqual(result, {'echo': 7, 'source': self.radios['a'].radio_id})
        source = self.handled[0][1]
        self.assertEqual(source.chain, self.radios['a'].chain)
        self.assertEqual((source.radio_id, source.hostname, source.bridge_mac),
                         (self.radios['a'].radio_id, 'radio-a', '02:00:00:00:00:01'))

    def configure_trust_host(self):
        vip = self.work / 'vip'
        vip.touch()
        for target, name, value in (
                (replica, 'STATE', self.work), (replica, 'VIP', vip),
                (copy, 'STATE', self.work), (copy, 'HANDOVER_LOCK', self.work / 'handover.lock')):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        reload_proxy = Mock()
        run = subprocess.run

        def commands(command, **options):
            if command[0] == 'docker':
                return reload_proxy(command, **options)
            return run(command, **options)

        patcher = patch.object(trust.subprocess, 'run', side_effect=commands)
        patcher.start()
        self.addCleanup(patcher.stop)
        return reload_proxy

    @contextmanager
    def tcp_peer(self, radio, transport=None):
        """Serve the real hello and request path on the local peer port."""
        self.logs = []
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind(('127.0.0.1', peer.PORT))
            server.listen(1)
            server.settimeout(10)
            errors = []

            def accept():
                try:
                    connection, _ = server.accept()
                    with connection:
                        replica.serve_peer(connection, radio, transport, log=self.logs.append)
                except Exception as error:
                    errors.append(error)

            worker = threading.Thread(target=accept, daemon=True)
            worker.start()
            try:
                yield '127.0.0.1'
            finally:
                worker.join(11)
                self.assertFalse(worker.is_alive())
                self.assertEqual(errors, [])

    def fetch_issuer(self, issuer, mac=None):
        """Fetch a certificate using only the verified hello."""
        with self.tcp_peer(issuer) as address:
            return peer.fetch_radio(address, radio=self.radios['b'],
                                    expect={'bridge_mac': mac or issuer.bridge_mac})

    def store_issuer(self, issuer):
        return trust.store_on_host(self.radios['b'], self.fetch_issuer(issuer),
                                   trust.file_change_stamp(replica.VIP))

    def reissue(self, extensions=None, subject=None):
        pki = mesh_pki()
        profile = self.root / 'mesh'
        _, root, key = pki.load_root(profile, PASSPHRASE)
        original = self.radios['a']
        chain, issuer = pki.sign(root, key, subject or f'MANET Radio {original.radio_id}',
                                 extensions or pki.ISSUER_EXTENSIONS, pki.ISSUER_DAYS)
        return replace(original, chain=chain.decode('ascii'), key=load_pem_private_key(issuer, password=None))

    def test_trust_uses_the_proven_chain_and_updates_nginx_once(self):
        from cryptography import x509

        reload_proxy = self.configure_trust_host()
        a, b = self.radios['a'], self.radios['b']
        with patch.object(replica, 'PKI', self.pki['b']), patch.object(peer, 'load_radio', return_value=b):
            (self.work / 'identity').mkdir()
            (self.work / 'identity/ca.pem').write_text(b.chain)
            replica.start_phone_trust()
        root = (self.pki['b'] / 'root.pem').read_bytes()
        self.assertEqual((self.work / 'identity/ca.pem').read_bytes(), root)
        bundle = self.work / trust.TRUST / 'clients.pem'
        self.assertEqual(bundle.read_bytes(), root + b.chain.encode('ascii'))
        reload_proxy.assert_not_called()
        for _ in range(2):
            cert = x509.load_pem_x509_certificate(a.chain.encode('ascii'))
            self.assertEqual(self.store_issuer(a), trust.issuer_fingerprint(cert))
        self.assertEqual(self.logs, ['OTS peer hello completed'])
        issuers = self.work / trust.TRUST / 'issuers'
        a_file = issuers / (trust.subject_hash(a.chain.encode('ascii')) + '.0')
        self.assertEqual(a_file.read_text(), a.chain)
        certificates = x509.load_pem_x509_certificates(bundle.read_bytes())
        self.assertEqual(certificates[0], b.root)
        self.assertEqual({cert.subject.rfc4514_string() for cert in certificates[1:]},
                         {f'CN=MANET Radio {radio.radio_id}' for radio in (a, b)})
        reload_proxy.assert_called_once_with(
            ['docker', 'exec', 'manet-ots-proxy-1', 'nginx', '-s', 'reload'],
            capture_output=True, check=True, timeout=5)

    def test_fetch_rejects_wrong_root_constraints_signature_identity_and_bridge_mac(self):
        original = self.radios['a']
        forged = replace(original, key=self.radios['b'].key)
        wrong_id = replace(original, radio_id='f' * 32)
        oversized = replace(original, chain=original.chain + ' ' * peer.MAX_CHAIN)
        pki = mesh_pki()
        wrong_purpose = tuple(ext.replace('clientAuth', 'serverAuth') for ext in pki.ISSUER_EXTENSIONS)
        wrong_path = tuple(ext.replace('pathlen:0', 'pathlen:1') for ext in pki.ISSUER_EXTENSIONS)
        for radio, error in ((forged, 'signature does not verify'), (self.radios['c'], 'not from this mesh'),
                             (wrong_id, 'mismatched identity statement'),
                             (self.reissue(wrong_purpose), 'does not identify a mesh radio'),
                             (self.reissue(wrong_path), 'does not identify a mesh radio'),
                             (self.reissue(subject='Not a radio'), 'does not identify a mesh radio'),
                             (oversized, 'Expected one radio certificate')):
            with self.subTest(error=error), self.assertRaisesRegex(peer.PeerError, error):
                self.fetch_issuer(radio)
        with self.assertRaisesRegex(peer.PeerError, 'not the selected radio'):
            self.fetch_issuer(original, mac='02:00:00:00:00:09')

    def test_a_hello_signature_over_another_nonce_never_adds_an_issuer(self):
        reload_proxy = self.configure_trust_host()
        issuer = self.radios['a']
        sign = peer.sign

        def wrong_nonce(key, role, fields):
            return sign(key, role, {**fields, 'nonce_c': 'ab' * 32})

        registry = self.work / 'registry'
        now = time.clock_gettime(time.CLOCK_BOOTTIME)
        announced = '01' * 16
        registry.write_text(f"NODE_020000000001_OBSERVED_AT_UPTIME='{now}'\n"
                            "NODE_020000000001_IPV4_ADDRESS='127.0.0.1'\n"
                            f"NODE_020000000001_RADIO_CERT_FP='{announced}'\n")
        conf = self.work / 'mesh.conf'
        conf.write_text('ipv4_network=127.0.0.0/24\n')
        fetcher = trust.PhoneIssuerFetch()
        with self.tcp_peer(issuer), patch.object(peer, 'sign', side_effect=wrong_nonce), \
                patch.object(peer, 'load_radio', return_value=self.radios['b']), \
                patch.object(trust, 'MESH_CONF', conf), patch.object(trust, 'REGISTRY', registry), \
                redirect_stderr(io.StringIO()) as log:
            fetcher.fetch(trust.file_change_stamp(replica.VIP), trust.file_change_stamp(registry), True)
        self.assertIn('signature does not verify', log.getvalue())
        self.assertFalse((self.work / trust.TRUST).exists())
        reload_proxy.assert_not_called()

    def test_fetch_deadline_covers_connect_and_fragmented_hello(self):
        connection = Mock()

        def partial_read(buffer):
            buffer[:1] = b'{'
            return 1

        connection.recv_into.side_effect = partial_read
        with patch.object(peer.socket, 'socket') as create, \
                patch.object(peer.time, 'monotonic', side_effect=(100, 100, 103, 105, 107, 108)):
            create.return_value.__enter__.return_value = connection
            with self.assertRaisesRegex(peer.PeerError, 'hello in time'):
                peer.fetch_radio('127.0.0.1', radio=self.radios['b'],
                                 expect={'bridge_mac': self.radios['a'].bridge_mac})
        self.assertEqual([call.args[0] for call in connection.settimeout.call_args_list], [8, 5, 3, 1])
        self.assertEqual(connection.recv_into.call_count, 2)

    def test_server_without_ots_answers_hello_and_refuses_authenticated_operations(self):
        a, b = self.radios['a'], self.radios['b']
        with patch.object(replica, 'STATE', self.work), patch.dict(replica.HANDLERS, preflight=self.handler), \
                patch.dict(copy.HANDLERS, prepare=self.handler):
            found = self.fetch_issuer(a)
            self.assertEqual(found.chain, a.chain)
            self.assertEqual(self.logs, ['OTS peer hello completed'])
            for operation in ('preflight', 'prepare'):
                with self.subTest(operation=operation), self.tcp_peer(a, self.transport('a')) as address:
                    with self.assertRaisesRegex(peer.PeerError, 'Unsupported replication request'):
                        peer.call(address, operation, {}, expect={'bridge_mac': a.bridge_mac},
                                  radio=b, transport=self.transport('b'))
            self.assertEqual(self.handled, [])
            (self.work / 'compose.env').touch()
            with self.tcp_peer(a, self.transport('a')) as address:
                _, result = peer.call(address, 'preflight', {'value': 7},
                                      radio=b, transport=self.transport('b'))
            self.assertEqual(result['echo'], 7)

    def test_trust_replaces_a_radio_certificate_and_bounds_the_directory(self):
        reload_proxy = self.configure_trust_host()
        self.store_issuer(self.radios['a'])
        issuers = self.work / trust.TRUST / 'issuers'
        [before] = issuers.iterdir()
        old = before.read_text()
        self.radios['a'] = updated = self.reissue()
        with patch.object(trust, 'MAX_RADIOS', 1):
            self.store_issuer(updated)
            with self.assertRaisesRegex(peer.PeerError, 'directory is full'):
                trust.store_radio(self.work, updated.root, self.radios['b'].radio_id, self.radios['b'].chain)
        self.assertEqual(list(issuers.iterdir()), [before])
        self.assertEqual(before.read_text(), updated.chain)
        bundle = (self.work / trust.TRUST / 'clients.pem').read_text()
        self.assertIn(updated.chain, bundle)
        self.assertNotIn(old, bundle)
        self.assertEqual(reload_proxy.call_count, 2)

    def test_trust_retries_nginx_reload_if_the_bundle_is_already_written(self):
        reload_proxy = self.configure_trust_host()
        reload_proxy.side_effect = FileNotFoundError('nginx unavailable')
        with self.assertRaisesRegex(OSError, 'nginx unavailable'):
            self.store_issuer(self.radios['a'])
        self.assertTrue((self.work / '.phone-trust-reload').exists())
        reload_proxy.side_effect = None
        local = self.radios['b']
        with patch.object(peer, 'fetch_radio') as fetch, patch.object(peer, 'load_radio', return_value=local), \
                patch.object(trust, 'MESH_CONF', self.work / 'mesh.conf'), \
                patch.object(trust, 'REGISTRY', self.work / 'registry'):
            trust.MESH_CONF.write_text('ipv4_network=192.0.2.0/24\n')
            trust.PhoneIssuerFetch().fetch(trust.file_change_stamp(replica.VIP), None, True)
        fetch.assert_not_called()
        self.assertFalse((self.work / '.phone-trust-reload').exists())
        self.assertEqual(reload_proxy.call_count, 2)

    def test_distinct_issuers_with_the_same_hash_get_consecutive_names(self):
        with patch.object(trust, 'subject_hash', return_value='deadbeef'):
            for name in 'ab':
                radio = self.radios[name]
                trust.store_radio(self.work, radio.root, radio.radio_id, radio.chain)
        issuers = self.work / trust.TRUST / 'issuers'
        self.assertEqual(sorted(path.name for path in issuers.iterdir()), ['deadbeef.0', 'deadbeef.1'])

    def test_revoked_certificate_is_refused_as_client_and_server(self):
        _, cert = peer.verify_radio(self.radios['a'].chain, self.radios['a'].root)
        with patch.object(peer, 'revoked_fingerprints', return_value=[peer.issuer_fingerprint(cert)]):
            for source, destination in (('a', 'b'), ('b', 'a')):
                with self.subTest(source=source), self.assertRaisesRegex(peer.PeerError, 'revoked'):
                    self.run_pair(source, destination)
        self.assertEqual(self.handled, [])

    def test_live_revocation_and_promoted_copy_prune_phone_trust(self):
        a, b = self.radios['a'], self.radios['b']
        with patch.object(trust, 'subject_hash', return_value='deadbeef'):
            fingerprint = trust.store_radio(self.work, b.root, b.radio_id, b.chain)
            trust.store_radio(self.work, a.root, a.radio_id, a.chain)
        promoted = self.work / 'promoted'
        (promoted / trust.TRUST).parent.mkdir(parents=True)
        shutil.copytree(self.work / trust.TRUST, promoted / trust.TRUST)
        with patch.object(trust, 'revoked_fingerprints', return_value=[fingerprint]), \
                patch.object(trust.subprocess, 'run') as commands:
            remove = Mock()
            trust.apply_revocations(self.work, a.root, running=True, copy_removal=remove)
            remove.assert_called_once_with({fingerprint}, {b.radio_id})
            self.assertEqual([call.args[0] for call in commands.call_args_list],
                             [trust.RELOAD_PROXY, trust.RESTART_STREAM])
            with patch.object(replica, 'PKI', self.pki['a']), patch.object(replica, 'STATE', promoted), \
                    patch.object(copy, 'STATE', promoted), patch.object(peer, 'load_radio', return_value=a):
                (promoted / 'identity').mkdir()
                replica.start_phone_trust()
            self.assertEqual(commands.call_count, 2)
        for state in (self.work, promoted):
            bundle = (state / trust.TRUST / 'clients.pem').read_text()
            self.assertIn(a.chain, bundle)
            self.assertNotIn(b.chain, bundle)
            self.assertEqual(json.loads((state / trust.REVOKED).read_text()), {'fingerprints': [fingerprint]})
            directory = state / trust.TRUST / 'issuers'
            self.assertEqual([file.name for file in directory.iterdir()], ['deadbeef.0'])
            self.assertEqual((directory / 'deadbeef.0').read_text(), a.chain)
            with self.assertRaisesRegex(peer.PeerError, 'revoked'):
                trust.store_radio(state, b.root, b.radio_id, b.chain)

    def test_wrong_radio_at_the_address_gets_no_request(self):
        for expect in ({'bridge_mac': '02:00:00:00:00:09'}, {'radio_id': 'f' * 32}):
            with self.subTest(expect=expect), \
                    self.assertRaisesRegex(peer.PeerError, 'radio-b .* not the selected radio'):
                self.run_pair(expect=expect)
        self.assertEqual(self.handled, [])

    def test_admin_password_mismatch_is_refused_before_the_handler(self):
        with self.assertRaisesRegex(peer.PeerError, 'admin password does not match'):
            self.run_pair(client_password='a guess')
        self.assertEqual(self.handled, [])

    def test_radios_from_another_mesh_are_rejected_in_either_role(self):
        with self.assertRaisesRegex(peer.PeerError, 'not from this mesh'):
            self.run_pair(client='c')
        with self.assertRaisesRegex(peer.PeerError, 'not from this mesh'):
            self.run_pair(server='c')
        self.assertEqual(self.handled, [])

    def test_handler_refusal_is_returned_authenticated(self):
        _, result = self.run_pair(arguments={'fail': True})
        self.assertEqual(result, {'error': 'Destination says no'})

    def test_a_radio_cannot_answer_its_own_request(self):
        with self.assertRaisesRegex(peer.PeerError, 'belongs to this radio'):
            self.run_pair(client='b', server='b')
        self.assertEqual(self.handled, [])

    def test_a_busy_receiver_is_not_reported_as_a_wrong_password(self):
        with patch.object(AdminTransport, 'open_challenge', side_effect=peer.ReceiveBusy('busy')), \
                self.assertRaisesRegex(peer.PeerError, 'busy checking other requests'):
            self.run_pair()
        self.assertEqual(self.handled, [])

    def test_unknown_operation_is_refused(self):
        with self.assertRaisesRegex(peer.PeerError, 'Unsupported replication request'):
            self.run_pair(operation='promote')
        self.assertEqual(self.handled, [])

    def test_a_recorded_request_cannot_be_replayed_on_a_new_connection(self):
        recorded = []

        class Recorder:
            def __init__(self, stream):
                self.stream = stream

            def write(self, data):
                recorded.append(data)
                return self.stream.write(data)

            def __getattr__(self, name):
                return getattr(self.stream, name)

        wire = Wire()
        self.addCleanup(wire.close)
        thread = threading.Thread(target=peer.serve_request, args=(
            wire.server, self.radios['b'], self.transport('b'), {'preflight': self.handler}, print))
        thread.start()
        peer.exchange(Recorder(wire.client), self.radios['a'], self.transport('a'), 'preflight',
                      {'value': 1})
        thread.join(20)
        self.assertEqual(len(self.handled), 1)
        hello, request = recorded
        wire = Wire()
        self.addCleanup(wire.close)
        thread = threading.Thread(target=peer.serve_request, args=(
            wire.server, self.radios['b'], self.transport('b'), {'preflight': self.handler},
            lambda text: None))
        thread.start()
        wire.client.write(hello)
        wire.client.flush()
        peer.read_message(wire.client)
        wire.client.write(request)
        wire.client.flush()
        answer = peer.read_message(wire.client)
        thread.join(20)
        self.assertEqual(answer, {'error': 'Mismatched request statement'})
        self.assertEqual(len(self.handled), 1)

    def test_tampered_request_and_client_leaf_are_rejected(self):
        original = peer.exchange

        def tamper(field, value):
            def wrapped(stream, *args, **kwargs):
                real_send = peer.write_message

                def write_message(target, message):
                    if 'request' in message:
                        message = json.loads(json.dumps(message))
                        message[field] = value(message[field])
                    real_send(target, message)
                with patch.object(peer, 'write_message', write_message):
                    return original(stream, *args, **kwargs)
            return wrapped

        flip = lambda envelope: {**envelope, 'nonce': envelope['nonce'][::-1]}
        with patch.object(peer, 'exchange', tamper('request', flip)), \
                self.assertRaisesRegex(peer.PeerError, 'Mismatched request statement'):
            self.run_pair()
        chain = self.radios['a'].chain
        with patch.object(peer, 'exchange', tamper('chain', lambda _: chain + chain)), \
                self.assertRaisesRegex(peer.PeerError, 'Expected one radio certificate'):
            self.run_pair()
        # An EUD leaf issued by a radio intermediate is not a radio identity,
        # even when it copies the radio's name.
        leaf = self.eud_leaf(self.radios['a'])
        with patch.object(peer, 'exchange', tamper('chain', lambda _: leaf)), \
                self.assertRaisesRegex(peer.PeerError, 'not from this mesh'):
            self.run_pair()
        self.assertEqual(self.handled, [])

    @staticmethod
    def eud_leaf(radio):
        import datetime
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID
        issuer = x509.load_pem_x509_certificate(radio.chain.encode())
        now = datetime.datetime.now(datetime.timezone.utc)
        certificate = (x509.CertificateBuilder()
                       .subject_name(issuer.subject).issuer_name(issuer.subject)
                       .public_key(ec.generate_private_key(ec.SECP256R1()).public_key())
                       .serial_number(x509.random_serial_number())
                       .not_valid_before(now).not_valid_after(now + datetime.timedelta(days=1))
                       .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
                       .sign(radio.key, hashes.SHA256()))
        return certificate.public_bytes(serialization.Encoding.PEM).decode()

    def test_certificate_validity_is_enforced_once_the_clock_is_synchronized(self):
        marker = self.work / 'run'
        marker.mkdir()
        (marker / 'initial_time_synced').touch()
        with patch.dict(os.environ, {'MANET_TIME_RUN_DIR': str(marker)}), \
                patch.object(peer, 'utc_now', return_value=
                             self.radios['a'].root.not_valid_after_utc.replace(year=2099)):
            with self.assertRaisesRegex(peer.PeerError, 'outside its validity period'):
                peer.verify_radio(self.radios['b'].chain, self.radios['a'].root)
        self.assertEqual(peer.verify_radio(self.radios['b'].chain, self.radios['a'].root)[0],
                         self.radios['b'].radio_id)

    def test_the_radio_key_must_match_its_certificate(self):
        mixed = self.work / 'mixed'
        shutil.copytree(self.pki['a'], mixed)
        shutil.copy(self.pki['b'] / 'issuer.key', mixed / 'issuer.key')
        with self.assertRaisesRegex(peer.PeerError, 'key does not match'):
            peer.load_radio(mixed, hostname='x', mac='02:00:00:00:00:01')


class PhoneIssuerFetchTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        work = Path(scratch.name)
        self.vip = work / 'vip'
        self.vip.touch()
        self.registry = work / 'registry'
        self.issuers = work / trust.TRUST / 'issuers'
        self.issuers.mkdir(parents=True)
        conf = work / 'mesh.conf'
        conf.write_text('ipv4_network=192.0.2.0/24\n')
        self.radio = Mock(bridge_mac='02:00:00:00:00:01')
        for target, name, value in ((replica, 'VIP', self.vip), (replica, 'STATE', work),
                                    (trust, 'MESH_CONF', conf), (trust, 'REGISTRY', self.registry)):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name, patcher in (
                ('clock', patch.object(trust.time, 'monotonic', return_value=100)),
                ('read_issuers', patch.object(trust, 'read_issuers', return_value={})),
                ('parse_registry', patch.object(trust, 'parse_registry', wraps=trust.parse_registry)),
                ('load_radio', patch.object(peer, 'load_radio', return_value=self.radio)),
                ('call', patch.object(peer, 'fetch_radio', side_effect=self.prove)),
                ('store', patch.object(trust, 'store_on_host', side_effect=self.store_proven)),
                ('worker', patch.object(trust.threading, 'Thread'))):
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)
        self.fetcher = trust.PhoneIssuerFetch()

    def prove(self, address, *, radio, expect):
        number = int(address.rsplit('.', 1)[1])
        return peer.PeerRadio(str(number), f'radio-{number}', expect['bridge_mac'], f'{number:032x}')

    def store_proven(self, radio, issuer, host_stamp):
        return issuer.chain

    def announce(self, *nodes, addresses=None, fingerprints=None, inactive=()):
        now = time.clock_gettime(time.CLOCK_BOOTTIME)
        addresses = addresses or {}
        fingerprints = fingerprints or {}
        lines = []
        for number in nodes:
            prefix = f'NODE_0200000000{number:02x}'
            address = addresses.get(number, f'192.0.2.{number}')
            announced = fingerprints.get(number, f'{number:032x}')
            observed = now - 301 if number in inactive else now
            lines.extend([f"{prefix}_OBSERVED_AT_UPTIME='{observed}'",
                          f"{prefix}_IPV4_ADDRESS='{address}'", f"{prefix}_RADIO_CERT_FP='{announced}'"])
        self.registry.write_text('\n'.join(lines))

    def tick(self):
        self.worker.reset_mock()
        self.fetcher.kick()
        if self.worker.called:
            self.worker.assert_called_once()
            job = self.worker.call_args.kwargs
            with redirect_stderr(io.StringIO()):
                job['target'](*job['args'])

    def test_every_announced_fingerprint_is_already_stored(self):
        known = Mock()
        known.fingerprint.return_value = bytes.fromhex(f'{2:032x}') + bytes(16)
        self.read_issuers.return_value = {'2': (self.issuers / 'abc123ab.0', known)}
        self.announce(2)
        self.tick()
        self.call.assert_not_called()
        self.tick()
        self.worker.assert_not_called()

    def test_revoked_fingerprint_is_never_queued_for_fetch(self):
        self.announce(2)
        with patch.object(trust, 'revoked_fingerprints', return_value=[f'{2:032x}']), \
                patch.object(trust, 'apply_revocations'), \
                patch.object(copy, 'HANDOVER_LOCK', self.vip.parent / 'handover.lock'), \
                patch.object(copy, 'STATE', self.vip.parent):
            self.tick()
        self.call.assert_not_called()
        self.store.assert_not_called()
        self.parse_registry.assert_called_once_with(self.registry)

    def test_each_missing_fingerprint_is_fetched_once(self):
        self.announce(1, 2, 3, fingerprints={3: f'{2:032x}'})
        self.tick()
        self.call.assert_called_once_with('192.0.2.2', radio=self.radio,
                                          expect={'bridge_mac': '02:00:00:00:00:02'})
        self.announce(1, 2, 3, 4, fingerprints={3: f'{2:032x}'})
        self.tick()
        self.assertEqual([call.args[0] for call in self.call.call_args_list],
                         ['192.0.2.2', '192.0.2.4'])

    def test_four_per_pass_and_no_second_worker_or_rescan_for_queued_nodes(self):
        self.announce(2, 3, 4, 5, 6, 7)
        self.fetcher.kick()
        self.fetcher.kick()
        self.worker.assert_called_once()
        job = self.worker.call_args.kwargs
        job['target'](*job['args'])
        self.assertEqual(self.call.call_count, 4)
        self.tick()
        self.assertEqual(self.call.call_count, 6)
        self.parse_registry.assert_called_once_with(self.registry)

    def test_skips_outside_mesh_stale_and_own_nodes(self):
        self.announce(1, 2, 3, 4, addresses={2: '198.51.100.2'}, inactive=(3,))
        self.tick()
        self.call.assert_called_once_with('192.0.2.4', radio=self.radio,
                                          expect={'bridge_mac': '02:00:00:00:00:04'})

    def test_does_no_work_without_local_hosting(self):
        self.vip.unlink()
        self.announce(2)
        self.tick()
        self.worker.assert_not_called()
        self.parse_registry.assert_not_called()
        self.call.assert_not_called()

    def test_per_node_backoff_doubles_to_one_hour(self):
        self.announce(2, 3)
        self.call.side_effect = peer.PeerError('offline')
        self.tick()
        self.assertEqual(self.call.call_count, 2)
        self.announce(2)
        now = 100
        mac = '02:00:00:00:00:02'
        for index, delay in enumerate((30, 60, 120, 240, 480, 960, 1920, 3600, 3600)):
            with self.subTest(delay=delay):
                self.assertEqual(self.fetcher.retry[mac], (now + delay, delay))
                self.clock.return_value = now + delay - 1
                self.tick()
                self.assertEqual(self.call.call_count, index + 2)
                now += delay
                self.clock.return_value = now
                self.tick()
                self.assertEqual(self.call.call_count, index + 3)

    def test_retry_table_is_bounded(self):
        self.announce(2, 3, 4)
        self.call.side_effect = peer.PeerError('offline')
        with patch.object(trust, 'MAX_RADIOS', 2):
            self.tick()
            self.announce(2, 3, 4)
            self.clock.return_value = 129
            self.tick()
            self.assertEqual(self.call.call_count, 2)
        self.assertEqual(set(self.fetcher.retry), {'02:00:00:00:00:02', '02:00:00:00:00:03'})

    def test_mismatched_fingerprint_is_stored_but_still_backs_off(self):
        self.announce(2, fingerprints={2: 'ff' * 16})
        self.tick()
        self.store.assert_called_once()
        self.assertEqual(self.fetcher.known['2'], f'{2:032x}')
        self.assertEqual(self.fetcher.retry['02:00:00:00:00:02'], (130, 30))
        self.clock.return_value = 129
        self.announce(2, fingerprints={2: 'ff' * 16})
        self.tick()
        self.call.assert_called_once()
        self.clock.return_value = 130
        self.tick()
        self.assertEqual(self.call.call_count, 2)
        self.assertEqual(self.fetcher.retry['02:00:00:00:00:02'], (190, 60))


if __name__ == '__main__':
    unittest.main()
