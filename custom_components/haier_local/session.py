"""One read-only uSS session with the washer that ends only when the status report is in.

After the handshake the washer pushes its status report (6D01) and then its
alarm frame (0F5A), normally about 60 ms after HELLO_DONE_RESP. Now and then,
in clusters, the push comes late or not at all. A read that stops after a short
silence then holds only the handshake reply and decodes to nothing, which made
every entity unavailable for a poll.

So this session waits for the status report itself, not for silence:

* until the report arrives, it waits up to the full timeout;
* if no report has arrived ``query_after`` seconds after HELLO_DONE_RESP, it
  asks for one with the read-only getAllProperty query (4D01), which the washer
  answers within tens of milliseconds;
* once the report is in, a short idle window collects the frames that follow
  it (the alarm frame), then the session closes.

Nothing here writes to the washer: 4D01 is a status request that changes nothing.
"""
from __future__ import annotations

import socket
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

_VENDOR = Path(__file__).resolve().parent / "vendor"
if str(_VENDOR) not in sys.path:
    sys.path.insert(0, str(_VENDOR))

from haier_local_hrdp import uss  # noqa: E402


#: Seconds to wait for the pushed report before asking for it.
QUERY_AFTER = 1.0
#: Seconds of silence after the status report before the session closes.
COLLECT_IDLE = 0.6


class NoStatusReport(RuntimeError):
    """The session ended without a status report."""


@dataclass
class SessionResult:
    blobs: list[bytes]
    #: Seconds from HELLO_DONE_RESP to the first status report.
    status_after: float
    #: Seconds from HELLO_DONE_RESP to the getAllProperty query, or None if not sent.
    queried_after: float | None = None
    #: Frame kinds in arrival order, for logs.
    frames: list[str] = field(default_factory=list)


def _frame_name(blob: bytes) -> str:
    command = uss.epp_command(blob)
    return command.hex() if command else f"{len(blob)}B"


def is_status_report(blob: bytes, status_cmd: str = "6D01") -> bool:
    """True if ``blob`` is a report of command ``status_cmd`` (hex, e.g. ``"6D01"``)."""
    return uss.epp_command(blob) == bytes.fromhex(status_cmd)


def read_session(
    host: str,
    device_id: str,
    local_key: str,
    *,
    timeout: float = 4.0,
    query_after: float = QUERY_AFTER,
    collect_idle: float = COLLECT_IDLE,
    connect=socket.create_connection,
    clock=time.monotonic,
) -> SessionResult:
    """Run one session and return its decrypted blobs once the status report is in."""
    sock = connect((host, uss.USS_PORT), timeout=timeout)
    try:
        sock.sendall(uss.hello_message(device_id, sn=1, pro_ver=2))
        hello, buf = uss._recv_message_with_tail(sock)
        resp = uss.check_hello_resp(hello)
        speak = uss.negotiated_type_byte(hello, requested=uss.TYPE_BYTE[2])
        sock.sendall(
            uss.encode_message(uss.INFO_HELLO_DONE, 2, b"", type_byte=speak, session=resp.session)
        )
        deadline = clock() + timeout
        done_at: float | None = None
        seq_base: int | None = None
        queried_at: float | None = None
        status_at: float | None = None
        blobs: list[bytes] = []
        frames: list[str] = []
        while True:
            now = clock()
            messages = list(uss.split_messages(buf))
            buf = buf[sum(len(raw) for raw in messages):]
            for raw in messages:
                message = uss.decode_message(raw)
                if message.info_type == uss.INFO_HELLO_DONE_RESP and done_at is None:
                    done_at = now
                    frames.append("done")
                    try:
                        seq_base = uss.session_sequence_base(message, local_key)
                    except RuntimeError:
                        seq_base = None  # the status decrypt will fail too; keep listening
                    continue
                if len(message.payload) < 48:
                    frames.append(f"ctl{message.info_type}")
                    continue
                try:
                    blob = uss.biz_decrypt(message.payload, local_key)[1]
                except ValueError:
                    frames.append("undecryptable")
                    continue
                blobs.append(blob)
                frames.append(_frame_name(blob))
                if status_at is None and is_status_report(blob):
                    status_at = now

            if (
                status_at is None
                and queried_at is None
                and done_at is not None
                and seq_base is not None
                and now - done_at >= query_after
            ):
                envelope = uss.build_cae_op_request(uss.getallproperty_epp_frame(), device_id, 1)
                sock.sendall(
                    uss.encode_message(
                        0x64,
                        0,
                        uss.biz_encrypt(seq_base, envelope, local_key),
                        type_byte=speak,
                        flag=uss.FLAG_BIZ_ENCRYPTED,
                        session=resp.session,
                    )
                )
                queried_at = now
                frames.append("query")

            remaining = deadline - now
            if remaining <= 0:
                break
            if status_at is not None:
                wait = min(remaining, collect_idle)
            elif queried_at is None and done_at is not None and seq_base is not None:
                wait = min(remaining, max(0.0, done_at + query_after - now)) or 0.001
            else:
                wait = remaining
            sock.settimeout(wait)
            try:
                chunk = sock.recv(4096)
            except (TimeoutError, socket.timeout):
                if status_at is not None:
                    break  # the idle window after the report has passed
                continue
            if not chunk:
                break
            buf += chunk
    finally:
        sock.close()

    if status_at is None:
        asked = (
            f"; asked with getAllProperty {queried_at - done_at:.1f} s after the handshake"
            if queried_at is not None and done_at is not None
            else ""
        )
        raise NoStatusReport(
            f"no status report within {timeout:.0f} s{asked} (session carried: "
            f"{', '.join(frames) or 'nothing'})"
        )
    origin = done_at if done_at is not None else status_at
    return SessionResult(
        blobs=blobs,
        status_after=status_at - origin,
        queried_after=None if queried_at is None else queried_at - origin,
        frames=frames,
    )
