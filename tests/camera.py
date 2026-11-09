from __future__ import annotations

import asyncio
import socket
import struct
from dataclasses import dataclass
from datetime import datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

HEADER_BYTES = 12
PASSWORD_BLOCK_BYTES = 8
CAMERA_PORT = 51880
SETTINGS_REPLY_MIN_BYTES = 201
_UPDATE_CHECK_BODY = bytes.fromhex("1d6ce42301000000e0ae59cb01000000")


def reply(payload: bytes) -> bytes:
    return bytes([0x60]) + bytes(7) + struct.pack("<I", len(payload)) + payload


def short_ack(subcmd: int, msgid: int) -> bytes:
    return bytes([0x61, subcmd, 0x6D, 0x42]) + struct.pack("<H", msgid)


def settings_dump(settings: dict[int, int]) -> bytes:
    payload = bytes([0x02, 0x01]) + struct.pack("<H", len(settings))
    payload += b"".join(struct.pack("<II", key, value) for key, value in settings.items())
    return reply(payload + bytes(max(0, SETTINGS_REPLY_MIN_BYTES - HEADER_BYTES - len(payload))))


def version_bytes(version: str) -> bytes:
    return bytes(int(part) for part in reversed(version.split(".")))


@dataclass(frozen=True)
class Request:
    kind: str
    subcmd: int
    msgid: int
    body: bytes


def _classify(subcmd: int, body: bytes) -> str:
    if subcmd == 0x03:
        if body == bytes(4):
            return "settings"
        if body[:1] == b"\x27":
            return "device_info"
        return "update_check" if body == _UPDATE_CHECK_BODY else "unknown"
    if body[:4] == bytes.fromhex("01000100"):
        return "set_setting"
    if body[:4] == bytes.fromhex("03010000"):
        return "rec_files"
    tags = {
        0xF0: "get_record_quality",
        0xEF: "set_record_quality",
        0x50: "get_sd_capacity",
        0x51: "format",
        0x0A: "get_time",
        0x0B: "set_time",
    }
    return tags.get(body[0], "unknown") if body else "unknown"


class _Transport(asyncio.DatagramTransport):
    def __init__(self, camera: FakeCamera) -> None:
        super().__init__()
        self._camera = camera

    def sendto(self, data: bytes | bytearray | memoryview, addr: object = None) -> None:
        assert addr is None
        self._camera.receive(bytes(data))

    def close(self) -> None:
        self._camera.closed = True

    def is_closing(self) -> bool:
        return self._camera.closed


class _Socket:
    def __init__(self, camera: FakeCamera) -> None:
        self._camera = camera
        self._inbox: list[bytes] = []

    def setsockopt(self, *_args: object) -> None:
        return

    def bind(self, _addr: tuple[str, int]) -> None:
        return

    def connect(self, addr: tuple[str, int]) -> None:
        self._camera.connected.append(addr)

    def settimeout(self, _seconds: float) -> None:
        return

    def sendto(self, _data: bytes, _addr: tuple[str, int]) -> None:
        if self._camera.discoverable:
            probe_reply = bytearray(96)
            struct.pack_into(">I", probe_reply, 0, 2)
            struct.pack_into(">I", probe_reply, 16, self._camera.contact_id)
            self._inbox.append(bytes(probe_reply))

    def recvfrom(self, _size: int) -> tuple[bytes, tuple[str, int]]:
        if not self._inbox:
            raise TimeoutError
        return self._inbox.pop(0), (self._camera.host, CAMERA_PORT)

    def close(self) -> None:
        return


