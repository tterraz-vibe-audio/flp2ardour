"""State of a VST3 plugin hosted by FL's Fruity Wrapper, made loadable by Ardour.

The wrapper's state is a list of records (u32 id, u32 size, data). Record 53
holds the plugin data: for a VST3 plugin, an 80-byte header, then blocks
(u32 type, u64 size, data): type 3 = component state, type 2 = controller
state, type 4 = list of parameter ids (not needed).

Ardour keeps a VST3 state in the session as the base64 of a .vstpreset file
(libs/ardour/vst3_plugin.cc, VST3PI::save_state): "VST3", i32 version 1, class
id as 32 ASCII hex characters, i64 offset of the chunk list, the chunks, then
"List", i32 count and (4-char id, i64 offset, i64 size) per chunk.
"""

from __future__ import annotations

import base64
import struct

from flp_reader import read_records

REC_DATA = 53
HEADER = 80
BLOCK_COMPONENT, BLOCK_CONTROLLER = 3, 2


def fl_vst3_blocks(state: bytes) -> dict[int, bytes] | None:
    """Component and controller states of a wrapped VST3 plugin (None if not VST3)."""
    try:
        records = dict(read_records(state, 4))
    except Exception:            # noqa: BLE001 - unknown wrapper layout
        return None
    data = records.get(REC_DATA, b"")
    if len(data) < HEADER + 12 or struct.unpack_from("<I", data, 0)[0] != 1:
        return None
    blocks: dict[int, bytes] = {}
    off = HEADER
    while off + 12 <= len(data):
        typ, size = struct.unpack_from("<IQ", data, off)
        if off + 12 + size > len(data):
            return None
        blocks[typ] = data[off + 12:off + 12 + size]
        off += 12 + size
    if off != len(data) or BLOCK_COMPONENT not in blocks:
        return None
    return {t: blocks[t] for t in (BLOCK_COMPONENT, BLOCK_CONTROLLER) if t in blocks}


def vstpreset(class_id: str, blocks: dict[int, bytes]) -> bytes:
    """.vstpreset bytes for the class id (Ardour's unique-id, 32 hex characters)."""
    cid = class_id.encode("ascii")
    if len(cid) != 32:
        raise ValueError(f"VST3 class id of 32 characters expected: {class_id}")
    out = bytearray(b"VST3" + struct.pack("<i", 1) + cid + struct.pack("<q", 0))
    entries = []
    for typ, chunk_id in ((BLOCK_COMPONENT, b"Comp"), (BLOCK_CONTROLLER, b"Cont")):
        if typ in blocks:
            entries.append((chunk_id, len(out), len(blocks[typ])))
            out += blocks[typ]
    struct.pack_into("<q", out, 40, len(out))
    out += b"List" + struct.pack("<i", len(entries))
    for chunk_id, off, size in entries:
        out += chunk_id + struct.pack("<qq", off, size)
    return bytes(out)


def ardour_chunk(class_id: str, blocks: dict[int, bytes]) -> str:
    return base64.b64encode(vstpreset(class_id, blocks)).decode("ascii")
