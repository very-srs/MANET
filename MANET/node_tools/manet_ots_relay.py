#!/usr/bin/env python3
"""Carry PostgreSQL replication and OTS files between an OTS host and its copies.

The host listens on TCP 8191 through socket activation, one process per
connection, with its OTS server certificate. Each copy presents a client
certificate issued by its own radio certificate. The host accepts only the
exact client certificates recorded for its copies, and each copy accepts only
the host certificate it recorded when it was prepared. The fingerprints were
exchanged over the authenticated radio-to-radio request channel.

PostgreSQL trusts every connection inside its private namespace, so these
pins are the only gate in front of the relayed database.
"""

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import ssl
import sys
import tarfile

from manet_admin import clock_ready
from manet_radio_wipe import revoked_fingerprints


PORT = 8191
STATE = Path('/var/lib/manet-ots')
PKI = Path('/etc/manet/tak-pki')
REPLICAS = STATE / 'replicas.json'
REPLICA = STATE / 'replica.json'
CLIENT = STATE / 'replica'
POSTGRES_SOCKET = Path('/run/manet-ots/postgres.sock')
UPSTREAM = Path('/run/manet-ots-upstream')
# The postgres user of the packaged Alpine PostGIS image.
POSTGRES_UID = 70
# OpenSSL X509_V_FLAG_NO_CHECK_TIME, used until the mesh clock is synchronized.
NO_CHECK_TIME = 0x200000
TARGETS = (b'postgres\n', b'files\n')
CHUNK = 65536
# An open stream ends within this many seconds of its copy being removed.
RECHECK_SECONDS = 5


def fingerprint(der):
    """Return the SHA-256 of a DER certificate as lowercase hex."""
    return hashlib.sha256(der).hexdigest()


def read_record(path):
    """Read a small JSON object, or {} when it is absent or invalid."""
    try:
        value = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def context(server):
    """Build the TLS context for one end, trusting only the mesh root."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.load_verify_locations(PKI / 'root.pem')
    ctx.verify_mode = ssl.CERT_REQUIRED
    if not clock_ready():
        # Certificates are pinned. Radios without synchronized time still copy.
        ctx.verify_flags |= NO_CHECK_TIME
    if server:
        ctx.load_cert_chain(PKI / 'ots-server.pem', PKI / 'ots-server.key')
    else:
        ctx.load_cert_chain(CLIENT / 'client.pem', CLIENT / 'client.key')
    return ctx


def authorized_copy(digest):
    """Return the copy radio ID whose pinned client certificate matches."""
    if not re.fullmatch(r'[0-9a-f]{64}', digest or ''):
        return None
    revoked = revoked_fingerprints()
    for radio_id, copy in read_record(REPLICAS).items():
        if (isinstance(copy, dict) and copy.get('client_sha256') == digest
                and copy.get('state') != 'removed' and copy.get('fingerprint') not in revoked):
            return radio_id
    return None


async def pipe(reader, writer):
    """Copy one direction until end of stream."""
    try:
        while data := await reader.read(CHUNK):
            writer.write(data)
            await writer.drain()
    finally:
        if writer.can_write_eof():
            writer.write_eof()


async def still_authorized(digest, radio_id):
    """Return when the copy's record no longer admits this certificate."""
    while authorized_copy(digest) == radio_id:
        await asyncio.sleep(RECHECK_SECONDS)


async def splice(left, right, *extra):
    """Relay two stream pairs until either side or an extra task finishes."""
    tasks = [asyncio.ensure_future(pipe(left[0], right[1])), asyncio.ensure_future(pipe(right[0], left[1])),
             *(asyncio.ensure_future(task) for task in extra)]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        for _, writer in (left, right):
            writer.close()


async def send_files(writer):
    """Stream the OTS application tree, excluding logs.

    Each chunk carries its length. A zero length ends the stream and is
    followed by the SHA-256 of all chunks, so a cut stream cannot pass.
    """
    tar = await asyncio.create_subprocess_exec(
        'tar', '-C', str(STATE), '--exclude=./app/logs', '-cf', '-', './app',
        stdout=asyncio.subprocess.PIPE)
    digest = hashlib.sha256()
    try:
        while data := await tar.stdout.read(CHUNK):
            digest.update(data)
            writer.write(len(data).to_bytes(4, 'big') + data)
            await writer.drain()
    finally:
        if await tar.wait() != 0:
            # Without the trailer the copy rejects the files.
            writer.transport.abort()
        else:
            writer.write(bytes(4) + digest.digest())
            await writer.drain()
            writer.close()


