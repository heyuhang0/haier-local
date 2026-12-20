"""Local uSS reader + class-0501 decoder for this washer.

No cloud, no Home Assistant types: the coordinator runs this in an executor.
"""
from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

from .profile import DEVICE

_VENDOR = Path(__file__).resolve().parent / "vendor"
if str(_VENDOR) not in sys.path:
    sys.path.insert(0, str(_VENDOR))

from haier_local_hrdp.device_model import ATTR_BASE, model_for  # noqa: E402
from haier_local_hrdp.udiscovery import query as _udiscovery_query  # noqa: E402
from haier_local_hrdp.uss import parse_alarm_frame  # noqa: E402

from . import session  # noqa: E402

_LOGGER = logging.getLogger(__name__)

# One poll in a few hundred returns reports that place no field, and the next
# poll is fine. A second read inside the same update keeps the entities
# available through such a blip; a washer that is really gone still fails
# both reads and goes unavailable.
READ_ATTEMPTS = 2
RETRY_DELAY = 2.0

_MODEL = model_for(DEVICE.map_typeid)
if _MODEL is None:
    raise RuntimeError(
        f"device map {DEVICE.map_typeid} is not in the vendored catalogue"
    )


def map_field_names() -> frozenset[str]:
    """Field names present in the selected catalogue map."""
    return frozenset(field.name for field in _MODEL.fields)


def discover_device(host: str):
    """Key-free UDISCOVERY: returns DeviceInfo or None."""
    return _udiscovery_query(host, timeout=2.0)


def decode_reports(
    blobs: list[bytes],
    *,
    status_cmd: str = "6D01",
    only: frozenset[str] | None = None,
) -> dict:
    """Decode a uSS status burst with the profile's fixed map.

    The integration and the standalone reader both call this function, so a
    successful reader run exercises the same decode path as setup.
    """
    # Only status reports carry the class-0501 layout. Decoding the alarm frame
    # (or any other frame) with the status map places dozens of wrong values.
    decoded = [
        _MODEL.decode(blob, status_cmd=status_cmd, only=only)
        for blob in blobs
        if len(blob) > 20 and session.is_status_report(blob, status_cmd)
    ]
    state = max(decoded, key=len) if decoded else {}
    if not state:
        raise EmptyReportError(blobs, status_cmd=status_cmd)
    state["_blob_lengths"] = [len(blob) for blob in blobs]
    state.update(parse_alarms(blobs))
    return state


class EmptyReportError(RuntimeError):
    """A session decrypted reports, but none of them placed a class-0501 field.

    The message lists each report's length next to the length of a complete
    report, so the log shows whether the washer sent a short report or a
    different kind of message.
    """

    def __init__(self, blobs: list[bytes], *, status_cmd: str = "6D01") -> None:
        self.blob_lengths = [len(blob) for blob in blobs]
        self.full_length = _MODEL.extent(status_cmd) * 2 + ATTR_BASE
        super().__init__(
            "decrypted report but no class-0501 fields placed "
            f"(report lengths {self.blob_lengths}, complete report {self.full_length})"
        )


def read_state_once(host: str, device_id: str, local_key: str) -> dict:
    """One read-only uSS session, decoded with the class 0501 map."""
    result = session.read_session(host, device_id, local_key, timeout=4.0)
    if result.queried_after is not None:
        _LOGGER.info(
            "Washer pushed no status report within %.1f s; asked for it and got it "
            "%.2f s after the handshake (frames: %s)",
            result.queried_after,
            result.status_after,
            ", ".join(result.frames),
        )
    else:
        _LOGGER.debug(
            "Washer status report %.3f s after the handshake (frames: %s)",
            result.status_after,
            ", ".join(result.frames),
        )
    return decode_reports(result.blobs)


def read_state(
    host: str,
    device_id: str,
    local_key: str,
    *,
    attempts: int = READ_ATTEMPTS,
    retry_delay: float = RETRY_DELAY,
    sleep=time.sleep,
) -> dict:
    """Read the washer, retrying a failed session before giving up.

    Every failed attempt except the last is logged as a warning with its
    cause; the last one is raised for the coordinator to report.
    """
    for attempt in range(1, attempts + 1):
        try:
            return read_state_once(host, device_id, local_key)
        except Exception as err:  # noqa: BLE001 - any transport/decode failure is retried
            if attempt >= attempts:
                raise
            _LOGGER.warning(
                "Washer read %d of %d failed, retrying in %.0f s: %s: %s",
                attempt,
                attempts,
                retry_delay,
                type(err).__name__,
                err,
            )
            sleep(retry_delay)
    raise RuntimeError("attempts must be at least 1")


def parse_alarms(blobs: list[bytes]) -> dict:
    """Collect fault positions using this washer's own alarm names.

    ``parse_alarm_frame`` defaults to an air-conditioner label table; using it
    for a washer would confidently name the wrong fault.
    """
    names = _MODEL.alarm_names()
    alarm_count = 0
    alarm_codes: list = []
    alarm_labels: list = []
    for blob in blobs:
        alarm = parse_alarm_frame(blob, names, shared_table=False)
        if not alarm:
            continue
        alarm_count += int(alarm.get("alarm_count") or 0)
        alarm_codes.extend(alarm.get("alarm_codes") or [])
        alarm_labels.extend(alarm.get("alarm_labels") or [])
    return {
        "_alarm_count": alarm_count,
        "_alarm_codes": alarm_codes,
        "_alarm_labels": alarm_labels,
    }
