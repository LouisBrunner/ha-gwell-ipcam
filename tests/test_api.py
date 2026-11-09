"""Wire-format and client tests for custom_components/gwell_ipcam/api.py, against a fake camera."""

from __future__ import annotations

import asyncio
import struct
from datetime import datetime, timedelta
from datetime import time as dtime
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch
from weakref import WeakKeyDictionary

import pytest

from custom_components.gwell_ipcam import api as sc
from custom_components.gwell_ipcam import rtsp_proxy as proxy_module

from .camera import FakeCamera, settings_dump
from .camera import reply as _reply


class FakeSocket:
    """Minimal socket stand-in for `_discover` (still a plain blocking function)."""

    def __init__(self, responses: list[bytes] | None = None) -> None:
        self.responses = list(responses or [])
        self.sent: list[bytes] = []

    def setsockopt(self, *_args: object) -> None:
        return

    def bind(self, _addr: tuple[str, int]) -> None:
        return

    def settimeout(self, _seconds: float) -> None:
        return

    def sendto(self, data: bytes, _addr: tuple[str, int]) -> None:
        self.sent.append(data)

    def recvfrom(self, _bufsize: int) -> tuple[bytes, tuple[str, int]]:
        if not self.sent or not self.responses:
            raise TimeoutError
        return self.responses.pop(0), ("192.0.2.10", 51880)

    def close(self) -> None:
        return


_CAMERAS: WeakKeyDictionary[sc._Wire, FakeCamera] = WeakKeyDictionary()


def make_wire(
    replies: list[bytes] | None = None,
    dst_id: int = 0x42,
    password_int: int = 888888,
    camera: FakeCamera | None = None,
) -> sc._Wire:
    camera = camera or FakeCamera(responding=False)
    camera.queue(*(replies or []))
    session = sc._WireSession("192.0.2.10")
    camera.attach(session, camera.transport())
    wire = sc._Wire(session, dst_id, password_int)
    _CAMERAS[wire] = camera
    return wire


def sent(wire: sc._Wire) -> list[bytes]:
    return _CAMERAS[wire].packets


# -- entry_password / weak-password reroll ------


@pytest.mark.parametrize(
    ("password", "expected"),
    [
        ("888888", 888888),  # short numeric PIN: used as-is, no hashing
        ("012345", 493320785),  # leading zero disqualifies it as a PIN -> hashed instead
        ("camtest12", 636734832),  # non-numeric password -> hashed
    ],
)
def test_entry_password(password, expected):
    assert sc.entry_password(password) == expected


@pytest.mark.parametrize(
    ("flipped", "direction", "expected"),
    [
        (0, "up", "up"),
        (0, "down", "down"),
        (0, "left", "left"),
        (0, "right", "right"),
        (1, "up", "up"),
        (1, "down", "down"),
        (1, "left", "right"),
        (1, "right", "left"),
    ],
)
def test_map_ptz_direction(flipped, direction, expected):
    settings = {sc.SETTING_IMAGE_FLIP: flipped}
    assert sc.map_ptz_direction(direction, settings) == expected


def test_map_ptz_direction_defaults_to_not_flipped_when_setting_missing():
    assert sc.map_ptz_direction("left", {}) == "left"


def test_hash_password_round_trips_through_entry_password():
    """A stored hash must survive being fed back through entry_password() unchanged."""
    hashed = sc.GwellIPCamClient.hash_password("camtest12")
    assert hashed == "636734832"
    assert sc.entry_password(hashed) == 636734832


def test_resolve_ipv4_passes_through_a_dotted_quad():
    assert sc._resolve_ipv4("192.0.2.10") == "192.0.2.10"


def test_resolve_ipv4_resolves_a_hostname_via_gethostbyname():
    with patch("custom_components.gwell_ipcam.api.socket.gethostbyname", return_value="192.0.2.20") as gethostbyname:
        assert sc._resolve_ipv4("camera.local") == "192.0.2.20"
    gethostbyname.assert_called_once_with("camera.local")


async def test_client_coerces_float_port_to_int(hass, camera):
    float_port = cast("int", 51880.0)
    client = sc.GwellIPCamClient(hass, host=camera.host, port=float_port, password_hash="888888", entry_id="e")
    await client.async_get_settings()
    assert camera.connected == [(camera.host, 51880)]
    assert isinstance(camera.connected[0][1], int)


# -- record_plan_time (settingType 5) encoding ------


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        (dtime(8, 0), dtime(18, 30), 0x08120000 | (30)),  # 08:00-18:30
        (dtime(0, 0), dtime(23, 59), 0x00170000 | 59),  # 00:00-23:59
        (dtime(9, 5), dtime(17, 45), (9 << 24) | (17 << 16) | (5 << 8) | 45),
    ],
)
def test_encode_record_plan_time(start, end, expected):
    assert sc.encode_record_plan_time(start, end) == expected


@pytest.mark.parametrize(
    ("value", "expected_start", "expected_end"),
    [
        (0x08000000 | (18 << 16) | (0 << 8) | 30, dtime(8, 0), dtime(18, 30)),
        ((9 << 24) | (17 << 16) | (5 << 8) | 45, dtime(9, 5), dtime(17, 45)),
    ],
)
def test_decode_record_plan_time(value, expected_start, expected_end):
    assert sc.decode_record_plan_time(value) == (expected_start, expected_end)


def test_record_plan_time_round_trips():
    start, end = dtime(6, 15), dtime(22, 40)
    assert sc.decode_record_plan_time(sc.encode_record_plan_time(start, end)) == (start, end)