async def serve_host(sock):
    """Answer one copy's connection on the OTS host."""
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=CHUNK)
    protocol = asyncio.StreamReaderProtocol(reader)
    transport, _ = await asyncio.wait_for(
        loop.connect_accepted_socket(lambda: protocol, sock=sock, ssl=context(True)), 30)
    writer = asyncio.StreamWriter(transport, protocol, reader, loop)
    digest = fingerprint(transport.get_extra_info('ssl_object').getpeercert(binary_form=True))
    radio_id = authorized_copy(digest)
    if radio_id is None:
        print(f'OTS relay refused an unrecorded client certificate {digest}', file=sys.stderr)
        writer.close()
        return
    target = await asyncio.wait_for(reader.readline(), 30)
    if target not in TARGETS:
        writer.close()
        return
    print(f'OTS relay {target.decode().strip()} for copy {radio_id}', file=sys.stderr)
    guard = asyncio.ensure_future(still_authorized(digest, radio_id))
    try:
        if target == b'files\n':
            sending = asyncio.ensure_future(send_files(writer))
            done, _ = await asyncio.wait([sending, guard], return_when=asyncio.FIRST_COMPLETED)
            if sending not in done:
                sending.cancel()
                writer.transport.abort()
            return
        local = await asyncio.open_unix_connection(str(POSTGRES_SOCKET))
        await splice((reader, writer), local, guard)
    finally:
        guard.cancel()


def source_allowed(copy):
    """Follow only a host whose proven radio certificate is not revoked."""
    # A record without the proven fingerprint cannot be checked, so it is refused.
    source = copy.get('source_fingerprint')
    return isinstance(source, str) and bool(re.fullmatch(r'[0-9a-f]{32}', source)) \
        and source not in revoked_fingerprints()


async def source_still_allowed():
    """Return when the recorded host is revoked or the record changes."""
    while source_allowed(read_record(REPLICA)):
        await asyncio.sleep(RECHECK_SECONDS)


async def open_host(copy):
    """Connect to the recorded OTS host and check its pinned certificate."""
    if not source_allowed(copy):
        raise PermissionError('The OTS host radio is revoked or was never proven')
    host = (PKI / 'ots-host').read_text(encoding='ascii').strip()
    reader, writer = await asyncio.wait_for(asyncio.open_connection(
        copy['source_address'], PORT, ssl=context(False), server_hostname=host), 30)
    der = writer.get_extra_info('ssl_object').getpeercert(binary_form=True)
    if fingerprint(der) != copy['server_sha256']:
        writer.close()
        raise ssl.SSLError('The OTS host presented a different certificate than the one recorded')
    return reader, writer


async def serve_copy():
    """Expose the OTS host's PostgreSQL to this copy's standby."""
    copy = read_record(REPLICA)

    async def handle(local_reader, local_writer):
        try:
            remote = await open_host(copy)
            remote[1].write(b'postgres\n')
            # A host revoked mid-stream stops feeding this standby at once.
            guard = asyncio.ensure_future(source_still_allowed())
            try:
                await splice((local_reader, local_writer), remote, guard)
            finally:
                guard.cancel()
        except (OSError, ssl.SSLError, asyncio.TimeoutError) as error:
            print(f'OTS relay to the host failed: {error}', file=sys.stderr, flush=True)
            local_writer.close()

    UPSTREAM.mkdir(mode=0o711, exist_ok=True)
    path = UPSTREAM / '.s.PGSQL.5432'
    path.unlink(missing_ok=True)
    server = await asyncio.start_unix_server(handle, str(path))
    # Only the standby's postgres user may use this path to the host. Set the
    # mode first: after the chown this process no longer owns the socket.
    path.chmod(0o600)
    os.chown(path, POSTGRES_UID, POSTGRES_UID)
    async with server:
        await server.serve_forever()


async def receive_files(copy, staging):
    """Download the host's file trees into an empty staging directory."""
    reader, writer = await open_host(copy)
    writer.write(b'files\n')
    archive = staging / 'files.tar'
    digest = hashlib.sha256()
    try:
        with open(archive, 'wb') as output:
            while True:
                length = int.from_bytes(await reader.readexactly(4), 'big')
                if not length:
                    break
                if length > CHUNK:
                    raise ValueError('The OTS host sent an oversized file chunk')
                data = await reader.readexactly(length)
                digest.update(data)
                output.write(data)
            if await reader.readexactly(32) != digest.digest():
                raise ValueError('The OTS host\'s files arrived damaged')
    except asyncio.IncompleteReadError as error:
        raise ValueError('The OTS host\'s files arrived incomplete') from error
    finally:
        writer.close()
    if not source_allowed(read_record(REPLICA)):
        raise ValueError('The OTS host radio was revoked during the file transfer')
    with tarfile.open(archive) as tar:
        names = {Path(member.name).parts[0] for member in tar.getmembers() if Path(member.name).parts}
        if not names <= {'app'}:
            raise ValueError('The OTS host sent unexpected files')
        tar.extractall(staging, filter='data')
    archive.unlink()


def fetch_files(staging):
    """Fetch the host's files for this copy into staging."""
    staging = Path(staging)
    asyncio.run(receive_files(read_record(REPLICA), staging))
    return staging


def main():
    """Run one end of the replication relay."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('role', choices=('host', 'copy'))
    args = parser.parse_args()
    if args.role == 'host':
        connection = socket.socket(fileno=sys.stdin.fileno())
        connection.setblocking(False)
        try:
            asyncio.run(serve_host(connection))
        except (OSError, ssl.SSLError, asyncio.TimeoutError, ValueError) as error:
            parser.exit(1, f'OTS relay: {error}\n')
    else:
        asyncio.run(serve_copy())


if __name__ == '__main__':
    main()
