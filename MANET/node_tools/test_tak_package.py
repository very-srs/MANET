"""ATAK connection packages issued by a radio for its own phones."""

from contextlib import redirect_stderr
from email.message import Message
import io
import importlib.util
from io import BytesIO
import json
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from xml.etree import ElementTree
from zipfile import ZipFile

import manet_ots_peer as peer
import manet_ots_trust as trust
import manet_tak_package as package
from test_ots_client_policy import Store, load_policy
from test_ots_peer import BUNDLE, PASSPHRASE, mesh_pki

build_package = package.build_package


def status_page():
    """Load mesh-status.py as a module."""
    spec = importlib.util.spec_from_file_location('tak_package_status', Path(__file__).with_name('mesh-status.py'))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


@unittest.skipUnless(shutil.which('openssl'), 'OpenSSL is required')
class ProvisionedRadio(unittest.TestCase):
    """A radio provisioned by the flasher for a mesh that runs OTS."""

    @classmethod
    def setUpClass(cls):
        work = tempfile.TemporaryDirectory()
        cls.addClassCleanup(work.cleanup)
        cls.work = Path(work.name)
        pki = mesh_pki()
        profile = cls.work / 'profile'
        profile.mkdir(mode=0o700)
        pki.create(profile, PASSPHRASE)
        cls.pki = cls.work / 'pki'
        cls.pki.mkdir(mode=0o700)
        for name, data in pki.issue(profile, PASSPHRASE, 'tak.mesh.local', BUNDLE).items():
            (cls.pki / name).write_bytes(data)
        cls.radio = peer.load_radio(cls.pki, hostname='a', mac='02:00:00:00:00:01')


    @classmethod
    def build(cls, callsign, pki):
        load_radio = peer.load_radio
        with patch.object(peer, 'load_radio', side_effect=lambda path:
                          load_radio(path, hostname='a', mac='02:00:00:00:00:01')):
            return build_package(callsign, pki)