def test_decode_record_plan_time_treats_24_00_as_end_of_day():
    # 1572864 (0x180000) is the firmware's observed factory-default value: 00:00-24:00.
    assert sc.decode_record_plan_time(1572864) == (dtime(0, 0), dtime(23, 59))


@pytest.mark.parametrize("value", [25 << 16, 25 << 24, 60 << 8, 60])
def test_decode_record_plan_time_returns_none_for_out_of_range(value):
    assert sc.decode_record_plan_time(value) is None


# -- _WireSession: packet integrity + msgid dispatch -----------------------------


def test_packet_is_intact_accepts_a_matching_declared_length():
    payload = bytes(20)
    packet = bytes(8) + struct.pack("<I", 20) + payload  # header bytes[8:12] declare 20, and it is
    assert sc._packet_is_intact(packet) is True


def test_packet_is_intact_rejects_a_length_mismatch():
    payload = bytes(20)
    packet = bytes(8) + struct.pack("<I", 30) + payload  # declares 30 but only 20 bytes follow
    assert sc._packet_is_intact(packet) is False


def test_packet_is_intact_accepts_the_short_ack_format():
    assert sc._packet_is_intact(bytes([0x61, 0x0B, 0x6D, 0x42]) + struct.pack("<H", 1234)) is True


def test_packet_is_intact_accepts_a_zero_padded_short_ack():
    """The camera pads short acks past 12 bytes with zeros; the length field only applies to full replies."""
    ack = bytes([0x61, 0x0B, 0x6D, 0x42]) + struct.pack("<H", 1234)
    padded = ack + bytes(20)
    assert sc._packet_is_intact(padded) is True


def test_packet_is_intact_rejects_a_truncated_non_short_ack_packet():
    """Only the true short-ack shape (0x61) is exempt from the length check -- a short 0x60 packet is corrupt."""
    assert sc._packet_is_intact(bytes([0x60, 0, 0, 0, 0])) is False


def test_packet_is_intact_rejects_empty_data():
    assert sc._packet_is_intact(b"") is False


def test_log_hex_redact_password_hides_the_password_block_but_not_the_rest():
    """The DES key is fixed and public, so the password block must never appear in debug logs."""
    header = bytes(range(12))
    password_block = bytes([0xAA]) * 8
    tail = bytes([0xBB]) * 4
    packet = header + password_block + tail
    logged = sc._log_hex_redact_password(packet)
    assert "aa" * 8 not in logged
    assert header.hex() in logged
    assert tail.hex() in logged


def test_log_hex_redact_password_falls_back_for_a_packet_too_short_to_have_one():
    short_packet = bytes(range(10))
    assert sc._log_hex_redact_password(short_packet) == sc._log_hex(short_packet)


@pytest.mark.asyncio
async def test_wire_session_drops_a_corrupted_packet_before_publishing():
    """A shape-matching reply that fails the length check must not update the cache -- it's not trustworthy."""
    session = sc._WireSession("192.0.2.10")
    payload = bytearray(4 + 8)
    payload[0:2] = bytes([0x02, 0x01])
    struct.pack_into("<H", payload, 2, 1)
    struct.pack_into("<II", payload, 4, 0, 1)
    padded_payload = bytes(payload) + bytes(201 - 12 - len(payload))

    header = bytes([0x60]) + bytes(7)
    corrupted = header + struct.pack("<I", 999) + padded_payload  # declares 999, wrong for this payload length
    session.datagram_received(corrupted, ("192.0.2.10", 51880))
    assert session.settings.seq == 0

    valid = _reply(padded_payload)
    session.datagram_received(valid, ("192.0.2.10", 51880))
    assert session.settings.seq == 1
    assert session.settings.latest is not None
    assert session.settings.latest.values == {0: 1}


@pytest.mark.asyncio
async def test_wire_session_short_ack_shape_never_falls_through_to_broadcast_dispatch():
    """A short-ack-shaped packet with no live waiter for its msgid must be dropped, not tested as a broadcast."""
    session = sc._WireSession("192.0.2.10")
    ack = bytes([0x61, 0x03, 0x6D, 0x42]) + struct.pack("<H", 12345) + bytes(20)
    session.datagram_received(ack, ("192.0.2.10", 51880))
    assert session.settings.seq == 0
    assert session.device_info.seq == 0


@pytest.mark.asyncio
async def test_wire_session_ignores_an_ack_with_a_mismatched_subcmd():
    """An ack whose subcmd doesn't match what we sent for this msgid must not resolve the waiter."""
    session = sc._WireSession("192.0.2.10")
    fut = session.begin_msgid(12345, subcmd=0x0B)
    wrong_subcmd_ack = bytes([0x61, 0x03, 0x6D, 0x42]) + struct.pack("<H", 12345)
    session.datagram_received(wrong_subcmd_ack, ("192.0.2.10", 51880))
    assert not fut.done()

    right_subcmd_ack = bytes([0x61, 0x0B, 0x6D, 0x42]) + struct.pack("<H", 12345)
    session.datagram_received(right_subcmd_ack, ("192.0.2.10", 51880))
    assert fut.done()


