"""Retry and failure logging around one washer read (no Home Assistant needed)."""
from __future__ import annotations

import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "custom_components"))

from haier_local import decoder  # noqa: E402

GOOD = {"machineStatus": "standby"}


class _Reads:
    """Stands in for read_state_once: returns or raises the given outcomes in order."""

    def __init__(self, *outcomes) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    def __call__(self, host: str, device_id: str, local_key: str) -> dict:
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class _Sleeps(list):
    def __call__(self, seconds: float) -> None:
        self.append(seconds)


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _run(reads: _Reads, **kwargs):
    """Call read_state with read_state_once replaced; return (result or error, sleeps, logs)."""
    original = decoder.read_state_once
    handler = _Records()
    logger = logging.getLogger(decoder.__name__)
    logger.addHandler(handler)
    sleeps = _Sleeps()
    decoder.read_state_once = reads
    try:
        try:
            result = decoder.read_state("h", "d", "k", sleep=sleeps, **kwargs)
        except Exception as err:  # noqa: BLE001 - the error is the result under test
            result = err
    finally:
        decoder.read_state_once = original
        logger.removeHandler(handler)
    return result, sleeps, handler.records


def _empty_report() -> decoder.EmptyReportError:
    return decoder.EmptyReportError([b"\x00" * 10, b"\x01" * 30])


def test_first_read_succeeds_without_retry() -> None:
    reads = _Reads(GOOD)
    result, sleeps, logs = _run(reads)
    assert result == GOOD
    assert reads.calls == 1
    assert sleeps == []
    assert logs == []


def test_one_failed_read_is_retried_and_logged() -> None:
    reads = _Reads(_empty_report(), GOOD)
    result, sleeps, logs = _run(reads)
    assert result == GOOD
    assert reads.calls == 2
    assert sleeps == [decoder.RETRY_DELAY]
    assert [r.levelno for r in logs] == [logging.WARNING]
    message = logs[0].getMessage()
    assert "1 of 2" in message
    assert "EmptyReportError" in message
    assert "report lengths [10, 30]" in message


def test_two_failed_reads_raise_the_last_error() -> None:
    first, last = _empty_report(), OSError("timed out")
    reads = _Reads(first, last)
    result, sleeps, logs = _run(reads)
    assert result is last
    assert reads.calls == 2
    assert sleeps == [decoder.RETRY_DELAY]
    assert len(logs) == 1  # only the retried attempt; the coordinator reports the last


def test_single_attempt_does_not_retry() -> None:
    error = OSError("refused")
    result, sleeps, logs = _run(_Reads(error), attempts=1)
    assert result is error
    assert sleeps == []
    assert logs == []


def test_empty_report_error_names_lengths_and_complete_length() -> None:
    try:
        decoder.decode_reports([b"\x00" * 10, b"\x01" * 30])
    except decoder.EmptyReportError as err:
        assert err.blob_lengths == [10, 30]
        assert err.full_length > decoder.ATTR_BASE
        assert str(err).startswith("decrypted report but no class-0501 fields placed")
        assert f"complete report {err.full_length}" in str(err)
    else:
        raise AssertionError("short reports must raise EmptyReportError")
