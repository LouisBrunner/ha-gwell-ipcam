"""Wire-format regression tests for custom_components/gwell_ipcam/rtsp.py; plain pytest, no HA test harness needed."""

from __future__ import annotations

import asyncio
import gc
from unittest.mock import patch

import pytest

from custom_components.gwell_ipcam import rtsp as sc


def test_parse_content_length_returns_zero_when_absent():
    assert sc._parse_content_length("RTSP/1.0 200 OK\r\nCSeq: 1") == 0


def test_parse_content_length_accepts_a_valid_value():
    assert sc._parse_content_length("RTSP/1.0 200 OK\r\nContent-Length: 42") == 42


def test_parse_content_length_rejects_an_unparsable_value():
    with pytest.raises(sc.RTSPError, match="unparsable"):
        sc._parse_content_length("RTSP/1.0 200 OK\r\nContent-Length: not-a-number")


def test_parse_content_length_rejects_a_negative_value():
    """A negative value would desync the buffer parser (`del buf[:total_len]` deletes too few bytes)."""
    with pytest.raises(sc.RTSPError, match="implausible"):
        sc._parse_content_length("RTSP/1.0 200 OK\r\nContent-Length: -1")


def test_parse_content_length_accepts_the_maximum_allowed_value():
    header = f"RTSP/1.0 200 OK\r\nContent-Length: {sc._MAX_CONTENT_LENGTH}"
    assert sc._parse_content_length(header) == sc._MAX_CONTENT_LENGTH


def test_parse_content_length_rejects_an_implausibly_large_value():
    """An unbounded value would grow the read buffer indefinitely waiting for a body that never arrives."""
    header = f"RTSP/1.0 200 OK\r\nContent-Length: {sc._MAX_CONTENT_LENGTH + 1}"
    with pytest.raises(sc.RTSPError, match="implausible"):
        sc._parse_content_length(header)


def test_parse_cseq_accepts_a_valid_value():
    assert sc._parse_cseq("42") == 42


def test_parse_cseq_rejects_an_unparsable_value():
    """A malformed CSeq used to raise a bare ValueError that killed the reconnect supervisor permanently."""
    with pytest.raises(sc.RTSPError, match="unparsable"):
        sc._parse_cseq("not-a-number")


@pytest.mark.asyncio
async def test_cancel_and_wait_does_not_leave_an_already_failed_tasks_exception_unretrieved(caplog):
    """Returning early for an already-done task must still consume its exception, not just avoid re-raising it."""

    async def _failed() -> None:
        msg = "boom"
        raise sc.RTSPError(msg)

    task = asyncio.ensure_future(_failed())
    with pytest.raises(sc.RTSPError):
        await task

    with caplog.at_level("ERROR", logger="asyncio"):
        await sc.cancel_and_wait(task)
        del task
        gc.collect()
    assert "was never retrieved" not in caplog.text


@pytest.mark.asyncio
async def test_cancel_and_wait_does_not_reraise_cancelled_error_for_an_already_cancelled_task():
    task = asyncio.ensure_future(asyncio.sleep(10))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await asyncio.wait_for(sc.cancel_and_wait(task), timeout=1)


@pytest.fixture
def session() -> sc.RTSPSession:
    return sc.RTSPSession("127.0.0.1", sc.CameraLinkStatus())


@pytest.mark.asyncio
async def test_a_failed_handshake_step_closes_the_connection_instead_of_leaking_the_socket(rtsp_camera, session):
    """A failure partway through OPTIONS/DESCRIBE/SETUP/PLAY must not leave the TCP connection open and unreferenced."""
    rtsp_camera.fail_method = "SETUP"
    await session.start()
    try:
        async with asyncio.timeout(2):
            await rtsp_camera.disconnected.wait()
        assert not session.online
        assert isinstance(session.last_error, sc.RTSPError)
        assert "SETUP failed" in str(session.last_error)
    finally:
        await session.stop()


@pytest.mark.asyncio
async def test_the_session_goes_offline_when_the_camera_goes_silent_without_closing_the_socket(
    rtsp_camera, session, monkeypatch
):
    """A stalled-but-not-closed connection must not hang the reader forever, or `online` never flips to False."""
    monkeypatch.setattr(sc, "_IDLE_READ_TIMEOUT_S", 0.05)
    await session.start()
    try:
        assert session.online
        await asyncio.wait_for(rtsp_camera.disconnected.wait(), timeout=2)
        assert not session.online
        assert isinstance(session.last_error, sc.RTSPError)
        assert "no data received" in str(session.last_error)
    finally:
        await session.stop()


@pytest.mark.asyncio
async def test_stop_does_not_hang_after_the_read_loop_already_failed(rtsp_camera, session, monkeypatch):
    monkeypatch.setattr(sc, "_IDLE_READ_TIMEOUT_S", 0.05)
    await session.start()
    await asyncio.wait_for(rtsp_camera.disconnected.wait(), timeout=2)

    await asyncio.wait_for(session.stop(), timeout=2)


async def _crash_the_supervisor(rtsp_camera, session, monkeypatch):
    """Drop the camera, then make the reconnect attempt hit a non-network error, as a coding mistake would."""
    monkeypatch.setattr(sc, "_INITIAL_RECONNECT_INTERVAL_S", 0.01)
    rtsp_camera.hang_up_after_play = True
    attempted = asyncio.Event()

    async def _boom(*_args: object, **_kwargs: object) -> None:
        attempted.set()
        msg = "not a network error at all"
        raise TypeError(msg)

    await session.start()
    with patch("asyncio.open_connection", _boom):
        await asyncio.wait_for(attempted.wait(), timeout=2)
        await asyncio.sleep(0.01)
    session.restart_supervisor_if_dead()


@pytest.mark.asyncio
async def test_a_non_network_error_in_the_reconnect_loop_is_reported_not_swallowed(
    rtsp_camera, session, monkeypatch, caplog
):
    """A real coding mistake (e.g. a typo) must crash loudly, not get absorbed as routine retry noise."""
    try:
        await _crash_the_supervisor(rtsp_camera, session, monkeypatch)
        assert "died unexpectedly" in caplog.text
        assert "not a network error at all" in caplog.text
    finally:
        await session.stop()


@pytest.mark.asyncio
async def test_restart_supervisor_if_dead_is_a_noop_while_the_loop_is_still_running(rtsp_camera, session, caplog):
    await session.start()
    try:
        session.restart_supervisor_if_dead()
        await asyncio.sleep(0.05)

        assert session.online
        assert rtsp_camera.connections == 1
        assert "died unexpectedly" not in caplog.text
    finally:
        await session.stop()


@pytest.mark.asyncio
async def test_restart_supervisor_if_dead_recreates_a_crashed_loop(rtsp_camera, session, monkeypatch):
    """The coordinator calls this every poll cycle; a crashed loop must come back, not stay dead forever."""
    try:
        await _crash_the_supervisor(rtsp_camera, session, monkeypatch)
        rtsp_camera.hang_up_after_play = False
        rtsp_camera.played.clear()
        await asyncio.wait_for(rtsp_camera.played.wait(), timeout=2)
        await asyncio.sleep(0.05)

        assert session.online
        assert rtsp_camera.connections == 2
    finally:
        await session.stop()