@pytest.mark.asyncio
async def test_wire_session_a_decode_exception_does_not_prevent_other_shapes_from_being_dispatched():
    """A malformed-but-intact packet that crashes one shape's decoder must not poison unrelated broadcast slots."""
    session = sc._WireSession("192.0.2.10")
    bad_payload = bytearray(4 + 8)
    bad_payload[0:2] = bytes([0x02, 0x01])
    struct.pack_into("<H", bad_payload, 2, 999)  # claims 999 entries, but the payload is nowhere near that long
    padded_bad_payload = bytes(bad_payload) + bytes(201 - 12 - len(bad_payload))
    session.datagram_received(_reply(padded_bad_payload), ("192.0.2.10", 51880))
    assert session.settings.seq == 0

    good = bytes([0xF1, 0, 3, 0, 0, 0])
    session.datagram_received(_reply(good), ("192.0.2.10", 51880))
    assert session.record_quality.seq == 1
    assert session.record_quality.latest == 3


@pytest.mark.asyncio
async def test_wire_session_a_value_error_from_an_invalid_date_does_not_poison_other_shapes():
    """An out-of-range month/day (ValueError, not struct.error) must be caught the same way as a bad struct decode."""
    session = sc._WireSession("192.0.2.10")
    invalid_month = bytes([0x0C, 0, 0, 0]) + struct.pack("<H", 2026) + bytes([0, 15, 10, 30])
    session.datagram_received(_reply(invalid_month), ("192.0.2.10", 51880))
    assert session.device_time.seq == 0

    good = bytes([0xF1, 0, 3, 0, 0, 0])
    session.datagram_received(_reply(good), ("192.0.2.10", 51880))
    assert session.record_quality.seq == 1
    assert session.record_quality.latest == 3


async def test_alloc_msgid_skips_a_msgid_still_in_use():
    session = sc._WireSession("192.0.2.10")
    first = session.alloc_msgid()
    in_use = sc._MSGID_MIN if first >= sc._MSGID_MAX else first + 1
    session.begin_msgid(in_use, subcmd=0x0B)
    assert session.alloc_msgid() != in_use


@pytest.mark.asyncio
async def test_broadcast_slot_after_seq_ignores_a_stale_publish_from_before_the_since_seq():
    slot = sc._BroadcastSlot()
    slot.publish("stale")
    since_seq = slot.seq
    result = await slot.wait_after(since_seq, timeout_s=0.01)
    assert result is None


@pytest.mark.asyncio
async def test_broadcast_slot_after_seq_returns_a_publish_newer_than_since_seq():
    slot = sc._BroadcastSlot()
    slot.publish("stale")
    since_seq = slot.seq
    slot.publish("fresh")
    result = await slot.wait_after(since_seq, timeout_s=0.01)
    assert result == (2, "fresh")


@pytest.mark.asyncio
async def test_broadcast_slot_a_fresh_publish_clears_a_previous_failure():
    """A one-off connection error (e.g. a camera reboot) must not permanently poison the slot."""
    slot = sc._BroadcastSlot()
    slot.fail(OSError("connection refused"))
    with pytest.raises(OSError, match="connection refused"):
        await slot.wait_after(0, timeout_s=0.01)

    slot.publish("recovered")
    result = await slot.wait_after(0, timeout_s=0.01)

    assert result == (1, "recovered")


# -- discovery -----------------------------------------------------------------


def test_discover_parses_search_reply():
    reply = bytearray(96)
    struct.pack_into(">I", reply, 0, 2)
    struct.pack_into(">I", reply, 16, 9999999)
    fake = FakeSocket([bytes(reply)])
    with patch("custom_components.gwell_ipcam.api.socket.socket", return_value=fake):
        found = sc._discover(broadcast_ip="192.0.2.10", timeout=0.05)
    assert found == [sc.DiscoveredCamera(host="192.0.2.10", port=51880, contact_id="9999999", name="IPCam-9999999")]


def test_discover_ignores_non_reply_packets():
    junk = bytes(96)  # op=0, not SEARCH_REPLY(2)
    fake = FakeSocket([junk])
    with patch("custom_components.gwell_ipcam.api.socket.socket", return_value=fake):
        found = sc._discover(broadcast_ip="192.0.2.10", timeout=0.05)
    assert found == []


def test_discover_warns_on_malformed_reply_sharing_our_marker():
    malformed = bytearray(50)
    struct.pack_into(">I", malformed, 0, 2)
    fake = FakeSocket([bytes(malformed)])
    with (
        patch("custom_components.gwell_ipcam.api.socket.socket", return_value=fake),
        patch("custom_components.gwell_ipcam.api.LOGGER") as logger,
    ):
        found = sc._discover(broadcast_ip="192.0.2.10", timeout=0.05)
    assert found == []
    assert logger.warning.called


# -- settings read/write --------------------------------------------------------


@pytest.mark.asyncio
async def test_get_settings_parses_dump_and_filters_noise():
    payload = bytearray(4 + 3 * 8)
    payload[0:2] = bytes([0x02, 0x01])  # settings-dump response tag
    struct.pack_into("<H", payload, 2, 3)
    struct.pack_into("<II", payload, 4, 0, 1)  # remote_defence=1
    struct.pack_into("<II", payload, 12, 4, 1)  # remote_record=1
    struct.pack_into("<II", payload, 20, 10, 999)  # noise ID, must be filtered
    padded_payload = bytes(payload) + bytes(201 - 12 - len(payload))  # pad past the "len(data) > 200" gate
    wire = make_wire([_reply(padded_payload)])
    dump = await wire.get_settings("u")
    assert dump is not None
    assert dump.clean_values() == {0: 1, 4: 1}


