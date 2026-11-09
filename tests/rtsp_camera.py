from __future__ import annotations

import asyncio
import contextlib
from typing import Self

SDP = "v=0\r\ns=cam\r\nm=video 0 RTP/AVP 96\r\na=control:track1\r\nm=audio 0 RTP/AVP 8\r\na=control:track2\r\n"


class FakeRTSPCamera:
    def __init__(self, *, fail_method: str | None = None, hang_up_after_play: bool = False) -> None:
        self.fail_method = fail_method
        self.hang_up_after_play = hang_up_after_play
        self.requests: list[str] = []
        self.heads: list[str] = []
        self.connections = 0
        self.disconnected = asyncio.Event()
        self.played = asyncio.Event()
        self.port = 0
        self._server: asyncio.Server | None = None

    async def start(self) -> Self:
        self._server = await asyncio.start_server(self._serve, host="127.0.0.1", port=0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def stop(self) -> None:
        assert self._server is not None
        self._server.close()
        self._server.abort_clients()
        await self._server.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        try:
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode()
                request_line = head.split("\r\n")[0]
                method = request_line.split(" ")[0]
                self.requests.append(request_line)
                self.heads.append(head)
                cseq = next(h.split(":")[1].strip() for h in head.split("\r\n") if h.lower().startswith("cseq"))
                writer.write(self._respond(method, cseq))
                await writer.drain()
                if method == "PLAY":
                    self.played.set()
                    if self.hang_up_after_play:
                        return
        except asyncio.IncompleteReadError, ConnectionError:
            self.disconnected.set()
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    def _respond(self, method: str, cseq: str) -> bytes:
        if method == self.fail_method:
            return f"RTSP/1.0 500 Internal Server Error\r\nCSeq: {cseq}\r\n\r\n".encode()
        extra = "Session: gwell1;timeout=60\r\n" if method == "SETUP" else ""
        body = SDP if method == "DESCRIBE" else ""
        length = f"Content-Length: {len(body)}\r\n" if body else ""
        return f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\n{extra}{length}\r\n{body}".encode()
