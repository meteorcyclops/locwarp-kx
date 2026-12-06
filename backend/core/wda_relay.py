"""Private WDA relay preserving the device's TCP connect result.

The general pymobiledevice3 relay returns EOF for every connect error. WDA
bootstrap needs to distinguish a refused port (runner absent) from a broken
connection. This socket serves only port 8100 on the worker's own phone.

On Windows (``token`` given) it listens on loopback TCP instead of a unix
socket, and every connection must first present the worker's relay token.
"""
import asyncio
import errno
from contextlib import suppress
from pathlib import Path

from core import loopback_relay


class WdaRelay:
    def __init__(self, tun, address, path, *, connector=None, token=None):
        if token is None and path is None:
            raise ValueError("WDA relay needs a unix socket path or a loopback token")
        self.tun, self.address = tun, address
        self.path = Path(path) if path is not None else None
        self.token = token
        self.port = None
        self.connector = connector or tun.connect_tcp
        self.server = None
        self.tasks = set()
        self.closing = False

    async def __aenter__(self):
        if self.token is not None:
            self.server = await asyncio.start_server(self._handle, loopback_relay.HOST, 0)
            self.port = self.server.sockets[0].getsockname()[1]
            return self
        # Parent is the existing dial plane's user-owned 0700 directory.
        self.server = await asyncio.start_unix_server(self._handle, str(self.path))
        return self

    async def __aexit__(self, *args):
        self.closing = True
        if self.server:
            self.server.close()
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.server:
            await self.server.wait_closed()
        if self.path is not None:
            with suppress(FileNotFoundError):
                self.path.unlink()

    async def _handle(self, reader, writer):
        task = asyncio.current_task()
        if self.closing or len(self.tasks) >= 4:
            writer.close()
            return
        self.tasks.add(task)
        sock, pumps = None, []
        try:
            if self.token is not None and not await loopback_relay.accept_token(reader, self.token):
                return
            if await asyncio.wait_for(reader.readexactly(6), 2) != b"LWDA1\n":
                return
            try:
                sock = await asyncio.wait_for(self.connector(self.address, 8100), 3)
            except OSError as exc:
                result = (b"REFUSED\n" if isinstance(exc, ConnectionRefusedError)
                          or exc.errno == errno.ECONNREFUSED else
                          b"TIMEOUT\n" if isinstance(exc, TimeoutError) else b"ERROR\n")
                writer.write(result)
                await writer.drain()
                return
            except Exception:
                writer.write(b"ERROR\n")
                await writer.drain()
                return
            writer.write(b"OK\n")
            await writer.drain()

            async def to_device():
                while data := await reader.read(65536):
                    await sock.send(data)

            async def to_client():
                while data := await sock.recv(65536):
                    writer.write(data)
                    await writer.drain()

            pumps = [asyncio.create_task(to_device()), asyncio.create_task(to_client())]
            await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            # Close owned sockets before yielding: shutdown may cancel this
            # handler while its normal EOF cleanup is already awaiting pumps.
            if sock is not None:
                with suppress(Exception):
                    sock.close()
            writer.close()
            for pump in pumps:
                pump.cancel()
            try:
                await asyncio.gather(*pumps, return_exceptions=True)
                with suppress(Exception):
                    await asyncio.wait_for(writer.wait_closed(), 1)
            finally:
                self.tasks.discard(task)