@pytest.mark.asyncio
async def test_get_settings_ignores_other_large_0x60_responses():
    """A same-shape response with a different tag (e.g. recorded-file listing) must not be misread as a dump."""
    other_response_payload = bytes([0x04, 0x01]) + bytes(200)
    wire = make_wire([_reply(other_response_payload)])
    assert await wire.get_settings("u", timeout_s=0.01) is None


@pytest.mark.asyncio
async def test_get_settings_matching_ignores_a_dump_cached_before_the_write():
    """A dump already matching, but cached before this call was even made, must not be mistaken for confirmation."""
    camera = FakeCamera(responding=False)
    wire = make_wire(camera=camera)
    camera.deliver(settings_dump({sc.SETTING_REMOTE_RECORD: 1}))

    dump = await wire.get_settings_matching("u", lambda d: d.values.get(sc.SETTING_REMOTE_RECORD) == 1, timeout_s=0.01)
    assert dump is None


@pytest.mark.asyncio
async def test_get_settings_matching_accepts_a_dump_published_after_the_write():
    camera = FakeCamera(responding=False)
    wire = make_wire(camera=camera)
    camera.deliver(settings_dump({sc.SETTING_REMOTE_RECORD: 1}))
    camera.queue(settings_dump({sc.SETTING_REMOTE_RECORD: 1}))

    dump = await wire.get_settings_matching("u", lambda d: d.values.get(sc.SETTING_REMOTE_RECORD) == 1, timeout_s=1.0)
    assert dump is not None
    assert dump.values[sc.SETTING_REMOTE_RECORD] == 1
    assert len(camera.requests("settings")) == 1


@pytest.mark.asyncio
async def test_set_setting_wire_format():
    wire = make_wire()
    await wire.set_setting(4, 1, "u")
    sent_bytes = sent(wire)[0]
    assert sent_bytes[0] == 0x60
    assert sent_bytes[1] == 0x0B
    payload = sent_bytes[12:]
    assert payload[8:12] == bytes.fromhex("01000100")
    setting_type, value = struct.unpack_from("<II", payload, 12)
    assert (setting_type, value) == (4, 1)


@pytest.mark.asyncio
async def test_set_setting_returns_without_waiting_for_ack():
    """No reply is queued for this wire, so a set_setting that waited for an ack would hang/timeout instead."""
    wire = make_wire()
    await asyncio.wait_for(wire.set_setting(4, 1, "u"), timeout=0.1)
    assert len(sent(wire)) == 1


# -- record quality: read (0xF0) and write (0xEF) are DIFFERENT commands --------


@pytest.mark.asyncio
async def test_get_record_quality_uses_read_tag_0xf0():
    wire = make_wire()
    await wire.get_record_quality("u", timeout_s=0.01)
    assert sent(wire)[0][12 + 8] == 0xF0


@pytest.mark.asyncio
async def test_get_record_quality_parses_response():
    resp = _reply(bytes([0xF1, 0, 3, 0, 0, 0]))
    wire = make_wire([resp])
    assert await wire.get_record_quality("u") == 3


@pytest.mark.asyncio
async def test_set_record_quality_uses_write_tag_0xef_not_0xf0():
    wire = make_wire()
    await wire.set_record_quality(3, "u")
    sent_bytes = sent(wire)[0]
    assert sent_bytes[12 + 8] == 0xEF
    assert sent_bytes[12 + 8 + 2] == 3


# -- SD card capacity: exact offsets, including SDcardID at offset 4 -----------


@pytest.mark.asyncio
async def test_get_sd_card_capacity_offsets():
    payload = bytearray(33 - 12)
    payload[0] = 0x50
    payload[4] = 0x10
    struct.pack_into("<I", payload, 8, 3691)
    struct.pack_into("<I", payload, 16, 2894)
    resp = _reply(bytes(payload))
    wire = make_wire([resp])
    capacity = await wire.get_sd_card_capacity("u")
    assert capacity == (3691 * 16, 2894 * 16, 0x10)


# -- Format SD card: wire format + result-code decoding -------------------------


@pytest.mark.asyncio
async def test_format_sd_card_wire_format():
    wire = make_wire()
    await wire.format_sd_card(0x10, "u", timeout_s=0.01)
    body = sent(wire)[0][12 + 8 :]
    assert body[0] == 0x51
    assert body[1:4] == bytes(3)
    assert body[4] == 0x10


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "expected"), [(80, "success"), (81, "fail"), (82, "no_sd"), (103, "must_stop_record")]
)
async def test_format_sd_card_decodes_result_code(code, expected):
    resp = _reply(bytes([0x51, code, 0x00, 0x00, 0x10]))
    wire = make_wire([resp])
    assert await wire.format_sd_card(0x10, "u") == expected


@pytest.mark.asyncio
async def test_format_sd_card_no_response():
    wire = make_wire()
    assert await wire.format_sd_card(0x10, "u", timeout_s=0.01) == "no_response"


@pytest.mark.asyncio
async def test_send_and_wait_format_serializes_concurrent_calls():
    """A second concurrent format request must not even send until the first one has resolved -- no cross-delivery."""
    camera = FakeCamera()
    camera.hold("format")
    wire = make_wire(camera=camera)

    task1 = asyncio.ensure_future(wire.format_sd_card(0x10, "u", timeout_s=1.0))
    await asyncio.sleep(0.01)
    task2 = asyncio.ensure_future(wire.format_sd_card(0x20, "u", timeout_s=1.0))
    await asyncio.sleep(0.01)
    assert [request.body[4] for request in camera.requests("format")] == [0x10]

    camera.format_code = 81  # only affects the reply to the request the camera has not received yet
    camera.release("format")
    assert await task1 == "success"
    await asyncio.sleep(0.01)
    assert [request.body[4] for request in camera.requests("format")] == [0x10, 0x20]

    camera.release("format")
    assert await task2 == "fail"


