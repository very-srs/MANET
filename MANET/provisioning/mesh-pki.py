#!/usr/bin/env python3
"""Create a local mesh CA profile or provision a radio using local OpenSSL."""
import argparse
import base64
import hashlib
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import uuid4

ROOT_DAYS = 3650
ISSUER_DAYS = 1095
# The longest that Apple devices accept, and nothing renews it.
SERVER_DAYS = 825
ANCHOR = "# >>> MANET MESH PKI <<<"
# The name every mesh uses for its TAK server.
OTS_HOST = "tak.mesh.local"
ROOT_EXTENSIONS = (
    "basicConstraints=critical,CA:TRUE,pathlen:1",
    "keyUsage=critical,keyCertSign,cRLSign",
    "subjectKeyIdentifier=hash",
)
ISSUER_EXTENSIONS = (
    "basicConstraints=critical,CA:TRUE,pathlen:0",
    "keyUsage=critical,keyCertSign,cRLSign",
    "extendedKeyUsage=clientAuth",
    "subjectKeyIdentifier=hash",
    "authorityKeyIdentifier=keyid",
)


def archive_password(mesh_id, password):
    # Match Windows PowerShell so profiles can move between flashing hosts.
    key = hashlib.pbkdf2_hmac("sha256", password, bytes.fromhex(mesh_id), 600_000)
    return base64.b64encode(key) + b"\n"


def openssl(*args, data=None, check=True):
    result = subprocess.run(
        ["openssl", *map(str, args)], input=data, capture_output=True,
    )
    if check and result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip()
                         or f"OpenSSL {args[0]} failed")
    return result


def export_archive(certificate, key, archive, password):
    # Pass the archive password separately from the private key on stdin.
    read_fd, write_fd = os.pipe()
    try:
        with os.fdopen(write_fd, "wb") as secret:
            secret.write(password)
        result = subprocess.run(
            ["openssl", "pkcs12", "-export", "-inkey", "/dev/stdin", "-in", str(certificate),
             "-out", str(archive), "-passout", f"fd:{read_fd}",
             "-keypbe", "PBE-SHA1-3DES", "-certpbe", "PBE-SHA1-3DES", "-macalg", "sha1"],
            input=key, pass_fds=(read_fd,), capture_output=True,
        )
        if result.returncode:
            raise ValueError(f"Could not encrypt {archive.name}.")
    finally:
        os.close(read_fd)


def create(profile, password):
    """Initialize an already private, disposable profile staging directory."""
    mesh_id = uuid4().hex
    root = profile / "root.pem"
    archive = profile / "root.p12"
    if root.exists() or archive.exists() or (profile / "mesh-id").exists():
        raise ValueError("This mesh directory already contains CA material.")
    with TemporaryDirectory(dir=profile) as scratch:
        # Keep the plaintext key in memory. A named pipe would leave the
        # first writer blocked when OpenSSL has already returned an error.
        key = openssl("genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:3072").stdout
        openssl("req", "-new", "-x509", "-config", "/dev/null", "-key", "/dev/stdin",
                "-sha256", "-days", ROOT_DAYS, "-subj", f"/O=MANET/CN=MANET Mesh {mesh_id}",
                "-set_serial", "0x" + secrets.token_hex(16), "-out", root,
                *(arg for ext in ROOT_EXTENSIONS for arg in ("-addext", ext)),
                data=key)
        staged = Path(scratch) / "root.p12"
        export_archive(root, key, staged, archive_password(mesh_id, password))
        staged.replace(archive)
    (profile / "mesh-id").write_text(mesh_id + "\n", encoding="ascii")


def open_archive(archive, password, *options):
    args = ("-in", archive, "-nodes", "-passin", "stdin", *options)
    result = openssl("pkcs12", *args, data=password, check=False)
    if result.returncode and b"unsupported" in result.stderr.lower():
        result = openssl("pkcs12", "-legacy", *args, data=password, check=False)
    if result.returncode:
        raise ValueError(f"Unable to open {archive.name}. Check the password and profile.")
    return result.stdout


def load_root(profile, password):
    root = profile / "root.pem"
    mesh_id = (profile / "mesh-id").read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[0-9a-f]{32}", mesh_id):
        raise ValueError("Invalid mesh ID.")
    subject = openssl("x509", "-in", root, "-noout", "-subject", "-nameopt", "RFC2253").stdout
    # Profiles made before the organization was added carry only the common name.
    name = f"subject=CN=MANET Mesh {mesh_id}"
    if subject.strip() not in (f"{name},O=MANET".encode(), name.encode()):
        raise ValueError("The mesh ID and CA certificate do not match.")
    if openssl("x509", "-in", root, "-noout", "-checkend", ISSUER_DAYS * 86400,
               check=False).returncode:
        raise ValueError("The mesh CA expires too soon to issue a new radio certificate.")
    openssl("verify", "-CAfile", root, root)
    key = open_archive(profile / "root.p12", archive_password(mesh_id, password), "-nocerts")
    root_public = openssl("x509", "-in", root, "-noout", "-pubkey").stdout
    if openssl("pkey", "-pubout", data=key).stdout != root_public:
        raise ValueError("The mesh root certificate and private key do not match.")

    return mesh_id, root, key


