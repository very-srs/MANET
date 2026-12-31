"""MANET's OTS client policy, run from patch 0001 against a stand-in user store."""

import datetime
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch
from urllib.parse import quote_from_bytes

PATCH = Path(__file__).resolve().parents[1] / 'share/manet/ots/0001-mesh-client-certificate-policy.patch'


class IntegrityError(Exception):
    """Stand-in for sqlalchemy.exc.IntegrityError."""


def load_policy():
    """Return the mesh_client_policy module that patch 0001 adds to OTS."""
    text = PATCH.read_text()
    start = text.index('+++ b/opentakserver/mesh_client_policy.py\n')
    body = text[text.index('\n', text.index('@@', start)) + 1:]
    lines = []
    for line in body.splitlines():
        if not line.startswith('+'):
            break
        lines.append(line[1:])
    extensions = types.ModuleType('opentakserver.extensions')
    extensions.db = Mock()
    exc = types.ModuleType('sqlalchemy.exc')
    exc.IntegrityError = IntegrityError
    module = types.ModuleType('mesh_client_policy')
    stubs = {'opentakserver': types.ModuleType('opentakserver'), 'opentakserver.extensions': extensions,
             'flask': types.SimpleNamespace(current_app=None, g=None, request=None),
             'sqlalchemy': types.ModuleType('sqlalchemy'), 'sqlalchemy.exc': exc}
    # Swap in only the stubs. Restoring all of sys.modules would also drop
    # cryptography if this import loaded it first, and a later import would
    # bring different exception classes than the ones the policy catches.
    saved = {name: sys.modules.get(name) for name in stubs}
    sys.modules.update(stubs)
    try:
        exec(compile('\n'.join(lines) + '\n', str(PATCH), 'exec'), module.__dict__)
    finally:
        for name, original in saved.items():
            if original is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original
    return module


class User:
    def __init__(self, username, roles=('user',), active=True):
        self.username, self.roles, self.active = username, tuple(roles), active

    def has_role(self, role):
        return role in self.roles


class Store:
    """The parts of OTS's Flask-Security datastore the policy uses."""

    def __init__(self):
        self.users = {}

    def find_user(self, username):
        return self.users.get(username)

    def create_user(self, username, password, roles):
        self.users[username] = User(username, roles)
        self.created = (username, password, tuple(roles))
        return self.users[username]


def leaf(name='Red-1', units=('MANET EUD',), ca=False, usages='client', names=None, issuer=None):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    subject = [x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, unit) for unit in units]
    subject += [x509.NameAttribute(NameOID.COMMON_NAME, value) for value in (names or [name])]
    now = datetime.datetime.now(datetime.timezone.utc)
    issuer_name, issuer_key = (issuer[0].subject, issuer[1]) if issuer else (x509.Name(subject), key)
    builder = (x509.CertificateBuilder().subject_name(x509.Name(subject)).issuer_name(issuer_name)
               .public_key(key.public_key()).serial_number(1)
               .not_valid_before(now).not_valid_after(now + datetime.timedelta(days=1))
               .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True))
    if usages:
        oid = ExtendedKeyUsageOID.CLIENT_AUTH if usages == 'client' else ExtendedKeyUsageOID.SERVER_AUTH
        builder = builder.add_extension(x509.ExtendedKeyUsage([oid]), critical=False)
    return builder.sign(issuer_key, hashes.SHA256())


class PolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.policy = load_policy()

    def setUp(self):
        self.store = Store()
        self.app = Mock()
        self.app.security.datastore = self.store
        self.app.config = {'OTS_SSL_CERT_HEADER': 'X-Ssl-Cert'}
        self.policy.current_app = self.app

    def authorize(self, certificate):
        with patch.object(self.policy, 'current_radio_issuer', return_value=True):
            return self.policy.authorize_mesh_client(self.app, certificate)

    def forwarded(self, certificate):
        from cryptography.hazmat.primitives.serialization import Encoding
        encoded = quote_from_bytes(certificate.public_bytes(Encoding.PEM), safe='')
        self.policy.request = types.SimpleNamespace(headers={'X-Ssl-Cert': encoded})
        self.policy.g = types.SimpleNamespace()
        return self.policy.mesh_client_certificate()

    def test_download_without_a_marti_hook_and_reuse_within_one_request(self):
        client = leaf()
        with patch.object(self.policy, 'current_radio_issuer', return_value=True) as check:
            parsed = self.forwarded(client)
            self.assertEqual(parsed, client)
            self.assertEqual(self.store.created, ('Red-1', None, ('user',)))
            self.assertIs(self.policy.mesh_client_certificate(), parsed)
            check.assert_called_once_with(client)
            self.store.users['Red-1'].active = False
            self.assertIsNone(self.forwarded(client))

    def test_forwarded_certificate_must_identify_an_ordinary_eud(self):
        self.store.users['Lead'] = User('Lead', roles=('administrator',))
        with patch.object(self.policy, 'current_radio_issuer', return_value=True):
            self.assertIsNone(self.forwarded(leaf('Lead')))
            self.assertIsNone(self.forwarded(leaf(units=('MANET Radio',))))
        self.assertEqual(list(self.store.users), ['Lead'])

    def test_absent_or_malformed_header_is_refused(self):
        for headers in ({}, {'X-Ssl-Cert': 'bad%0Acertificate'}):
            with self.subTest(headers=headers):
                self.policy.request = types.SimpleNamespace(headers=headers)
                self.policy.g = types.SimpleNamespace()
                self.assertIsNone(self.policy.mesh_client_certificate())
                self.assertEqual(self.store.users, {})

    def test_a_client_with_a_valid_signature_must_still_have_a_current_issuer(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.serialization import Encoding
        from cryptography.x509.oid import NameOID

        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'MANET Radio ' + '12' * 16)])
        now = datetime.datetime.now(datetime.timezone.utc)
        issuer = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
                  .public_key(key.public_key()).serial_number(1).not_valid_before(now)
                  .not_valid_after(now + datetime.timedelta(days=1)).sign(key, hashes.SHA256()))
        client = leaf(issuer=(issuer, key))
        client.verify_directly_issued_by(issuer)
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory) / 'clients.pem'
            bundle.write_bytes(issuer.public_bytes(Encoding.PEM))
            with patch.dict('os.environ', OTS_MESH_CLIENT_CAPATH=str(Path(directory) / 'issuers')):
                self.assertEqual(self.forwarded(client), client)
                replacement = bundle.with_suffix('.new')
                replacement.write_bytes(leaf().public_bytes(Encoding.PEM))
                replacement.replace(bundle)
                self.assertIsNone(self.forwarded(client))

    def test_a_phone_certificate_becomes_an_ordinary_user_once(self):
        user = self.authorize(leaf('Red-1'))
        self.assertEqual(self.store.created, ('Red-1', None, ('user',)))
        self.assertIs(self.authorize(leaf('Red-1')), user)
        self.assertEqual(list(self.store.users), ['Red-1'])

    def test_only_radio_issued_phone_certificates_are_accepted(self):
        for label, certificate in (
                ('no unit', leaf(units=())), ('other unit', leaf(units=('MANET Radio',))),
                ('two units', leaf(units=('MANET EUD', 'MANET EUD'))), ('a CA', leaf(ca=True)),
                ('server only', leaf(usages='server')), ('no usage', leaf(usages=None)),
                ('a space', leaf('Red 1')), ('two names', leaf(names=['Red-1', 'Blue-2']))):
            with self.subTest(label):
                self.assertIsNone(self.authorize(certificate))
                self.assertEqual(self.store.users, {})

    def test_a_deactivated_user_is_refused(self):
        self.store.users['Red-1'] = User('Red-1', active=False)
        self.assertIsNone(self.authorize(leaf('Red-1')))

    def test_a_certificate_never_signs_in_as_an_administrator(self):
        self.store.users['administrator'] = User('administrator', roles=('administrator',))
        self.store.users['Lead'] = User('Lead', roles=('user', 'administrator'))
        for name in ('administrator', 'Lead'):
            with self.subTest(name):
                self.assertIsNone(self.authorize(leaf(name)))

    def test_a_user_created_by_a_simultaneous_connection_is_used(self):
        other = User('Red-1')

        def race(**_fields):
            self.store.users['Red-1'] = other
            raise IntegrityError()
        self.store.create_user = race
        self.assertIs(self.authorize(leaf('Red-1')), other)

    def test_the_policy_is_on_only_when_the_deployment_asks(self):
        for value, expected in ((None, False), ('0', False), ('1', True)):
            environment = {} if value is None else {'OTS_MESH_CLIENTS': value}
            with self.subTest(value), patch.dict('os.environ', environment, clear=True):
                self.assertEqual(self.policy.mesh_clients_enabled(), expected)


if __name__ == '__main__':
    unittest.main()