# -- device time -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_device_time_request_tag():
    wire = make_wire()
    await wire.get_device_time("u", timeout_s=0.01)
    assert sent(wire)[0][12 + 8] == 0x0A


@pytest.mark.asyncio
async def test_get_device_time_parses_response():
    payload = bytes([0x0C, 0, 0, 0]) + struct.pack("<H", 2026) + bytes([7, 13, 8, 15])
    resp = _reply(payload)
    wire = make_wire([resp])
    dt = await wire.get_device_time("u")
    assert dt == datetime(2026, 7, 13, 8, 15)


@pytest.mark.asyncio
async def test_set_device_time_wire_format():
    wire = make_wire()
    await wire.set_device_time(datetime(2026, 7, 13, 8, 15), "u", timeout_s=0.01)
    body = sent(wire)[0][12 + 8 :]
    assert body[0] == 0x0B
    year = struct.unpack_from("<H", body, 4)[0]
    assert (year, body[6], body[7], body[8], body[9]) == (2026, 7, 13, 8, 15)


# -- device info / firmware update check -----------------------------------------


@pytest.mark.asyncio
async def test_get_device_info_request_tag():
    wire = make_wire()
    await wire.get_device_info("u", timeout_s=0.01)
    assert sent(wire)[0][12 + 8] == 0x27


@pytest.mark.asyncio
async def test_get_device_info_reverse_byte_version():
    payload = bytes([0x28, 0, 0, 0]) + bytes([30, 0, 0, 21]) + bytes(12)
    resp = _reply(payload + bytes(48 - 12 - len(payload)))
    wire = make_wire([resp])
    info = await wire.get_device_info("u")
    assert info == {"device_version": "21.0.0.30"}


@pytest.mark.asyncio
async def test_get_device_update_check_reverse_byte_versions():
    payload = bytes([0x1E, 1, 0, 0]) + bytes([30, 0, 0, 21]) + bytes([31, 0, 0, 21])
    resp = _reply(payload)
    wire = make_wire([resp])
    info = await wire.get_device_update_check("u")
    assert info == {"result": 1, "cur_version": "21.0.0.30", "upg_version": "21.0.0.31"}


# -- recorded file listing -------------------------------------------------------


@pytest.mark.asyncio
async def test_get_rec_files_parses_entries_without_duration():
    entry = struct.pack("<H", 2026) + bytes([7, 13, 8, 15, 48]) + b"M"
    payload = bytes([4, 0, 0, 1]) + entry
    resp = _reply(payload)
    wire = make_wire([resp])
    entries = await wire.get_rec_files(datetime(2026, 7, 1), datetime(2026, 7, 14), "u")
    assert entries == [sc._RecFileEntry(timestamp=datetime(2026, 7, 13, 8, 15, 48), disc=0, tag="M", duration_s=None)]


@pytest.mark.asyncio
async def test_get_rec_files_parses_durations_when_flagged():
    entry = struct.pack("<H", 2026) + bytes([7, 13, 8, 15, 48]) + b"A"
    payload = bytes([4, 1, 0, 1]) + entry + struct.pack("<H", 120)
    resp = _reply(payload)
    wire = make_wire([resp])
    entries = await wire.get_rec_files(datetime(2026, 7, 1), datetime(2026, 7, 14), "u")
    assert entries == [sc._RecFileEntry(timestamp=datetime(2026, 7, 13, 8, 15, 48), disc=0, tag="A", duration_s=120)]


@pytest.mark.asyncio
async def test_get_rec_files_excludes_settings_dump_lookalikes():
    """With no other packet arriving, filtering the lookalike out leaves no real reply -- a bad read, not 0."""
    settings_lookalike = _reply(bytes([0x02, 0x01]) + bytes(200))
    wire = make_wire([settings_lookalike])
    with pytest.raises(sc.APIConnectionError, match="no complete reply"):
        await wire.get_rec_files(datetime(2026, 7, 1), datetime(2026, 7, 14), "u", timeout_s=0.01)


@pytest.mark.asyncio
async def test_get_rec_files_raises_on_truncated_reply():
    """Count says 2 entries but the payload is only long enough for 1 -- must not silently under-return."""
    entry = struct.pack("<H", 2026) + bytes([7, 13, 8, 15, 48]) + b"M"
    payload = bytes([4, 0, 0, 2]) + entry
    resp = _reply(payload)
    wire = make_wire([resp])
    with pytest.raises(sc.APIConnectionError, match="no complete reply"):
        await wire.get_rec_files(datetime(2026, 7, 1), datetime(2026, 7, 14), "u", timeout_s=0.01)


@pytest.mark.asyncio
async def test_get_rec_files_raises_on_no_response():
    wire = make_wire()
    with pytest.raises(sc.APIConnectionError, match="no complete reply"):
        await wire.get_rec_files(datetime(2026, 7, 1), datetime(2026, 7, 14), "u", timeout_s=0.01)


@pytest.mark.asyncio
async def test_get_rec_files_raises_api_error_on_an_entry_with_an_invalid_date():
    """A structurally complete reply with an out-of-range month must surface as APIError, not a bare ValueError."""
    invalid_month_entry = struct.pack("<H", 2026) + bytes([0x10, 0, 0, 0, 0]) + b"M"
    payload = bytes([4, 0, 0, 1]) + invalid_month_entry
    wire = make_wire([_reply(payload)])
    with pytest.raises(sc.APIError, match="malformed reply"):
        await wire.get_rec_files(datetime(2026, 7, 1), datetime(2026, 7, 14), "u")


