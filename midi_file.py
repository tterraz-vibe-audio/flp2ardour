"""Minimal Standard MIDI File writer (format 0)."""

from __future__ import annotations

import struct
from pathlib import Path


def _vlq(n: int) -> bytes:
    out = [n & 0x7F]
    n >>= 7
    while n:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    return bytes(reversed(out))


def write_smf(path: Path, notes, ppq: int, length: int, name: str = "") -> None:
    """notes: (start, duration, key, velocity, release) in ticks of `ppq`.

    The track ends at `length` ticks (the region length) or after the last note.
    """
    events = []
    for start, dur, key, vel, rel in notes:
        key = max(0, min(127, key))
        dur = max(1, dur)
        events.append((start + dur, 0, bytes([0x80, key, max(0, min(127, rel))])))
        events.append((start, 1, bytes([0x90, key, max(1, min(127, vel))])))
    events.sort(key=lambda e: (e[0], e[1]))
    body = bytearray()
    if name:
        raw = name.encode("utf-8")[:127]
        body += _vlq(0) + b"\xff\x03" + _vlq(len(raw)) + raw
    now = 0
    for tick, _order, data in events:
        body += _vlq(tick - now) + data
        now = tick
    end = max(length, now)
    body += _vlq(end - now) + b"\xff\x2f\x00"
    with open(path, "wb") as fh:
        fh.write(b"MThd" + struct.pack(">IHHH", 6, 0, 1, ppq))
        fh.write(b"MTrk" + struct.pack(">I", len(body)) + body)
