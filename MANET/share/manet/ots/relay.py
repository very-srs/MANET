"""Expose the TLS services and PostgreSQL over host-owned Unix sockets.

The PostgreSQL socket lets the host's replication relay serve copies on
other radios. Only root on this radio can reach these sockets.
"""
import asyncio
from pathlib import Path


async def copy_stream(reader, writer):
    """Relay bytes with backpressure and preserve half-close."""
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    writer.write_eof()


async def relay(reader, writer, port):
    """Bridge a local Unix connection to its isolated TCP endpoint."""
    upstream = None
    try:
        other, upstream = await asyncio.wait_for(asyncio.open_connection('127.0.0.1', port), 3)
        async with asyncio.TaskGroup() as transfers:
            transfers.create_task(copy_stream(reader, upstream))
            transfers.create_task(copy_stream(other, writer))
    except (OSError, TimeoutError, ExceptionGroup):
        pass
    finally:
        writer.close()
        if upstream:
            upstream.close()


async def main():
    """Start both fixed Unix endpoints with no TCP listener on the host."""
    servers = []
    for name, port in (('stream', 8089), ('marti', 8443), ('postgres', 5432)):
        path = Path('/run/relay') / (name + '.sock')
        path.unlink(missing_ok=True)
        server = await asyncio.start_unix_server(
            lambda reader, writer, port=port: relay(reader, writer, port), path)
        path.chmod(0o600)
        servers.append(server)
    await asyncio.gather(*(server.serve_forever() for server in servers))


if __name__ == '__main__':
    asyncio.run(main())