@pytest.mark.asyncio
async def test_get_rec_files_skips_a_truncated_reply_ahead_of_a_complete_one():
    """Not msgid-correlated -- the predicate itself must skip an incomplete match rather than accepting it."""
    truncated = _reply(bytes([4, 0, 0, 2]) + (struct.pack("<H", 2026) + bytes([7, 1, 0, 0, 0, 77])))
    entry = struct.pack("<H", 2026) + bytes([7, 2, 0, 0, 0]) + b"M"
    complete = _reply(bytes([4, 0, 0, 1]) + entry)
    wire = make_wire([truncated, complete])
    entries = await wire.get_rec_files(datetime(2026, 7, 1), datetime(2026, 7, 14), "u")
    assert entries[0].timestamp.day == 2


@pytest.mark.asyncio
async def test_send_and_wait_rec_files_serializes_concurrent_calls():
    """Two concurrent get_rec_files calls for different date ranges must queue, not cross-deliver."""
    camera = FakeCamera()
    camera.hold("rec_files")
    wire = make_wire(camera=camera)
    camera.recordings = [(datetime(2026, 7, 1), "M", None)]
    start, end = datetime(2026, 7, 1), datetime(2026, 7, 14)

    task1 = asyncio.ensure_future(wire.get_rec_files(start, end, "u", timeout_s=1.0))
    await asyncio.sleep(0.01)
    camera.recordings = [(datetime(2026, 7, 2), "A", None)]
    task2 = asyncio.ensure_future(wire.get_rec_files(start, end, "u", timeout_s=1.0))
    await asyncio.sleep(0.01)
    assert len(camera.requests("rec_files")) == 1

    camera.release("rec_files")
    first = await task1
    await asyncio.sleep(0.01)
    assert len(camera.requests("rec_files")) == 2

    camera.release("rec_files")
    second = await task2

    assert [entry.timestamp.day for entry in first] == [1]
    assert [entry.timestamp.day for entry in second] == [2]


# -- _to_recording mapping --------------------------------------------------------


def test_to_recording_maps_fields():
    entry = sc._RecFileEntry(timestamp=datetime(2026, 7, 13, 8, 15, 48), disc=0, tag="A", duration_s=120)
    assert sc._to_recording(entry) == sc.Recording(
        recording_id="0-20260713081548",
        started_at=datetime(2026, 7, 13, 8, 15, 48, tzinfo=sc.dt_util.DEFAULT_TIME_ZONE),
        duration=timedelta(seconds=120),
        tag="A",
    )


def test_to_recording_missing_duration_defaults_to_zero():
    entry = sc._RecFileEntry(timestamp=datetime(2026, 7, 13, 8, 15, 48), disc=1, tag="M", duration_s=None)
    assert sc._to_recording(entry) == sc.Recording(
        recording_id="1-20260713081548",
        started_at=datetime(2026, 7, 13, 8, 15, 48, tzinfo=sc.dt_util.DEFAULT_TIME_ZONE),
        duration=timedelta(0),
        tag="M",
    )


def test_to_recording_maps_a_scheduled_recording():
    """Record Mode `Timing` recordings use their own tag, distinct from both alarm and manual."""
    entry = sc._RecFileEntry(timestamp=datetime(2026, 7, 13, 8, 15, 48), disc=1, tag="S", duration_s=1800)
    assert sc._to_recording(entry).tag == "S"


# -- GwellIPCamClient: quick record ---------------------------------------------


async def test_toggle_quick_record_starts_then_stops_and_restores_prior_mode(client, camera):
    """Also covers that the *original* record mode (not a hardcoded one) is what gets restored."""
    camera.settings = {sc.SETTING_RECORD_TYPE: 1}
    assert client.quick_record_active is False

    started, fresh = await client.async_toggle_quick_record()

    assert started is True
    assert fresh == {sc.SETTING_RECORD_TYPE: sc.RECORD_TYPE_MANUAL, sc.SETTING_REMOTE_RECORD: 1}
    assert client.quick_record_active is True

    stopped, fresh = await client.async_toggle_quick_record()

    assert stopped is False
    assert fresh == {sc.SETTING_RECORD_TYPE: 1, sc.SETTING_REMOTE_RECORD: 0}
    assert client.quick_record_active is False


async def test_quick_record_state_survives_a_reload_via_the_store(client, mock_store):
    """The whole point of persisting to a Store: a fresh client instance picks up the in-progress state."""
    mock_store["quick_record"].saved = {"saved_record_type": 2}
    assert client.quick_record_active is False
    await client.async_load_quick_record_state()
    assert client.quick_record_active is True


# -- GwellIPCamClient against the fake camera -------------------------------------


async def test_async_get_camera_time_localizes_naive_result(client, camera):
    camera.clock = datetime(2026, 7, 13, 8, 15)
    result = await client.async_get_camera_time()
    assert result == datetime(2026, 7, 13, 8, 15, tzinfo=sc.dt_util.DEFAULT_TIME_ZONE)


async def test_async_sync_time_pushes_current_local_time(client, camera):
    camera.clock = datetime(2000, 1, 1)
    result = await client.async_sync_time()
    assert abs(result - sc.dt_util.now()) < timedelta(minutes=2)
    assert camera.clock.year == sc.dt_util.now().year


