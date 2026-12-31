"""Build ATAK connection packages for phones attached to this radio.

The radio issues each phone a client certificate from its own intermediate.
The package carries the chain, the mesh root as the phone's truststore, a TLS
stream to the mesh's TAK name, the TAK server as the source of plugins, and
the phone's ATAK callsign.
"""
from io import BytesIO
from pathlib import Path
import re
import secrets
import uuid
from xml.etree.ElementTree import Element, SubElement, tostring
from zipfile import ZIP_DEFLATED, ZipFile

import manet_ots_peer as peer

PKI = Path('/etc/manet/tak-pki')
OTS_INSTALLED = Path('/var/lib/manet-ots/compose.env')
STREAM_PORT = 8089
WEB_PORT = 8443
# OTS accepts only certificates with this unit, not a radio's own service
# and replication certificates. Patch 0001 of the OTS build checks it.
EUD_UNIT = 'MANET EUD'
CALLSIGN = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,23}')
HOST = re.compile(r'[A-Za-z0-9][A-Za-z0-9.-]{0,252}')
TRUSTSTORE = 'manet-mesh-root.p12'
# The OTS administrator account signs in with the admin password only.
RESERVED = {'administrator'}
# The link has no download attribute and the response no attachment header, so
# iPhones and Firefox open their own certificate installer.
CERTIFICATE_PATH = '/mesh-certificate.crt'
CERTIFICATE_HELP = f"""<div class="mesh-certificate">
  <a class="perf-link-btn btn" id="mesh-certificate-download" href="{CERTIFICATE_PATH}">Download mesh certificate</a>
  <p>For the TAK server's web page. Browsers warn about that page until your device trusts
    this mesh. ATAK does not need it. Install it only for a mesh whose owner you trust.</p>
  <details><summary>How to install it</summary>
  <details><summary>Android</summary><ol>
    <li>Download the certificate. If the browser warns about the file, keep it.</li>
    <li>In the phone's Settings, search for <b>CA certificate</b>.</li>
    <li>Choose <b>CA certificate</b>, <b>Install anyway</b>, then the downloaded file.</li>
  </ol></details>
  <details><summary>iPhone and iPad</summary><ol>
    <li>Download the certificate with Safari and choose <b>Allow</b>.</li>
    <li>In Settings, open <b>Profile Downloaded</b> and choose <b>Install</b>.</li>
    <li>In Settings, open <b>General</b>, <b>About</b>, <b>Certificate Trust Settings</b> and
      turn on the certificate whose name starts with <b>MANET Mesh</b>.</li>
  </ol></details>
  <details><summary>Windows</summary><ol>
    <li>Download the certificate, open it and choose <b>Install Certificate</b>.</li>
    <li>Choose <b>Current User</b>, then <b>Place all certificates in the following store</b>.</li>
    <li>Browse to <b>Trusted Root Certification Authorities</b>, finish, and answer <b>Yes</b>.</li>
    <li>Restart the browser.</li>
  </ol></details>
  <details><summary>Mac</summary><ol>
    <li>Download the certificate and open it. Keychain Access adds it.</li>
    <li>In Keychain Access, open the certificate whose name starts with <b>MANET Mesh</b>.</li>
    <li>Under <b>Trust</b>, choose <b>Always Trust</b>, then close the window.</li>
  </ol></details>
  <details><summary>Chrome on Linux</summary><ol>
    <li>Download the certificate.</li>
    <li>In Chrome's settings, search for <b>Manage certificates</b> and open it.</li>
    <li>Under <b>Local certificates</b>, open <b>Custom</b>, then <b>Trusted Certificates</b>.</li>
    <li>Choose <b>Import</b> and the downloaded file.</li>
  </ol></details>
  <details><summary>Firefox on any computer</summary><ol>
    <li>Download the certificate. Firefox may offer to trust it right away.</li>
    <li>Otherwise open Firefox's settings and search for <b>certificates</b>.</li>
    <li>Under <b>Authorities</b>, import the file and trust it to identify websites.</li>
  </ol></details>
  </details>
</div>
"""


def available(hosted=False, pki=PKI):
    """Return whether this mesh runs OTS, so a package has a server to name.

    Every radio gets the name and certificates when it is flashed. Only a
    chosen or finished installation here, or a host that announced itself
    (hosted), shows that the mesh uses them.
    """
    pki = Path(pki)
    return (pki / 'ots-host').is_file() and (
        hosted or OTS_INSTALLED.is_file() or (pki / 'ots-bundle.sha256').is_file())


def mesh_certificate(pki=PKI):
    """Return the mesh root certificate, which is public, as PEM."""
    from cryptography import x509
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.serialization import Encoding
    roots = x509.load_pem_x509_certificates((Path(pki) / 'root.pem').read_bytes())
    if len(roots) != 1:
        raise ValueError('root.pem must hold exactly one certificate')
    issuer = x509.load_pem_x509_certificate((Path(pki) / 'issuer.pem').read_bytes())
    try:
        # A radio of this mesh was certified by this root, not by another one.
        for certificate in (*roots, issuer):
            certificate.verify_directly_issued_by(roots[0])
    except (InvalidSignature, TypeError) as error:
        raise ValueError('root.pem is not the mesh root') from error
    # Written out again, so nothing else in the file can ever be served.
    return roots[0].public_bytes(Encoding.PEM)