class PackageTests(ProvisionedRadio):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.filename, cls.data = cls.build('Red-1.a_b', cls.pki)
        cls.zip = ZipFile(BytesIO(cls.data))

    def preferences(self):
        root = ElementTree.fromstring(self.zip.read('certs/manet.pref'))
        return {section.get('name'): {entry.get('key'): (entry.get('class'), entry.text) for entry in section}
                for section in root}

    def client(self):
        from cryptography.hazmat.primitives.serialization import pkcs12
        password = self.preferences()['cot_streams']['clientPassword0'][1].encode()
        name = self.preferences()['cot_streams']['certificateLocation0'][1].removeprefix('cert/')
        return pkcs12.load_pkcs12(self.zip.read('certs/' + name), password)

    def test_the_manifest_lists_every_file_in_the_package(self):
        manifest = ElementTree.fromstring(self.zip.read('MANIFEST/manifest.xml'))
        listed = {content.get('zipEntry') for content in manifest.iter('Content')}
        self.assertEqual(listed | {'MANIFEST/manifest.xml'}, set(self.zip.namelist()))
        self.assertEqual(self.filename, 'Red-1.a_b-ATAK.zip')

    def test_the_package_sets_the_callsign_and_a_tls_stream_to_the_tak_name(self):
        prefs = self.preferences()
        stream = prefs['cot_streams']
        self.assertEqual(stream['connectString0'], ('class java.lang.String', 'tak.mesh.local:8089:ssl'))
        self.assertEqual(stream['count'], ('class java.lang.Integer', '1'))
        self.assertEqual(stream['enabled0'], ('class java.lang.Boolean', 'true'))
        self.assertEqual(stream['caLocation0'][1], 'cert/' + package.TRUSTSTORE)
        self.assertNotIn('enrollForCertificateWithTrust0', stream)
        self.assertEqual(prefs['com.atakmap.app_preferences']['locationCallsign'],
                         ('class java.lang.String', 'Red-1.a_b'))
        # ATAK resolves cert/ locations against the files in the package.
        for key in ('caLocation0', 'certificateLocation0'):
            self.assertIn('certs/' + stream[key][1].removeprefix('cert/'), self.zip.namelist())

    def test_atak_gets_its_plugins_from_the_tak_server(self):
        prefs = self.preferences()['com.atakmap.app_preferences']
        self.assertEqual(prefs['appMgmtEnableUpdateServer'], ('class java.lang.Boolean', 'true'))
        self.assertEqual(prefs['atakUpdateServerUrl'],
                         ('class java.lang.String', 'https://tak.mesh.local:8443/api/packages'))
        # ATAK deletes a truststore once the stream has imported it, so a
        # second reference to the file would find nothing.
        self.assertNotIn('updateServerCaLocation', prefs)

    def test_the_client_certificate_names_the_phone_and_carries_the_radio_issuer(self):
        from cryptography import x509
        from cryptography.x509.oid import NameOID
        client = self.client()
        leaf = client.cert.certificate
        self.assertEqual(client.cert.friendly_name, 'Red-1.a_b'.encode())
        self.assertEqual(leaf.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value,
                         'Red-1.a_b')
        self.assertEqual(leaf.subject.get_attributes_for_oid(NameOID.ORGANIZATIONAL_UNIT_NAME)[0].value,
                         package.EUD_UNIT)
        self.assertEqual(client.key.public_key().public_numbers(), leaf.public_key().public_numbers())
        issuer = x509.load_pem_x509_certificate((self.pki / 'issuer.pem').read_bytes())
        self.assertEqual([extra.certificate for extra in client.additional_certs], [issuer])
        leaf.verify_directly_issued_by(issuer)
        issuer_ski = issuer.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value
        self.assertEqual(leaf.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier).value,
                         x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(issuer_ski))
        self.assertFalse(leaf.extensions.get_extension_for_class(x509.BasicConstraints).value.ca)
        self.assertEqual((leaf.not_valid_before_utc, leaf.not_valid_after_utc),
                         (issuer.not_valid_before_utc, issuer.not_valid_after_utc))

    def test_the_truststore_holds_only_the_named_mesh_root(self):
        from cryptography.hazmat.primitives.serialization import pkcs12
        password = self.preferences()['cot_streams']['caPassword0'][1].encode()
        store = pkcs12.load_pkcs12(self.zip.read('certs/' + package.TRUSTSTORE), password)
        self.assertIsNone(store.key)
        self.assertIsNone(store.cert)
        self.assertEqual([(entry.certificate, entry.friendly_name) for entry in store.additional_certs],
                         [(self.radio.root, b'MANET mesh root')])

    def test_the_certificate_is_for_clients_only(self):
        from cryptography.hazmat.primitives.serialization import Encoding
        leaf = self.work / 'leaf.pem'
        leaf.write_bytes(self.client().cert.certificate.public_bytes(Encoding.PEM))
        verify = ['openssl', 'verify', '-CAfile', str(self.pki / 'root.pem'),
                  '-untrusted', str(self.pki / 'issuer.pem')]
        result = subprocess.run(verify + ['-purpose', 'sslclient', str(leaf)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = subprocess.run(verify + ['-purpose', 'sslserver', str(leaf)], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)

    def server_context(self, *, cafile=None, capath=None):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_cert_chain(self.pki / 'ots-server.pem', self.pki / 'ots-server.key')
        context.load_verify_locations(cafile=cafile or self.pki / 'root.pem', capath=capath)
        return context

    def phone_context(self):
        from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

        client = self.client()
        leaf_file = self.work / 'phone.pem'
        leaf_file.write_bytes(client.key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
                              + client.cert.certificate.public_bytes(Encoding.PEM))
        phone = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        phone.load_verify_locations(cafile=self.pki / 'root.pem')
        phone.load_cert_chain(leaf_file)
        return phone

    def assert_phone_handshake(self, server, phone, *, accepted):
        seen = {}

        def handshake(connection):
            try:
                with server.wrap_socket(connection, server_side=True) as tls:
                    seen['subject'] = dict(item[0] for item in tls.getpeercert()['subject'])
                    tls.sendall(b'+')
            except ssl.SSLCertVerificationError as error:
                seen['error'] = error.verify_message

        server_end, phone_end = socket.socketpair()
        with server_end, phone_end:
            for end in (server_end, phone_end):
                end.settimeout(5)
            thread = threading.Thread(target=handshake, args=(server_end,))
            thread.start()
            try:
                if accepted:
                    with phone.wrap_socket(phone_end, server_hostname='tak.mesh.local') as tls:
                        self.assertEqual(tls.recv(1), b'+')
                else:
                    with self.assertRaisesRegex(ssl.SSLError, 'UNKNOWN_CA'):
                        with phone.wrap_socket(phone_end, server_hostname='tak.mesh.local') as tls:
                            tls.recv(1)
            finally:
                thread.join(6)
        self.assertFalse(thread.is_alive())
        if accepted:
            self.assertEqual(seen, {'subject': {'organizationalUnitName': package.EUD_UNIT,
                                               'commonName': 'Red-1.a_b'}})
        else:
            self.assertEqual(seen, {'error': 'unable to get local issuer certificate'})

    def test_leaf_only_handshake_requires_the_radio_issuer(self):
        phone = self.phone_context()
        self.assert_phone_handshake(self.server_context(), phone, accepted=False)
        bundle = self.work / 'ca.pem'
        bundle.write_bytes((self.pki / 'root.pem').read_bytes() + (self.pki / 'issuer.pem').read_bytes())
        self.assert_phone_handshake(self.server_context(cafile=bundle), phone, accepted=True)

    def test_existing_context_accepts_a_new_issuer_from_the_hash_directory(self):
        with tempfile.TemporaryDirectory(dir=self.work) as scratch:
            state = Path(scratch)
            issuers = state / trust.TRUST / 'issuers'
            issuers.mkdir(parents=True)
            server = self.server_context(capath=issuers)
            phone = self.phone_context()
            self.assert_phone_handshake(server, phone, accepted=False)
            trust.store_radio(state, self.radio.root, self.radio.radio_id, self.radio.chain)
            self.assert_phone_handshake(server, phone, accepted=True)

    def test_packages_refuse_a_mismatched_radio_key_or_id(self):
        for name, data, error in (
                ('issuer.key', (self.pki / 'ots-server.key').read_bytes(), 'key does not match'),
                ('radio-id', b'0' * 32 + b'\n', 'does not match this radio ID')):
            with self.subTest(name=name), tempfile.TemporaryDirectory(dir=self.work) as scratch:
                pki = Path(scratch) / 'pki'
                shutil.copytree(self.pki, pki)
                (pki / name).write_bytes(data)
                with self.assertRaisesRegex(peer.PeerError, error):
                    self.build('Red-1.a_b', pki)

    def test_each_package_has_its_own_key(self):
        _, other = self.build('Red-1.a_b', self.pki)
        first = self.client().cert.certificate
        self.zip, saved = ZipFile(BytesIO(other)), self.zip
        try:
            self.assertNotEqual(self.client().cert.certificate.public_key().public_numbers(),
                                first.public_key().public_numbers())
        finally:
            self.zip = saved

    def test_ots_signs_the_phone_in_as_its_callsign(self):
        policy = load_policy()
        app = Mock()
        app.security.datastore = Store()
        bundle = self.work / trust.TRUST / 'clients.pem'
        bundle.parent.mkdir(parents=True)
        bundle.write_bytes((self.pki / 'root.pem').read_bytes() + (self.pki / 'issuer.pem').read_bytes())
        with patch.dict('os.environ', OTS_MESH_CLIENT_CAPATH=str(bundle.parent / 'issuers')):
            user = policy.authorize_mesh_client(app, self.client().cert.certificate)
        self.assertEqual((user.username, user.roles), ('Red-1.a_b', ('user',)))


class StatusPageTests(ProvisionedRadio):
    PHONE = '192.0.2.5'

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.web = status_page()

    def setUp(self):
        pool = self.work / 'dhcp.conf'
        pool.write_text('dhcp-range=192.0.2.2,192.0.2.8,255.255.255.0,12h\n')
        for target, name, value in (
                (self.web, 'ATAK_DHCP_CONF', pool),
                (self.web.tak_package, 'available', lambda **_: True),
                (self.web.tak_package, 'build_package', lambda callsign: self.build(callsign, self.pki))):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def post(self, body=None, client=PHONE, origin='http://manet.local', content_type='application/json'):
        handler = object.__new__(self.web.MeshHandler)
        handler.path = '/api/atak/package'
        handler.client_address = (client, 12345)
        handler.headers = Message()
        for name, value in (('Host', 'manet.local'), ('Content-Type', content_type), ('Origin', origin)):
            handler.headers[name] = value
        handler._body = json.dumps({'callsign': 'Blue-2'} if body is None else body).encode()
        handler._body_length = len(handler._body)
        handler.wfile = BytesIO()
        for method in ('send_json', 'send_403', 'send_busy', 'send_response', 'send_header', 'end_headers'):
            setattr(handler, method, Mock())
        handler._do_POST()
        return handler

    def status(self, handler):
        return handler.send_json.call_args.kwargs.get('status', 200)

    def test_the_callsign_row_appears_only_on_a_mesh_with_ots(self):
        page = self.web.render_status_page()
        self.assertIn('<label for="device-name">Radio Device Name</label>', page)
        self.assertNotIn('operator name', page.lower())
        for available, shown in ((True, True), (False, False)):
            with self.subTest(available=available), patch.object(self.web.tak_package, 'available', lambda **_: available):
                page = self.web.render_status_page()
                self.assertEqual('<label for="atak-callsign">ATAK Callsign</label>' in page, shown)
                self.assertEqual('Generate ATAK package</button>' in page, shown)
                self.assertNotIn('__ATAK_PACKAGE_FORM__', page)

    def get_certificate(self, client=PHONE, available=True):
        handler = object.__new__(self.web.MeshHandler)
        handler.path = package.CERTIFICATE_PATH
        handler.client_address = (client, 12345)
        handler.headers = Message()
        handler.wfile = BytesIO()
        for method in ('send_json', 'send_403', 'send_response', 'send_header', 'end_headers'):
            setattr(handler, method, Mock())
        with patch.object(self.web.tak_package, 'available', lambda **_: available):
            handler._do_GET()
        return handler

    def test_a_device_downloads_only_the_public_mesh_certificate(self):
        import manet_manage
        from cryptography import x509
        root = (self.pki / 'root.pem').read_bytes()
        real = package.mesh_certificate
        with patch.object(package, 'mesh_certificate', lambda: real(self.pki)):
            handler = self.get_certificate()
        handler.send_response.assert_called_once_with(200)
        headers = dict(call.args for call in handler.send_header.call_args_list)
        self.assertEqual(headers['Content-Type'], 'application/x-x509-ca-cert')
        # An attachment would keep an iPhone from offering to install it.
        self.assertNotIn('Content-Disposition', headers)
        served = handler.wfile.getvalue()
        self.assertEqual(x509.load_pem_x509_certificate(served), x509.load_pem_x509_certificate(root))
        # A key left in that file by mistake stays on the radio.
        mixed = self.pki / 'mixed'
        mixed.mkdir()
        (mixed / 'issuer.pem').write_bytes((self.pki / 'issuer.pem').read_bytes())
        (mixed / 'root.pem').write_bytes(root + b'-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n')
        self.assertNotIn(b'PRIVATE', real(mixed))
        # Only the root itself, never a radio's issuer or a choice of several.
        issuer = (self.pki / 'issuer.pem').read_bytes()
        for wrong in (issuer, issuer + root, root + issuer, b''):
            (mixed / 'root.pem').write_bytes(wrong)
            with self.assertRaises(ValueError):
                real(mixed)
        self.get_certificate(client='192.0.2.200').send_403.assert_called_once_with()
        self.assertEqual(self.status(self.get_certificate(available=False)), 404)
        for page in (self.web.render_status_page, manet_manage.render_dashboard):
            for available in (True, False):
                with patch.object(package, 'available', lambda **_: available):
                    text = page()
                self.assertEqual('href="/mesh-certificate.crt"' in text, available)
                self.assertNotIn('__MESH_CERTIFICATE__', text)

    def test_the_page_shows_and_checks_the_same_callsign_rules_as_the_radio(self):
        import re
        form = self.web.ATAK_PACKAGE_FORM
        pattern = re.search(r'pattern="([^"]+)"', form)[1]
        help_text = ' '.join(re.search(r'id="atak-package-help"[^>]*>([^<]+)<', form)[1].split())
        self.assertIn('Up to 24 letters, digits, dots, dashes or underscores, starting with a letter or digit.',
                      help_text)
        self.assertIn('"administrator"', help_text)
        for callsign in ('A', 'Red-1.a_b', 'x' * 24, '', ' Red', 'Red 1', '-Red', 'x' * 25, '../x', 'Rød'):
            with self.subTest(callsign=callsign):
                try:
                    package.check_callsign(callsign)
                    accepted = True
                except ValueError:
                    accepted = False
                self.assertEqual(bool(re.fullmatch(pattern, callsign)), accepted)

    def test_a_phone_on_this_radio_downloads_its_package(self):
        handler = self.post()
        handler.send_response.assert_called_once_with(200)
        headers = dict(call.args for call in handler.send_header.call_args_list)
        self.assertEqual(headers['Content-Type'], 'application/zip')
        self.assertEqual(headers['Content-Disposition'], 'attachment; filename="Blue-2-ATAK.zip"')
        self.assertEqual(headers['Cache-Control'], 'no-store')
        data = handler.wfile.getvalue()
        self.assertEqual(int(headers['Content-Length']), len(data))
        self.assertIn(b'<entry key="locationCallsign" class="class java.lang.String">Blue-2</entry>',
                      ZipFile(BytesIO(data)).read('certs/manet.pref'))

    def test_other_radios_and_foreign_pages_cannot_obtain_a_package(self):
        handler = self.post(client='192.0.2.40')
        handler.send_403.assert_called_once_with()
        handler.send_response.assert_not_called()
        for options, expected in (({'origin': 'http://evil.example'}, 403),
                                  ({'content_type': 'text/plain'}, 415)):
            with self.subTest(options=options):
                handler = self.post(**options)
                self.assertEqual(self.status(handler), expected)
                handler.send_response.assert_not_called()

    def test_a_bad_request_is_refused_with_a_reason(self):
        for body in ({'callsign': 'Blue 2'}, {'callsign': 'Blue-2', 'team': 'Cyan'}, ['Blue-2'], {'callsign': 2}):
            with self.subTest(body=body):
                handler = self.post(body)
                self.assertEqual(self.status(handler), 400)
                self.assertIn('error', handler.send_json.call_args.args[0])

    def test_a_mesh_without_ots_offers_no_package(self):
        with patch.object(self.web.tak_package, 'available', lambda **_: False):
            self.assertEqual(self.status(self.post()), 409)

    def test_one_package_is_made_at_a_time(self):
        self.assertTrue(self.web.TAK_PACKAGE_BUILD.acquire(blocking=False))
        try:
            handler = self.post()
        finally:
            self.web.TAK_PACKAGE_BUILD.release()
        handler.send_busy.assert_called_once()
        handler.send_response.assert_not_called()
        self.post().send_response.assert_called_once_with(200)

    def test_a_radio_that_cannot_issue_says_so_without_details(self):
        def refuse(callsign):
            raise peer.PeerError('The radio key does not match its certificate')
        with patch.object(self.web.tak_package, 'build_package', refuse), redirect_stderr(io.StringIO()) as log:
            handler = self.post()
        self.assertIn('radio key does not match', log.getvalue())
        self.assertEqual(self.status(handler), 503)
        self.assertEqual(handler.send_json.call_args.args[0], {'error': 'This radio cannot issue ATAK certificates'})

class CallsignTests(unittest.TestCase):
    def test_callsigns_must_suit_atak_and_an_ots_user_name(self):
        for callsign in ('A', 'Red-1.a_b', 'x' * 24):
            self.assertEqual(package.check_callsign(callsign), callsign)
        for callsign in ('', ' Red', 'Red 1', '-Red', 'x' * 25, '../x', 'Rød', None, 7):
            with self.subTest(callsign=callsign), self.assertRaisesRegex(ValueError, 'callsign'):
                package.check_callsign(callsign)

    def test_the_ots_administrator_name_is_reserved(self):
        for callsign in ('administrator', 'Administrator'):
            with self.subTest(callsign=callsign), self.assertRaisesRegex(ValueError, 'reserved'):
                package.check_callsign(callsign)

    def test_only_a_mesh_with_ots_offers_packages(self):
        with tempfile.TemporaryDirectory() as directory:
            pki, ready = Path(directory), Path(directory) / 'compose.env'
            with patch.object(package, 'OTS_INSTALLED', ready):
                self.assertFalse(package.available(True, pki))
                # Every radio is flashed with the server's name and certificate.
                (pki / 'ots-host').write_text('tak.mesh.local\n')
                self.assertFalse(package.available(False, pki))
                self.assertTrue(package.available(True, pki))
                ready.touch()
                self.assertTrue(package.available(False, pki))
                ready.unlink()
                (pki / 'ots-bundle.sha256').write_text('a' * 64)
                self.assertTrue(package.available(False, pki))

    def test_a_bad_callsign_is_refused_before_any_key_is_read(self):
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(ValueError, 'callsign'):
            package.build_package('Red 1', directory)


if __name__ == '__main__':
    unittest.main()
