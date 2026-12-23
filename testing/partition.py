import asyncio
import contextlib
import threading
from enum import StrEnum

# A TCP proxy whose link can be partitioned like a real network: packets disappear, nobody gets
# a reset. Connections stay open and new ones are accepted, but no byte is delivered, so both
# sides learn of it only through their own timeouts.


class Link(StrEnum):
    UP = "up"
    DOWN = "down"
    NO_REPLIES = "no_replies"
    """Requests arrive and are processed; the answers are lost."""


class PartitionableProxy:
    def __init__(self, host: str, port: int) -> None:
        self.target = (host, port)
        self.port = 0
        self._state = Link.UP
        self._loop = asyncio.new_event_loop()
        self._changed: asyncio.Event | None = None
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, name="partition-proxy", daemon=True)
        self._thread.start()
        self._ready.wait(10)

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._changed = asyncio.Event()
        server = self._loop.run_until_complete(
            asyncio.start_server(self._accept, "127.0.0.1", 0, backlog=1024)
        )
        self.port = server.sockets[0].getsockname()[1]
        self._ready.set()
        self._loop.run_forever()

    def set(self, state: Link) -> None:
        applied = threading.Event()

        def apply() -> None:
            self._state = state
            assert self._changed is not None  # noqa: S101 - set before the proxy is ready
            self._changed.set()
            self._changed = asyncio.Event()
            applied.set()

        self._loop.call_soon_threadsafe(apply)
        applied.wait(10)

    def close(self) -> None:
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(10)

    async def _passable(self, *, replies: bool) -> None:
        while self._state is Link.DOWN or (replies and self._state is Link.NO_REPLIES):
            assert self._changed is not None  # noqa: S101
            await self._changed.wait()

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await self._passable(replies=False)
            up_reader, up_writer = await asyncio.open_connection(*self.target)
        except OSError:
            writer.close()
            return
        await asyncio.gather(
            self._pump(reader, up_writer, replies=False),
            self._pump(up_reader, writer, replies=True),
        )

    async def _pump(
        self, source: asyncio.StreamReader, sink: asyncio.StreamWriter, *, replies: bool
    ) -> None:
        with contextlib.suppress(OSError):
            while data := await source.read(65536):
                await self._passable(replies=replies)
                sink.write(data)
                await sink.drain()
        with contextlib.suppress(OSError):
            sink.close()