class FakeCamera:
    def __init__(self, *, responding: bool = True) -> None:
        self.host = "127.0.0.1"
        self.contact_id = 9999999
        self.discoverable = True
        self.responding = responding
        self.settings: dict[int, int] = {}
        self.apply_writes = True
        self.record_quality = 0
        self.storage_mb = (0, 0)
        self.sd_id = 0x10
        self.format_code = 80
        self.clock = datetime(2026, 7, 13, 8, 15)
        self.apply_clock_writes = True
        self.version = "21.0.0.30"
        self.update_result = 53
        self.update_version = "21.0.0.30"
        self.recordings: list[tuple[datetime, str, int | None]] = []
        self.received: list[Request] = []
        self.packets: list[bytes] = []
        self.connected: list[tuple[str, int]] = []
        self.closed = False
        self.socket_module = SimpleNamespace(
            **{
                name: getattr(socket, name)
                for name in ("AF_INET", "SOCK_DGRAM", "SOL_SOCKET", "SO_REUSEADDR", "SO_BROADCAST", "gethostbyname")
            },
            socket=lambda *_args: _Socket(self),
        )
        self._protocol: asyncio.DatagramProtocol | None = None
        self._queued: list[bytes] = []
        self._muted: set[str] = set()
        self._failing: dict[str, Exception] = {}
        self._held: dict[str, list[list[bytes]]] = {}

    async def create_endpoint(
        self, factory: Callable[[], asyncio.DatagramProtocol], **_kwargs: object
    ) -> tuple[asyncio.DatagramTransport, asyncio.DatagramProtocol]:
        transport, protocol = _Transport(self), factory()
        self.attach(protocol, transport)
        return transport, protocol

    def attach(self, protocol: asyncio.DatagramProtocol, transport: asyncio.DatagramTransport) -> None:
        self._protocol = protocol
        self.closed = False
        protocol.connection_made(transport)

    def transport(self) -> asyncio.DatagramTransport:
        return _Transport(self)

    def queue(self, *packets: bytes) -> None:
        self._queued.extend(packets)

    def mute(self, *kinds: str) -> None:
        self._muted.update(kinds)

    def fail_on(self, kind: str, error: Exception) -> None:
        self._failing[kind] = error

    def hold(self, kind: str) -> None:
        self._held.setdefault(kind, [])

    def release(self, kind: str) -> None:
        self._schedule(self._held[kind].pop(0))

    def requests(self, kind: str) -> list[Request]:
        return [request for request in self.received if request.kind == kind]

    def deliver(self, *packets: bytes) -> None:
        assert self._protocol is not None
        for packet in packets:
            self._protocol.datagram_received(packet, (self.host, CAMERA_PORT))

    def fail(self, error: Exception) -> None:
        assert self._protocol is not None
        self._protocol.error_received(error)

    def receive(self, data: bytes) -> None:
        subcmd = data[1]
        body = data[HEADER_BYTES + PASSWORD_BLOCK_BYTES :]
        request = Request(_classify(subcmd, body), subcmd, struct.unpack_from("<I", data, 4)[0], body)
        self.received.append(request)
        self.packets.append(data)
        packets = [*self._queued, *(self._respond(request) if self.responding else [])]
        self._queued.clear()
        if request.kind in self._failing:
            asyncio.get_running_loop().call_soon(self.fail, self._failing[request.kind])
            return
        if request.kind in self._muted or not packets:
            return
        if request.kind in self._held:
            self._held[request.kind].append(packets)
            return
        self._schedule(packets)

    def _schedule(self, packets: list[bytes]) -> None:
        asyncio.get_running_loop().call_soon(lambda: self.deliver(*packets))

    def _respond(self, request: Request) -> list[bytes]:
        handlers: dict[str, Callable[[Request], list[bytes]]] = {
            "settings": self._on_settings,
            "set_setting": self._on_set_setting,
            "get_record_quality": self._on_get_record_quality,
            "set_record_quality": self._on_set_record_quality,
            "get_sd_capacity": self._on_get_sd_capacity,
            "format": self._on_format,
            "get_time": self._on_get_time,
            "set_time": self._on_set_time,
            "device_info": self._on_device_info,
            "update_check": self._on_update_check,
            "rec_files": self._on_rec_files,
        }
        return handlers.get(request.kind, lambda _request: [])(request)

    def _on_settings(self, _request: Request) -> list[bytes]:
        return [settings_dump(self.settings)]

    def _on_set_setting(self, request: Request) -> list[bytes]:
        if self.apply_writes:
            key, value = struct.unpack_from("<II", request.body, 4)
            self.settings[key] = value
        return []

    def _on_get_record_quality(self, _request: Request) -> list[bytes]:
        return [reply(bytes([0xF1, 0, self.record_quality, 0, 0, 0]))]

    def _on_set_record_quality(self, request: Request) -> list[bytes]:
        if self.apply_writes:
            self.record_quality = request.body[2]
        return []

    def _on_get_sd_capacity(self, _request: Request) -> list[bytes]:
        total, free = self.storage_mb
        payload = bytearray(21)
        payload[0], payload[4] = 0x50, self.sd_id
        struct.pack_into("<I", payload, 8, total // 16)
        struct.pack_into("<I", payload, 16, free // 16)
        return [reply(bytes(payload))]

    def _on_format(self, request: Request) -> list[bytes]:
        return [reply(bytes([0x51, self.format_code, 0, 0, request.body[4]]))]

    def _on_get_time(self, _request: Request) -> list[bytes]:
        clock = self.clock
        stamp = struct.pack("<H", clock.year) + bytes([clock.month, clock.day, clock.hour, clock.minute])
        return [reply(bytes([0x0C, 0, 0, 0]) + stamp)]

    def _on_set_time(self, request: Request) -> list[bytes]:
        if self.apply_clock_writes:
            body = request.body
            self.clock = datetime(struct.unpack_from("<H", body, 4)[0], body[6], body[7], body[8], body[9])
        return [short_ack(0x0B, request.msgid)]

    def _on_device_info(self, _request: Request) -> list[bytes]:
        payload = bytes([0x28, 0, 0, 0]) + version_bytes(self.version) + bytes(12)
        return [reply(payload + bytes(48 - HEADER_BYTES - len(payload)))]

    def _on_update_check(self, _request: Request) -> list[bytes]:
        payload = bytes([0x1E, self.update_result, 0, 0]) + version_bytes(self.version)
        return [reply(payload + version_bytes(self.update_version))]

    def _on_rec_files(self, _request: Request) -> list[bytes]:
        return [reply(self._rec_files_payload())]

    def _rec_files_payload(self) -> bytes:
        with_durations = any(duration is not None for _, _, duration in self.recordings)
        payload = bytes([4, int(with_durations), 0, len(self.recordings)])
        for started_at, tag, duration in self.recordings:
            payload += struct.pack("<H", started_at.year)
            payload += bytes([started_at.month, started_at.day, started_at.hour, started_at.minute, started_at.second])
            payload += tag.encode()
            if with_durations:
                payload += struct.pack("<H", duration or 0)
        return payload
