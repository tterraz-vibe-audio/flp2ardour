"""Writer of small synthetic FLP files (FL 21 layout) for the tests.

Only the events read by flp_reader are written, in FL's order: header,
patterns notes, channels (with pattern names in between), arrangements,
mixer. It is a test tool, not a faithful FL writer.
"""

from __future__ import annotations

import struct


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


class Flp:
    def __init__(self, version: str = "21.2.3.4004", ppq: int = 96):
        self.version = version
        self.ppq = ppq
        self.events = bytearray()
        self.n_channels = 0

    def ev(self, eid: int, value) -> None:
        if eid < 64:
            self.events += bytes([eid]) + struct.pack("<B", value & 0xFF)
        elif eid < 128:
            self.events += bytes([eid]) + struct.pack("<H", value & 0xFFFF)
        elif eid < 192:
            self.events += bytes([eid]) + struct.pack("<I", value & 0xFFFFFFFF)
        else:
            data = value if isinstance(value, (bytes, bytearray)) else \
                (value + "\0").encode("utf-16-le")
            self.events += bytes([eid]) + _varint(len(data)) + data

    def text(self, eid: int, text: str) -> None:
        self.ev(eid, text)

    def bytes(self) -> bytes:
        head = b"FLhd" + struct.pack("<IhHH", 6, 0, self.n_channels, self.ppq)
        return head + b"FLdt" + struct.pack("<I", len(self.events)) + bytes(self.events)


def note(pos, length, key, channel, vel=100, fine=120, flags=0x4000, release=64) -> bytes:
    return struct.pack("<IHHIHHBBBBBBBB", pos, flags, channel, length, key, 0, fine, 0, release,
                       0, 64, vel, 128, 128)


def playlist_item(pos, length, track, pattern=None, channel=None, start=None, end=None,
                  muted=False, size=60) -> bytes:
    base = 0x5000
    item = base + pattern if pattern is not None else channel
    if pattern is not None:
        s = 0xFFFFFFFF if start is None else int(start)
        e = 0xFFFFFFFF if end is None else int(end)
        offs = struct.pack("<II", s, e)
    else:
        offs = struct.pack("<ff", -1.0 if start is None else start, -1.0 if end is None else end)
    rec = struct.pack("<IHHIHH", pos, base, item, length, 499 - track, 0)
    rec += bytes([120, 0]) + struct.pack("<H", 0x2040 if muted else 0x40)
    rec += bytes([64, 100, 128, 128]) + offs
    return rec + bytes(size - len(rec))


def wrapper_state(name: str, vendor: str = "") -> bytes:
    out = struct.pack("<I", 10)
    for rid, text in ((54, name), (56, vendor)):
        data = text.encode("utf-8")
        out += struct.pack("<IQ", rid, len(data)) + data
    return out


LFO_OFF_TAIL = bytes.fromhex(
    "01000000" + "ff" * 16 + "80000000800000000000000080000000050000000300000001000000") + bytes(64)


def automation_data(points, lfo: bool = False) -> bytes:
    """Event 234: points (beat, value, tension, mode), beats absolute."""
    out = struct.pack("<IIBII", 1, 64, 0, 4, 3) + struct.pack("<I", len(points))
    last = 0.0
    for beat, value, tension, mode in points:
        out += struct.pack("<ddfB3x", beat - last, value, tension, mode)
        last = beat
    tail = bytearray(LFO_OFF_TAIL)
    if lfo:
        tail[-32:-28] = b"\xff\xff\xff\xff"
    return out + bytes(tail)


def automation_link(source: int, param: int, target: int) -> bytes:
    return struct.pack("<HHIHHII", 0, source, 0, param, target, 8, 0x1D5)


def mixer_param(pid: int, insert: int, slot: int, value: int, ptype: int = 0x1F) -> bytes:
    return bytes(4) + struct.pack("<BBHi", pid, ptype, 0x2000 + (insert << 6) + slot, value)