async def test_async_sync_time_raises_when_clock_did_not_change(client, camera):
    """The write's own ack can't be trusted -- only a read-back showing reduced drift counts."""
    camera.clock = datetime(2000, 1, 1)
    camera.apply_clock_writes = False
    with pytest.raises(sc.APIError, match="did not change"):
        await client.async_sync_time()


async def test_async_get_storage_state_computes_used_from_total_minus_free(client, camera):
    camera.storage_mb = (3691 * 16, 2894 * 16)
    result = await client.async_get_storage_state()
    assert result == sc.StorageState(used_mb=(3691 - 2894) * 16, total_mb=3691 * 16)


async def test_async_get_storage_state_raises_on_implausible_capacity(client, camera):
    """Free > total can only come from a garbled/truncated reply -- must not report negative usage."""
    camera.storage_mb = (160, 320)
    with pytest.raises(sc.APIError, match="implausible"):
        await client.async_get_storage_state()


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda client: client.async_get_camera_time(), id="camera_time"),
        pytest.param(lambda client: client.async_get_storage_state(), id="storage_state"),
        pytest.param(lambda client: client.async_get_settings(), id="settings"),
        pytest.param(lambda client: client.async_get_record_quality(), id="record_quality"),
        pytest.param(lambda client: client.async_get_firmware_info(), id="firmware_info"),
    ],
)
async def test_an_unreachable_camera_raises_a_connection_error(client, camera, call):
    for kind in ("get_time", "get_sd_capacity", "settings", "get_record_quality", "update_check"):
        camera.fail_on(kind, OSError("host unreachable"))
    with pytest.raises(sc.APIConnectionError, match="host unreachable"):
        await call(client)


async def test_async_get_settings_filters_noise_via_clean_values(client, camera):
    camera.settings = {0: 1, 10: 999}  # 10 is a noise ID
    assert await client.async_get_settings() == {0: 1}


async def test_async_set_setting_succeeds_once_readback_confirms_the_value(client, camera):
    result = await client.async_set_setting(sc.SETTING_REMOTE_RECORD, 1)
    assert result == {sc.SETTING_REMOTE_RECORD: 1}
    assert camera.settings == {sc.SETTING_REMOTE_RECORD: 1}


async def test_async_set_setting_raises_when_readback_never_confirms(client, camera, monkeypatch):
    """A write ack alone is never trusted -- only a read-back match counts, and it can't be faked."""
    monkeypatch.setattr(sc, "_SET_SETTING_VERIFY_TIMEOUT_S", 0.05)
    camera.apply_writes = False
    with pytest.raises(sc.APIError, match="did not change"):
        await client.async_set_setting(sc.SETTING_REMOTE_RECORD, 1)


async def test_async_set_recording_state_writes_remote_record_setting(client, camera):
    await client.async_set_recording_state(enabled=True)
    assert camera.settings == {sc.SETTING_REMOTE_RECORD: 1}


async def test_async_get_record_quality_reads_the_cameras_value(client, camera):
    camera.record_quality = 3
    assert await client.async_get_record_quality() == 3


async def test_async_set_record_quality_succeeds_once_readback_confirms_the_value(client, camera):
    assert await client.async_set_record_quality(3) == 3
    assert camera.record_quality == 3


async def test_async_set_record_quality_raises_when_readback_never_confirms(client, camera, monkeypatch):
    monkeypatch.setattr(sc, "_SET_SETTING_VERIFY_TIMEOUT_S", 0.05)
    camera.apply_writes = False
    with pytest.raises(sc.APIError, match="did not change"):
        await client.async_set_record_quality(3)


async def test_async_get_record_plan_decodes_from_settings(client, camera):
    camera.settings = {sc.SETTING_RECORD_PLAN_TIME: sc.encode_record_plan_time(dtime(8, 0), dtime(18, 30))}
    assert await client.async_get_record_plan() == (dtime(8, 0), dtime(18, 30))


async def test_async_get_record_plan_returns_none_when_setting_missing(client):
    assert await client.async_get_record_plan() is None


async def test_async_set_record_plan_writes_encoded_setting(client, camera):
    await client.async_set_record_plan(dtime(8, 0), dtime(18, 30))
    assert camera.settings == {sc.SETTING_RECORD_PLAN_TIME: sc.encode_record_plan_time(dtime(8, 0), dtime(18, 30))}


async def test_async_format_sd_card_raises_on_failure_result(client, camera):
    camera.storage_mb = (160, 80)
    camera.format_code = 81
    with pytest.raises(sc.APIError, match="fail"):
        await client.async_format_sd_card()


async def test_async_format_sd_card_formats_the_card_the_camera_reported(client, camera):
    camera.storage_mb = (160, 80)
    camera.sd_id = 0x20
    await client.async_format_sd_card()
    assert [request.body[4] for request in camera.requests("format")] == [0x20]


async def test_async_get_recordings_maps_entries(client, camera):
    camera.recordings = [(datetime(2026, 7, 13, 8, 15, 48), "A", 120)]
    assert await client.async_get_recordings() == [
        sc.Recording(
            recording_id="0-20260713081548",
            started_at=datetime(2026, 7, 13, 8, 15, 48, tzinfo=sc.dt_util.DEFAULT_TIME_ZONE),
            duration=timedelta(seconds=120),
            tag="A",
        )
    ]