def sign(root, key, subject, extension_lines, days):
    """Sign one freshly generated radio or server key with the offline root."""
    with TemporaryDirectory() as scratch:
        csr = Path(scratch) / "radio.csr"
        extensions = Path(scratch) / "extensions"
        extensions.write_text("\n".join(extension_lines) + "\n", encoding="ascii")
        radio_key = openssl("genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048").stdout
        openssl("req", "-new", "-config", "/dev/null", "-key", "/dev/stdin", "-sha256",
                "-subj", f"/CN={subject}", "-out", csr, data=radio_key)
        radio_cert = openssl("x509", "-req", "-in", csr, "-CA", root, "-CAkey", "/dev/stdin",
                             "-set_serial", "0x" + secrets.token_hex(16), "-sha256",
                             "-days", days, "-extfile", extensions, data=key).stdout
    openssl("verify", "-CAfile", root, "/dev/stdin", data=radio_cert)
    return radio_cert, radio_key


def issue(profile, password, ots_host=OTS_HOST, ots_bundle_hash=""):
    """Issue one radio's certificates, always including the TAK server's.

    Only this computer can sign them, so a radio flashed without OTS needs
    them too, to install it later. The bundle digest tells first boot to
    install OTS.
    """
    labels = ots_host.split(".")
    if (len(ots_host) > 253 or not re.search(r"[A-Za-z]", labels[-1]) or
            not all(re.fullmatch(r"[A-Za-z0-9](?:[-A-Za-z0-9]{0,61}[A-Za-z0-9])?", label)
                    for label in labels)):
        raise ValueError("OTS requires a mesh DNS name.")
    if ots_bundle_hash and not re.fullmatch(r"[A-Fa-f0-9]{64}", ots_bundle_hash):
        raise ValueError("OTS requires a 64-digit bundle digest.")
    mesh_id, root, key = load_root(profile, password)
    radio_id = uuid4().hex
    radio_cert, radio_key = sign(root, key, f"MANET Radio {radio_id}", ISSUER_EXTENSIONS, ISSUER_DAYS)
    leaf, leaf_key = sign(root, key, "MANET OTS", (
        "basicConstraints=critical,CA:FALSE",
        "keyUsage=critical,digitalSignature",
        "extendedKeyUsage=serverAuth",
        "subjectKeyIdentifier=hash",
        "authorityKeyIdentifier=keyid",
        "subjectAltName=DNS:" + ots_host,
    ), SERVER_DAYS)
    files = {
        "mesh-id": (mesh_id + "\n").encode(),
        "radio-id": (radio_id + "\n").encode(),
        "root.pem": root.read_bytes(),
        "issuer.pem": radio_cert,
        "issuer.key": radio_key,
        "ots-host": (ots_host + "\n").encode(),
        "ots-server.pem": leaf,
        "ots-server.key": leaf_key,
    }
    if ots_bundle_hash:
        files["ots-bundle.sha256"] = (ots_bundle_hash.lower() + "\n").encode()
    return files


def render(script, files):
    content = script.read_text(encoding="utf-8")
    if content.splitlines().count(ANCHOR) != 1 or ANCHOR + "\n" not in content:
        raise ValueError("The first-boot template has no unique mesh PKI marker.")
    block = Path(__file__).with_name("mesh-pki-install.sh").read_text(encoding="ascii")
    payload = "\n".join(f"{name} {base64.b64encode(data).decode()}" for name, data in files.items())
    rendered = content.replace(ANCHOR + "\n", block.replace("__MANET_PKI_FILES__", payload))
    out = NamedTemporaryFile(mode="w", encoding="utf-8", dir=script.parent, delete=False)
    staged = Path(out.name)
    try:
        with out:
            out.write(rendered)
        staged.replace(script)
    finally:
        staged.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("create", "check", "issue"))
    parser.add_argument("profile", type=Path)
    parser.add_argument("script", type=Path, nargs="?")
    parser.add_argument("--ots-host", default=OTS_HOST)
    parser.add_argument("--ots-bundle-hash", default="")
    args = parser.parse_args()
    if (args.action == "issue") != (args.script is not None):
        parser.error("a rendered first-boot script is required only for issue")
    password = sys.stdin.buffer.readline(1025).rstrip(b"\r\n")
    if len(password.decode("utf-8")) < 12 or len(password) >= 1024:
        parser.error("The mesh CA password must be at least 12 characters and less than 1024 bytes.")
    os.umask(0o077)
    if args.action == "create":
        create(args.profile, password)
    elif args.action == "check":
        load_root(args.profile, password)
    else:
        render(args.script, issue(args.profile, password, args.ots_host, args.ots_bundle_hash))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as exc:
        sys.exit(f"Mesh PKI: {exc}")
