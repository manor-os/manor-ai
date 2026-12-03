"""Runs inside a channel sandbox (``sandbox/channels.py``): ordinary local addresses over the runner's sockets.

  127.0.0.1:5432 -> /run/manor/pg.sock      (only when the sandbox has its database channel)
  127.0.0.1:3128 -> /run/manor/egress.sock  (HTTP(S)_PROXY)
  127.0.0.1:4000 -> /run/manor/models.sock  (model SDKs; when present)

Copied into the channel directory and started by the runner as the container's
user. Standard library only: it runs on whatever Python the image has.
"""
import asyncio
import os

DIR = os.environ.get("MANOR_CHANNELS", "/run/manor")
FORWARDS = ((5432, "pg.sock"), (3128, "egress.sock"), (4000, "models.sock"))


async def _pipe(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


def _to(path):
    async def handle(reader, writer):
        try:
            up_reader, up_writer = await asyncio.open_unix_connection(path)
        except OSError:
            writer.close()
            return
        await asyncio.gather(_pipe(reader, up_writer), _pipe(up_reader, writer))
    return handle


async def main():
    servers = []
    for port, name in FORWARDS:
        path = os.path.join(DIR, name)
        if os.path.exists(path):
            servers.append(await asyncio.start_server(_to(path), "127.0.0.1", port))
    await asyncio.gather(*(server.serve_forever() for server in servers))


if __name__ == "__main__":
    asyncio.run(main())
