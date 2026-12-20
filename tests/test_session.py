"""The read session ends on the status report, not on silence (no Home Assistant needed).

A fake washer speaks the real framing and encryption, so these tests run the
session code unchanged; only the socket is replaced.
"""
from __future__ import annotations

import socket
import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "custom_components"))

from haier_local import decoder, session  # noqa: E402
from haier_local_hrdp import uss  # noqa: E402

KEY = "00112233445566778899aabbccddeeff"
DEVICE = "AABBCCDDEEFF"
SESSION_ID = 7

# Short windows keep the tests fast; the logic is the same as with the defaults.
TIMING = {"timeout": 1.0, "query_after": 0.15, "collect_idle": 0.05}


def _report(command: str, length: int) -> bytes:
    """A decrypted report: CAE header bytes, then an EPP frame carrying ``command``."""
    frame = b"\xff\xff\x0a" + b"\x00" * 6 + b"\x06" + bytes.fromhex(command)
    blob = b"\x00" * 20 + frame
    return blob + b"\x00" * (length - len(blob))


STATUS = _report("6d01", 229)
ALARM = _report("0f5a", 105)


def _push(sn: int, blob: bytes) -> bytes:
    return uss.encode_message(100, sn, uss.biz_encrypt(sn, blob, KEY), flag=1, session=SESSION_ID)


class FakeWasher:
    """Answers the handshake, then pushes status + alarm after ``push_delay`` (None: never).

    ``answer_query`` decides whether a getAllProperty query draws a status reply.
    """

    def __init__(self, push_delay: float | None = 0.06, answer_query: bool = True) -> None:
        self.push_delay = push_delay
        self.answer_query = answer_query
        self.queue: list[tuple[float, bytes]] = []
        self.queries = 0
        self.timeout: float | None = None
        self.closed = False

    # socket.create_connection stand-in
    def __call__(self, address, timeout=None):
        assert address[1] == uss.USS_PORT
        self.timeout = timeout
        return self

    def _later(self, delay: float, data: bytes) -> None:
        self.queue.append((time.monotonic() + delay, data))
        self.queue.sort(key=lambda item: item[0])

    def sendall(self, data: bytes) -> None:
        message = uss.decode_message(data)
        if message.info_type == uss.INFO_HELLO:
            self._later(0.0, uss.encode_message(
                uss.INFO_HELLO_RESP, 1, struct.pack(">II", 1, 4), session=SESSION_ID))
        elif message.info_type == uss.INFO_HELLO_DONE:
            done = uss.biz_encrypt(0, struct.pack(">I", 100), KEY)
            self._later(0.0, uss.encode_message(
                uss.INFO_HELLO_DONE_RESP, 2, done, session=SESSION_ID))
            if self.push_delay is not None:
                self._later(self.push_delay, _push(3, STATUS))
                self._later(self.push_delay + 0.005, _push(4, ALARM))
        elif message.info_type == 0x64:
            self.queries += 1
            # The query must be the read-only getAllProperty frame and nothing else.
            _, envelope = uss.biz_decrypt(message.payload, KEY)
            assert envelope.endswith(uss.getallproperty_epp_frame())
            if self.answer_query:
                self._later(0.02, _push(5, STATUS))
                self._later(0.025, _push(6, ALARM))
        else:
            raise AssertionError(f"unexpected message {message.info_type}")

    def settimeout(self, value: float | None) -> None:
        self.timeout = value

    def recv(self, size: int) -> bytes:
        start = time.monotonic()
        while True:
            now = time.monotonic()
            due = [item for item in self.queue if item[0] <= now]
            if due:
                self.queue = [item for item in self.queue if item[0] > now]
                return b"".join(data for _, data in due)
            if self.timeout is not None and now - start >= self.timeout:
                raise socket.timeout("timed out")
            time.sleep(0.002)

    def close(self) -> None:
        self.closed = True


def _read(washer: FakeWasher, **overrides):
    return session.read_session("h", DEVICE, KEY, connect=washer, **{**TIMING, **overrides})


def test_normal_push_needs_no_query() -> None:
    washer = FakeWasher(push_delay=0.06)
    result = _read(washer)
    assert washer.queries == 0
    assert result.queried_after is None
    assert result.frames == ["done", "6d01", "0f5a"]
    assert 0.05 <= result.status_after < 0.15
    assert washer.closed


def test_late_push_is_waited_for() -> None:
    # Later than the old 0.6 s idle cut-off would allow (scaled: idle 0.05 s here),
    # but before the query is due.
    washer = FakeWasher(push_delay=0.12)
    result = _read(washer)
    assert washer.queries == 0
    assert result.frames == ["done", "6d01", "0f5a"]
    assert result.status_after >= 0.12


def test_missing_push_is_asked_for() -> None:
    washer = FakeWasher(push_delay=None)
    result = _read(washer)
    assert washer.queries == 1
    assert result.queried_after is not None and result.queried_after >= TIMING["query_after"]
    assert result.frames == ["done", "query", "6d01", "0f5a"]
    assert result.status_after > result.queried_after


def test_no_report_at_all_raises_with_the_frames_seen() -> None:
    washer = FakeWasher(push_delay=None, answer_query=False)
    started = time.monotonic()
    try:
        _read(washer)
    except session.NoStatusReport as err:
        assert "no status report within 1 s" in str(err)
        assert "asked with getAllProperty" in str(err)
        assert "done, query" in str(err)
    else:
        raise AssertionError("a session without a report must raise")
    assert washer.queries == 1
    assert time.monotonic() - started < TIMING["timeout"] + 0.5
    assert washer.closed


def test_alarm_frame_alone_is_not_decoded_as_status() -> None:
    # Decoding the alarm frame with the status map used to place dozens of
    # wrong values; now a session with only an alarm frame decodes to nothing.
    assert decoder._MODEL.decode(ALARM, status_cmd="6D01")  # the old trap
    try:
        decoder.decode_reports([ALARM])
    except decoder.EmptyReportError:
        pass
    else:
        raise AssertionError("an alarm frame must not decode as status")


def test_status_report_is_decoded_and_alarm_ignored() -> None:
    state = decoder.decode_reports([ALARM, STATUS])
    assert state == {**decoder.decode_reports([STATUS]), "_blob_lengths": [105, 229]}
