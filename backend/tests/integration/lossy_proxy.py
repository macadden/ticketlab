"""A TCP proxy that loses the server's answer to one chosen message.

The server receives and executes the message; the client never learns about it. That is the case no
mock reproduces faithfully: the change is applied and the caller sees an error. With
`deliver=False` the message itself is lost: the same error, and nothing applied.
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


class LossyProxy:
    def __init__(self, host: str, port: int) -> None:
        self._target = (host, port)
        self._needles: list[bytes] = []
        self._cut = True
        self._deliver = True
        self.port = 0
        self.lost = asyncio.Event()

    def lose_answer_after(self, *needles: bytes, cut: bool = True, deliver: bool = True) -> None:
        """Lose the answer to the message with the last needle, once the others passed in order.

        `cut` closes the connection; otherwise the client is left waiting. Without `deliver` the
        server never receives the message.
        """
        self._needles, self._cut, self._deliver = list(needles), cut, deliver
        self.lost.clear()

    def _is_the_one(self, data: bytes) -> bool:
        while self._needles and (at := data.find(self._needles[0])) >= 0:
            data = data[at + len(self._needles.pop(0)) :]
            if not self._needles:
                return True
        return False

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        up_reader, up_writer = await asyncio.open_connection(*self._target)
        losing = False

        async def upstream() -> None:
            nonlocal losing
            while data := await reader.read(65536):
                losing = losing or self._is_the_one(data)
                if losing and not self._deliver:
                    self.lost.set()
                    if self._cut:
                        return
                    continue
                up_writer.write(data)
                await up_writer.drain()

        async def downstream() -> None:
            while data := await up_reader.read(65536):
                if losing:  # the server answered, so it has executed the message
                    self.lost.set()
                    if self._cut:
                        return
                    continue
                writer.write(data)
                await writer.drain()

        pumps = [asyncio.create_task(upstream()), asyncio.create_task(downstream())]
        try:
            await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for pump in pumps:
                pump.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)
            for side in (writer, up_writer):
                side.transport.abort()


@asynccontextmanager
async def lossy_proxy(
    host: str, port: int, *, bind: str = "127.0.0.1"
) -> AsyncIterator[LossyProxy]:
    """`bind` is only for a client in a container, which cannot reach the host's loopback. On
    Linux that traffic enters through the host's firewall, which has to allow it."""
    proxy = LossyProxy(host, port)
    server = await asyncio.start_server(proxy.handle, bind, 0)
    proxy.port = server.sockets[0].getsockname()[1]
    try:
        yield proxy
    finally:
        server.close()
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(2):
                await server.wait_closed()


class HoldingProxy:
    """Keeps one chosen message on its way to the server, long after its client has gone.

    It stands for a stalled network or server: the caller got an error and moved on, and the message
    still arrives and runs.
    """

    def __init__(self, host: str, port: int) -> None:
        self._target = (host, port)
        self._needle: bytes | None = None
        self._cut = False
        self._held: tuple[bytes, asyncio.StreamReader, asyncio.StreamWriter] | None = None
        self.port = 0
        self.holding = asyncio.Event()

    def hold(self, needle: bytes, *, cut: bool) -> None:
        """Hold the next message with this needle; `cut` closes the client's connection at once,
        otherwise the client waits until its own timeout."""
        self._needle, self._cut = needle, cut

    async def deliver(self) -> None:
        """Send the held message now, and wait until the server has run it."""
        assert self._held is not None
        data, up_reader, up_writer = self._held
        up_writer.write(data)
        await up_writer.drain()
        answer = await up_reader.read(65536)
        assert answer and not answer.startswith(b"-"), answer
        up_writer.close()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        up_reader, up_writer = await asyncio.open_connection(*self._target)

        async def upstream() -> None:
            while data := await reader.read(65536):
                if self._needle is not None and self._needle in data:
                    self._needle = None
                    self._held = (data, up_reader, up_writer)
                    answers.cancel()  # deliver() reads the answer
                    self.holding.set()
                    if self._cut:
                        return
                    continue
                up_writer.write(data)
                await up_writer.drain()

        async def downstream() -> None:
            while data := await up_reader.read(65536):
                writer.write(data)
                await writer.drain()

        answers = asyncio.create_task(downstream())
        try:
            await upstream()
        finally:
            answers.cancel()
            await asyncio.gather(answers, return_exceptions=True)
            writer.transport.abort()
            if self._held is None or self._held[2] is not up_writer:
                up_writer.transport.abort()


@asynccontextmanager
async def holding_proxy(host: str, port: int) -> AsyncIterator[HoldingProxy]:
    proxy = HoldingProxy(host, port)
    server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
    proxy.port = server.sockets[0].getsockname()[1]
    try:
        yield proxy
    finally:
        server.close()
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(2):
                await server.wait_closed()