def check_callsign(callsign):
    """Return a callsign that ATAK and an OTS user name both accept."""
    if not isinstance(callsign, str) or not CALLSIGN.fullmatch(callsign):
        raise ValueError('Use a callsign of up to 24 letters, digits, dots, dashes or underscores, '
                         'starting with a letter or digit')
    if callsign.lower() in RESERVED:
        raise ValueError(f'The callsign {callsign} is reserved for the OpenTAKServer administrator')
    return callsign


def client_certificate(issuer, issuer_key, name):
    """Issue a phone client key and certificate from its authorized CA."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    # The issuer's window does not depend on this radio's clock being set.
    certificate = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, EUD_UNIT),
                                 x509.NameAttribute(NameOID.COMMON_NAME, name)]))
        .issuer_name(issuer.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(issuer.not_valid_before_utc)
        .not_valid_after(issuer.not_valid_after_utc)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=False,
                                     data_encipherment=False, key_agreement=False, key_cert_sign=False,
                                     crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(
            issuer.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value), critical=False)
        .sign(issuer_key, hashes.SHA256())
    )
    return key, certificate


def keystore(password, name, key=None, certificate=None, cas=()):
    """Write a PKCS #12 file in the legacy format that Android reads."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.serialization import PrivateFormat, pkcs12
    encryption = (PrivateFormat.PKCS12.encryption_builder().kdf_rounds(2048)
                  .key_cert_algorithm(pkcs12.PBES.PBESv1SHA1And3KeyTripleDESCBC)
                  .hmac_hash(hashes.SHA1()).build(password.encode('ascii')))
    return pkcs12.serialize_key_and_certificates(name.encode('ascii') if key else None, key, certificate,
                                                 list(cas), encryption)


def preferences(sections):
    """Encode ATAK preference sections as a .pref file."""
    root = Element('preferences')
    for section, entries in sections.items():
        preference = SubElement(root, 'preference', version='1', name=section)
        for key, value in entries.items():
            kind = 'Boolean' if isinstance(value, bool) else 'Integer' if isinstance(value, int) else 'String'
            text = str(value).lower() if isinstance(value, bool) else str(value)
            SubElement(preference, 'entry', key=key, **{'class': 'class java.lang.' + kind}).text = text
    return tostring(root, encoding='utf-8', xml_declaration=True)


def build_package(callsign, pki=PKI):
    """Return a download name and an ATAK Mission Package for one phone."""
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import pkcs12
    callsign = check_callsign(callsign)
    pki = Path(pki)
    host = (pki / 'ots-host').read_text(encoding='ascii').strip()
    if not HOST.fullmatch(host):
        raise ValueError('This radio has no valid TAK server name')
    radio = peer.load_radio(pki)
    issuer = x509.load_pem_x509_certificate(radio.chain.encode('ascii'))
    # The certificate names the OTS user, so phones given the same callsign
    # share one user.
    key, certificate = client_certificate(issuer, radio.key, callsign)
    password = secrets.token_hex(12)
    client_file = f'{callsign}.p12'
    files = {
        'certs/manet.pref': preferences({
            'cot_streams': {
                'count': 1,
                'description0': f'MANET TAK ({host})',
                'enabled0': True,
                'connectString0': f'{host}:{STREAM_PORT}:ssl',
                'caLocation0': 'cert/' + TRUSTSTORE,
                'caPassword0': password,
                'certificateLocation0': 'cert/' + client_file,
                'clientPassword0': password,
            },
            'com.atakmap.app_preferences': {
                'locationCallsign': callsign,
                'displayServerConnectionWidget': True,
                # ATAK gets plugins with the certificates of the stream above.
                # It needs no truststore of its own for this server.
                'appMgmtEnableUpdateServer': True,
                'atakUpdateServerUrl': f'https://{host}:{WEB_PORT}/api/packages',
            },
        }),
        'certs/' + TRUSTSTORE: keystore(password, 'MANET mesh root',
                                        cas=[pkcs12.PKCS12Certificate(radio.root, b'MANET mesh root')]),
        'certs/' + client_file: keystore(password, callsign, key, certificate, [issuer]),
    }
    manifest = Element('MissionPackageManifest', version='2')
    settings = SubElement(manifest, 'Configuration')
    for parameter, value in (('uid', str(uuid.uuid4())), ('name', f'MANET TAK {callsign}'),
                             ('onReceiveDelete', 'true')):
        SubElement(settings, 'Parameter', name=parameter, value=value)
    contents = SubElement(manifest, 'Contents')
    for path in files:
        SubElement(contents, 'Content', ignore='false', zipEntry=path)
    archive = BytesIO()
    with ZipFile(archive, 'w', ZIP_DEFLATED) as package:
        package.writestr('MANIFEST/manifest.xml', tostring(manifest, encoding='utf-8', xml_declaration=True))
        for path, data in files.items():
            package.writestr(path, data)
    return f'{callsign}-ATAK.zip', archive.getvalue()