async def test_async_get_firmware_info_reports_update_available(client, camera):
    camera.update_result = 1
    camera.update_version = "21.0.0.31"
    result = await client.async_get_firmware_info()
    assert result == sc.FirmwareInfo(latest_version="21.0.0.31", release_summary=None, release_url=None)


async def test_async_get_firmware_info_reports_no_update(client):
    result = await client.async_get_firmware_info()
    assert result == sc.FirmwareInfo(latest_version="21.0.0.30", release_summary=None, release_url=None)


async def test_async_install_firmware_update_is_not_supported(client):
    with pytest.raises(sc.APIError, match="not supported"):
        await client.async_install_firmware_update()


async def test_async_ptz_sends_one_nudge_per_step(client, rtsp_camera):
    await client.rtsp_session.start()
    try:
        await client.async_ptz("down", steps=3, step_delay_ms=1)
        nudges = [head for head in rtsp_camera.heads if head.startswith("SET_PARAMETER")]
        assert len(nudges) == 3
        assert all("ptzCmd:DWON" in nudge for nudge in nudges)
    finally:
        await client.rtsp_session.stop()


async def test_streaming_serves_the_local_proxy_url_until_it_is_stopped(client, rtsp_camera, monkeypatch):
    monkeypatch.setattr(proxy_module, "_PROXY_PORT_BASE", 0)
    await client.async_start_streaming()
    try:
        assert client.rtsp_session.online
        assert rtsp_camera.requests[0].startswith("OPTIONS")
        proxy_port = client.rtsp_proxy.port
        assert await client.async_get_live_stream_url() == f"rtsp://127.0.0.1:{proxy_port}{sc.RTSP_PATH}"
    finally:
        await client.async_stop_streaming()
    await asyncio.wait_for(rtsp_camera.disconnected.wait(), timeout=2)
    with pytest.raises(ConnectionRefusedError):
        await asyncio.open_connection("127.0.0.1", proxy_port)


async def test_async_stop_streaming_closes_an_open_wire_and_the_next_call_reopens_it(client, camera):
    await client.async_get_settings()
    assert not camera.closed

    await client.async_stop_streaming()
    assert camera.closed

    await client.async_get_settings()
    assert not camera.closed
    assert len(camera.connected) == 2


async def test_async_stop_streaming_is_a_no_op_for_the_wire_when_never_connected(client, camera):
    await client.async_stop_streaming()
    assert not camera.closed
    assert camera.connected == []


async def test_a_failed_bind_closes_the_socket_instead_of_leaking_it(client, camera):
    """A failed bind/connect must not leak the raw socket; it should be closed before APIConnectionError propagates."""
    fake_sock = MagicMock()
    fake_sock.bind.side_effect = OSError("address already in use")
    camera.socket_module.socket = lambda *_args: fake_sock
    with pytest.raises(sc.APIConnectionError, match="address already in use"):
        await client.async_get_settings()
    assert fake_sock.close.called


async def test_async_discover_returns_every_camera_that_answers(hass, camera):
    found = await sc.GwellIPCamClient.async_discover(hass, timeout_s=0.3)
    assert found == [sc.DiscoveredCamera(host=camera.host, port=51880, contact_id="9999999", name="IPCam-9999999")]


async def test_async_discover_one_returns_the_camera_or_none(hass, camera):
    found = await sc.GwellIPCamClient.async_discover_one(hass, camera.host, timeout_s=0.3)
    assert found == sc.DiscoveredCamera(host=camera.host, port=51880, contact_id="9999999", name="IPCam-9999999")

    camera.discoverable = False
    assert await sc.GwellIPCamClient.async_discover_one(hass, camera.host, timeout_s=0.3) is None


async def test_async_get_identity_raises_when_not_discoverable(client, camera):
    camera.discoverable = False
    with pytest.raises(sc.APIConnectionError, match="no discovery reply"):
        await client.async_get_identity()


async def test_async_get_identity_raises_auth_error_when_unauthenticated(client, camera):
    camera.mute("device_info")
    with pytest.raises(sc.APIAuthError):
        await client.async_get_identity()


async def test_async_get_identity_builds_camera_identity(client):
    identity = await client.async_get_identity()
    assert identity == sc.CameraIdentity(
        contact_id="9999999", name="IPCam-9999999", model=sc._DEFAULT_MODEL_NAME, firmware_version="21.0.0.30"
    )


async def test_async_talk_opens_and_closes_a_talk_session(client):
    sent_pcm = b"\x00\x01" * 160
    with patch("custom_components.gwell_ipcam.api.TalkSession") as talk_session_cls:
        session = talk_session_cls.return_value
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)
        session.send_pcm16 = AsyncMock()
        await client.async_talk(sent_pcm)
    session.send_pcm16.assert_called_once_with(sent_pcm)


# -- _run_blocking: every raw exception gets mapped to our own hierarchy --------


async def test_run_blocking_wraps_oserror_as_connection_error(hass):
    def fn():
        raise OSError("Name or service not known")

    with pytest.raises(sc.APIConnectionError, match="Name or service not known"):
        await sc._run_blocking(hass, fn)


async def test_run_blocking_wraps_other_exceptions_as_api_error(hass):
    def fn():
        raise TypeError("'float' object cannot be interpreted as an integer")

    with pytest.raises(sc.APIError, match="float"):
        await sc._run_blocking(hass, fn)


async def test_run_blocking_passes_api_errors_through_unchanged(hass):
    def fn():
        raise sc.APIAuthError("nope")

    with pytest.raises(sc.APIAuthError, match="nope"):
        await sc._run_blocking(hass, fn)
