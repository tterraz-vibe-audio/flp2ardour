"""Reader of FL Studio project files (.flp).

Target: FL Studio 21. Also reads FL 20 and FL 2024-2026 files as far as the
layout is known (record sizes are checked, not assumed).

Format (reverse-engineered by PyFLP and FLPKit; both used as references only):
header "FLhd" (format i16, channels u16, ppq u16), then "FLdt" (size u32) and a
stream of events. Event id < 64: 1-byte value, < 128: 2 bytes, < 192: 4 bytes,
otherwise a varint length and a blob.

Only what the conversion needs is decoded. Python standard library only.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

# Event ids.
EV_CHANNEL_ENABLED = 0
EV_TIMESIG_NUM = 17
EV_TIMESIG_BEAT = 18
EV_CHANNEL_TYPE = 21
EV_CHANNEL_ROUTED_TO = 22          # i8, up to FL 24.2
EV_TM_NUMERATOR = 33
EV_TM_DENOMINATOR = 34
EV_CHANNEL_NEW = 64
EV_PATTERN_NEW = 65
EV_CHANNEL_FX_FLAGS = 70           # bit 1: reverse
EV_CHANNEL_CHILDREN = 94           # layer children, one event per child
EV_SLOT_INDEX = 98
EV_ARRANGEMENT_NEW = 99
EV_ARRANGEMENT_CURRENT = 100
EV_CHANNEL_ROUTED_TO_WORD = 104    # u16, FL 24.2.99+
EV_ROOT_NOTE = 135
EV_FINE_TUNE = 142
EV_INSERT_OUTPUT = 147             # ends the events of one mixer insert
EV_TM_POSITION = 148
EV_TEMPO = 156                     # BPM x 1000
EV_EVENT_172 = 172                 # 3-byte payload from FL 25.2.3
EV_CHANNEL_NAME_OLD = 192
EV_PATTERN_NAME = 193
EV_SAMPLE_PATH = 196
EV_FL_VERSION = 199
EV_PLUGIN_INTERNAL_NAME = 201
EV_PLUGIN_NAME = 203               # also the channel name from FL 12
EV_INSERT_NAME = 204
EV_TM_NAME = 205
EV_PLUGIN_WRAPPER = 212            # u32 insert, u32 slot for mixer plugins
EV_PLUGIN_DATA = 213
EV_CHANNEL_PARAMETERS = 215        # sampler parameters; stretch at 96-111
EV_CHANNEL_LEVELS = 219            # u32 pan, u32 volume, i32 pitch (cents)
EV_PATTERN_AUTOMATION = 223        # automation recorded in patterns (12-byte records)
EV_PATTERN_NOTES = 224
EV_MIXER_PARAMS = 225
EV_AUTOMATION_LINK = 227           # 20-byte records: source channel -> target parameter
EV_PLAYLIST = 233
EV_AUTOMATION_DATA = 234          # points of an automation clip channel
EV_INSERT_ROUTING = 235
EV_INSERT_FLAGS = 236
EV_TRACK_DATA = 238
EV_TRACK_NAME = 239
EV_ARRANGEMENT_NAME = 241

TEXT_IDS_NEW = (231, 239, 241)     # texts outside 192-207
PATTERN_BASE = 0x5000              # playlist item index base of patterns
F32_MINUS_ONE = 0xBF800000         # f32 -1.0 read as u32

# Insert flags (event 236, u32 at 4).
INSERT_POLARITY = 1 << 0
INSERT_SWAP_LR = 1 << 1
INSERT_EFFECTS_ON = 1 << 2
INSERT_ENABLED = 1 << 3

# Mixer parameters (event 225).
MIXER_SLOT_ENABLED = 0
MIXER_SLOT_MIX = 1
MIXER_VOLUME = 192
MIXER_PAN = 193

CHANNEL_SAMPLER = 0
CHANNEL_NATIVE = 2      # generator plugin (native or wrapped)
CHANNEL_LAYER = 3
CHANNEL_AUDIO_CLIP = 4
CHANNEL_AUTOMATION = 5

CHANNEL_TYPE_NAMES = {
    CHANNEL_SAMPLER: "sampler",
    CHANNEL_NATIVE: "generator",
    CHANNEL_LAYER: "layer",
    CHANNEL_AUDIO_CLIP: "audio clip",
    CHANNEL_AUTOMATION: "automation",
}


class FlpError(Exception):
    """File that is not an FLP or whose layout is not understood."""


@dataclass
class Plugin:
    internal_name: str = ""
    display_name: str = ""
    state: bytes = b""
    wrapper_insert: int | None = None
    wrapper_slot: int | None = None
    # Third-party plugin hosted by "Fruity Wrapper".
    vst_name: str = ""
    vst_vendor: str = ""
    vst_path: str = ""
    # Plugins inside a Patcher (best effort).
    inner: list[Plugin] = field(default_factory=list)

    @property
    def label(self) -> str:
        """Name to show to the user."""
        if self.vst_name:
            return self.vst_name
        return self.internal_name or self.display_name


@dataclass
class AutomationPoint:
    beat: float              # position in beats from the start of the clip data
    value: float             # 0..1
    tension: float = 0.0     # -1..1, of the segment that ends at this point
    mode: int = 0            # curve shape of the segment that ends at this point


@dataclass
class AutomationData:
    points: list[AutomationPoint] = field(default_factory=list)
    lfo_on: bool = False
    lfo_amount: float = 0.0  # -1..1

    @property
    def length(self) -> float:
        return self.points[-1].beat if self.points else 0.0


@dataclass
class AutomationLink:
    """An automation clip channel drives a parameter.

    target < 0x2000: channel iid (param 0 volume, 1 pan, 0x8000 + n plugin parameter n);
    0x4000: project (param 0 main volume, 2 master pitch, 5 tempo);
    >= 0x2000: mixer insert and slot (param low byte = id, high byte = type), as in event 225.
    """
    source: int
    param: int
    target: int


@dataclass
class Channel:
    iid: int
    kind: int = CHANNEL_NATIVE
    name: str = ""
    plugin: Plugin | None = None
    sample_path: str = ""
    routed_to: int = 0
    volume: int = 10000          # 0..12800, default 10000
    pan: int = 6400              # 0..12800, centre 6400
    pitch_cents: int = 0
    root_note: int = 60
    enabled: bool = True
    reverse: bool = False
    stretched: bool = False      # time stretch or pitch of the sampler
    children: list[int] = field(default_factory=list)
    automation: AutomationData | None = None

    @property
    def label(self) -> str:
        if self.name:
            return self.name
        if self.plugin and self.plugin.label:
            return self.plugin.label
        return f"Channel {self.iid + 1}"

    @property
    def plays_sample(self) -> bool:
        return self.kind in (CHANNEL_SAMPLER, CHANNEL_AUDIO_CLIP) and bool(self.sample_path)


@dataclass
class Note:
    position: int
    length: int
    key: int
    velocity: int
    release: int
    fine_pitch: int
    flags: int
    channel: int

    @property
    def is_slide(self) -> bool:
        return bool(self.flags & 0x0008)


@dataclass
class Pattern:
    iid: int
    name: str = ""
    notes: list[Note] = field(default_factory=list)


@dataclass
class PlaylistItem:
    position: int            # ticks
    length: int              # ticks
    track: int               # playlist track, 0 = first
    muted: bool
    pattern: int | None      # pattern iid, or None for a channel clip
    channel: int | None      # channel iid for audio and automation clips
    start: float | None      # trim: ticks (pattern) or beats (channel); None = untrimmed
    end: float | None


@dataclass
class TimeMarker:
    position: int
    name: str = ""
    kind: int = 0
    numerator: int = 4
    denominator: int = 4

    @property
    def is_signature(self) -> bool:
        return bool(self.kind & 0x08)


@dataclass
class Arrangement:
    iid: int
    name: str = ""
    items: list[PlaylistItem] = field(default_factory=list)
    markers: list[TimeMarker] = field(default_factory=list)
    track_enabled: list[bool] = field(default_factory=list)
    track_names: dict[int, str] = field(default_factory=dict)
    record_size: int = 0


@dataclass
class Insert:
    index: int               # 0 = master
    name: str = ""
    flags: int = INSERT_ENABLED | INSERT_EFFECTS_ON
    volume: int = 12800      # 12800 = 0 dB
    pan: int = 0             # -6400..6400
    routing: list[bool] = field(default_factory=list)
    route_levels: dict[int, int] = field(default_factory=dict)
    slots: dict[int, Plugin] = field(default_factory=dict)
    slot_enabled: dict[int, bool] = field(default_factory=dict)
    slot_mix: dict[int, int] = field(default_factory=dict)

    @property
    def label(self) -> str:
        if self.index == 0:
            return "Master"
        return self.name or f"Insert {self.index}"

    @property
    def enabled(self) -> bool:
        return bool(self.flags & INSERT_ENABLED)

    @property
    def effects_on(self) -> bool:
        return bool(self.flags & INSERT_EFFECTS_ON)


@dataclass
class Project:
    version: str = ""
    version_tuple: tuple[int, ...] = ()
    ppq: int = 96
    tempo: float = 140.0
    time_signature: tuple[int, int] = (4, 4)
    title: str = ""
    channels: dict[int, Channel] = field(default_factory=dict)
    patterns: dict[int, Pattern] = field(default_factory=dict)
    arrangements: list[Arrangement] = field(default_factory=list)
    current_arrangement: int = 0
    inserts: list[Insert] = field(default_factory=list)
    automation_links: list[AutomationLink] = field(default_factory=list)
    pattern_automation: int = 0          # records of automation inside patterns
    warnings: list[str] = field(default_factory=list)

    def insert(self, index: int) -> Insert | None:
        if 0 <= index < len(self.inserts):
            return self.inserts[index]
        return None

    def arrangement(self, index: int | None = None) -> Arrangement | None:
        if not self.arrangements:
            return None
        if index is None:
            index = self.current_arrangement
        for arr in self.arrangements:
            if arr.iid == index:
                return arr
        if 0 <= index < len(self.arrangements):
            return self.arrangements[index]
        return self.arrangements[0]


def parse_version(text: str) -> tuple[int, ...]:
    parts = []
    for part in text.split("."):
        digits = "".join(c for c in part if c.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def iter_events(data: bytes, version_hint: tuple[int, ...] = ()):
    """Yield (id, payload) for every event of the data chunk.

    The FL version is read on the fly (first event) to size event 172.
    """
    if len(data) < 22 or data[:4] != b"FLhd":
        raise FlpError("not an FL Studio project (FLhd header missing)")
    if data[14:18] != b"FLdt":
        raise FlpError("FLdt chunk missing")
    size = struct.unpack_from("<I", data, 18)[0]
    end = min(len(data), 22 + size)
    i = 22
    version = version_hint
    while i < end:
        eid = data[i]
        i += 1
        if eid < 64:
            n = 1
        elif eid < 128:
            n = 2
        elif eid < 192:
            n = 4
            if eid == EV_EVENT_172 and version >= (25, 2, 3):
                n = 3
        else:
            n = 0
            shift = 0
            while True:
                if i >= end:
                    raise FlpError("truncated event length")
                b = data[i]
                i += 1
                n |= (b & 0x7F) << shift
                shift += 7
                if b < 0x80:
                    break
        payload = data[i:i + n]
        if len(payload) != n:
            raise FlpError("truncated event")
        i += n
        if eid == EV_FL_VERSION:
            version = parse_version(payload.rstrip(b"\0").decode("ascii", "replace"))
        yield eid, payload


def _u(payload: bytes) -> int:
    return int.from_bytes(payload, "little", signed=False)


def _s(payload: bytes) -> int:
    return int.from_bytes(payload, "little", signed=True)


class _Reader:
    """State machine over the event stream."""

    def __init__(self, data: bytes):
        self.data = data
        fmt, n_channels, ppq = struct.unpack_from("<hHH", data, 8)
        self.project = Project(ppq=ppq or 96)
        self.unicode = True
        self.context = "project"
        self.channel: Channel | None = None
        self.pattern_id: int | None = None
        self.arrangement: Arrangement | None = None
        self.marker: TimeMarker | None = None
        self.insert_index = 0
        self.slot_plugin: Plugin | None = None
        self.mixer_params: bytes = b""

    # -- helpers ---------------------------------------------------------
    def text(self, payload: bytes) -> str:
        if self.unicode:
            return payload.decode("utf-16-le", "replace").rstrip("\0")
        return payload.decode("latin-1").rstrip("\0")

    def current_insert(self) -> Insert:
        p = self.project
        while len(p.inserts) <= self.insert_index:
            p.inserts.append(Insert(index=len(p.inserts)))
        return p.inserts[self.insert_index]

    def pattern(self, iid: int) -> Pattern:
        pats = self.project.patterns
        if iid not in pats:
            pats[iid] = Pattern(iid=iid)
        return pats[iid]

    # -- main loop -------------------------------------------------------
    def run(self) -> Project:
        p = self.project
        for eid, v in iter_events(self.data):
            if eid == EV_FL_VERSION:
                p.version = v.rstrip(b"\0").decode("ascii", "replace")
                p.version_tuple = parse_version(p.version)
                self.unicode = p.version_tuple >= (11, 5)
                continue
            if eid == EV_TEMPO:
                p.tempo = _u(v) / 1000.0
                continue
            if eid == EV_TIMESIG_NUM:
                p.time_signature = (_u(v) or 4, p.time_signature[1])
                continue
            if eid == EV_TIMESIG_BEAT:
                p.time_signature = (p.time_signature[0], _u(v) or 4)
                continue
            if eid == 194:  # title
                p.title = self.text(v)
                continue
            if eid == EV_MIXER_PARAMS:
                self.mixer_params = v
                continue
            if eid == EV_AUTOMATION_LINK:
                for off in range(0, len(v) - 11, 20):
                    source, = struct.unpack_from("<H", v, off + 2)
                    param, target = struct.unpack_from("<HH", v, off + 8)
                    p.automation_links.append(AutomationLink(source, param, target))
                continue
            if eid == EV_PATTERN_AUTOMATION:
                p.pattern_automation += len(v) // 12
                continue

            # Section changes.
            if eid == EV_CHANNEL_NEW:
                self.context = "channel"
                iid = _u(v)
                self.channel = p.channels.setdefault(iid, Channel(iid=iid))
                continue
            if eid == EV_PATTERN_NEW:
                self.context = "pattern"
                self.pattern_id = _u(v)
                self.pattern(self.pattern_id)
                continue
            if eid == EV_ARRANGEMENT_NEW:
                self.context = "arrangement"
                self.arrangement = Arrangement(iid=_u(v))
                p.arrangements.append(self.arrangement)
                self.marker = None
                continue
            if eid == EV_ARRANGEMENT_CURRENT:
                p.current_arrangement = _u(v)
                self.context = "mixer"
                continue
            if eid in (EV_INSERT_NAME, EV_INSERT_FLAGS, EV_INSERT_ROUTING, EV_SLOT_INDEX) \
                    and self.context != "mixer":
                self.context = "mixer"

            handler = getattr(self, "on_" + self.context)
            handler(eid, v)

        self.apply_mixer_params()
        # Playlist tracks are stored reversed (500 tracks from FL 12.9.1).
        for arr in p.arrangements:
            n_tracks = len(arr.track_enabled) or 500
            for item in arr.items:
                item.track = n_tracks - 1 - item.track
        return p

    # -- sections ---------------------------------------------------------
    def on_project(self, eid: int, v: bytes) -> None:
        if eid == EV_PATTERN_NOTES and self.pattern_id is not None:
            self.read_notes(v)

    def on_channel(self, eid: int, v: bytes) -> None:
        ch = self.channel
        if ch is None:
            return
        if eid == EV_CHANNEL_TYPE:
            ch.kind = _u(v)
        elif eid == EV_CHANNEL_ENABLED:
            ch.enabled = bool(_u(v))
        elif eid == EV_CHANNEL_ROUTED_TO:
            ch.routed_to = _s(v)
        elif eid == EV_CHANNEL_ROUTED_TO_WORD:
            ch.routed_to = _u(v)
        elif eid == EV_PLUGIN_INTERNAL_NAME:
            if ch.plugin is None:
                ch.plugin = Plugin(internal_name=self.text(v))
        elif eid == EV_PLUGIN_NAME:
            if not ch.name:
                ch.name = self.text(v)
        elif eid == EV_CHANNEL_NAME_OLD:
            if not ch.name:
                ch.name = self.text(v)
        elif eid == EV_PLUGIN_DATA:
            if ch.plugin is not None and not ch.plugin.state:
                ch.plugin.state = v
                decode_plugin_state(ch.plugin)
        elif eid == EV_SAMPLE_PATH:
            ch.sample_path = self.text(v)
        elif eid == EV_CHANNEL_LEVELS and len(v) >= 12:
            ch.pan, ch.volume, ch.pitch_cents = struct.unpack_from("<IIi", v)
        elif eid == EV_CHANNEL_PARAMETERS and len(v) >= 108:
            time_raw, s_pitch, mul = struct.unpack_from("<IiI", v, 96)
            ch.stretched = bool(time_raw or s_pitch or mul)
        elif eid == EV_ROOT_NOTE:
            ch.root_note = _u(v)
        elif eid == EV_CHANNEL_FX_FLAGS:
            ch.reverse = bool(_u(v) & 0x02)
        elif eid == EV_CHANNEL_CHILDREN:
            ch.children.append(_u(v))
        elif eid == EV_AUTOMATION_DATA:
            ch.automation = read_automation(v)

    def on_pattern(self, eid: int, v: bytes) -> None:
        if self.pattern_id is None:
            return
        if eid == EV_PATTERN_NOTES:
            self.read_notes(v)
        elif eid == EV_PATTERN_NAME:
            self.pattern(self.pattern_id).name = self.text(v)

    def read_notes(self, v: bytes) -> None:
        if len(v) % 24:
            self.project.warnings.append(
                f"pattern {self.pattern_id}: notes record of {len(v)} bytes ignored")
            return
        notes = self.pattern(self.pattern_id).notes
        for off in range(0, len(v), 24):
            (pos, flags, chan, length, key, _group, fine, _u1, release,
             _midich, _pan, vel, _mx, _my) = struct.unpack_from("<IHHIHHBBBBBBBB", v, off)
            notes.append(Note(position=pos, length=length, key=key, velocity=vel,
                              release=release, fine_pitch=fine, flags=flags, channel=chan))

    def on_arrangement(self, eid: int, v: bytes) -> None:
        arr = self.arrangement
        if arr is None:
            return
        if eid == EV_ARRANGEMENT_NAME:
            arr.name = self.text(v)
        elif eid == EV_PLAYLIST:
            if v:
                self.read_playlist(arr, v)
        elif eid == EV_TM_POSITION:
            value = _u(v)
            self.marker = TimeMarker(position=value & 0x00FFFFFF, kind=value >> 24)
            arr.markers.append(self.marker)
        elif eid == EV_TM_NUMERATOR and self.marker is not None:
            self.marker.numerator = _u(v)
        elif eid == EV_TM_DENOMINATOR and self.marker is not None:
            self.marker.denominator = _u(v)
        elif eid == EV_TM_NAME and self.marker is not None:
            self.marker.name = self.text(v)
        elif eid == EV_TRACK_DATA:
            arr.track_enabled.append(len(v) < 13 or bool(v[12]))
        elif eid == EV_TRACK_NAME:
            arr.track_names[len(arr.track_enabled) - 1] = self.text(v)

    def read_playlist(self, arr: Arrangement, v: bytes) -> None:
        size = playlist_record_size(v, self.project.version_tuple)
        if size is None:
            raise FlpError(
                f"playlist of {len(v)} bytes: record size not recognised "
                f"(FL {self.project.version}); please report it with the file")
        arr.record_size = size
        for off in range(0, len(v), size):
            pos, base, item, length, rvidx, _group = struct.unpack_from("<IHHIHH", v, off)
            flags = struct.unpack_from("<H", v, off + 18)[0]
            is_pattern = item > base
            start_raw, end_raw = struct.unpack_from("<II", v, off + 24)
            if is_pattern:
                start = _pattern_offset(start_raw)
                end = _pattern_offset(end_raw)
            else:
                start = _channel_offset(start_raw)
                end = _channel_offset(end_raw)
            arr.items.append(PlaylistItem(
                position=pos, length=length, track=rvidx, muted=bool(flags & 0x2000),
                pattern=item - base if is_pattern else None,
                channel=None if is_pattern else item,
                start=start, end=end))

    def on_mixer(self, eid: int, v: bytes) -> None:
        ins = self.current_insert()
        if eid == EV_INSERT_NAME:
            ins.name = self.text(v)
        elif eid == EV_INSERT_FLAGS and len(v) >= 8:
            ins.flags = struct.unpack_from("<I", v, 4)[0]
        elif eid == EV_INSERT_ROUTING:
            ins.routing = [bool(b) for b in v]
        elif eid == EV_PLUGIN_INTERNAL_NAME:
            self.slot_plugin = Plugin(internal_name=self.text(v))
        elif eid == EV_PLUGIN_NAME and self.slot_plugin is not None:
            self.slot_plugin.display_name = self.text(v)
        elif eid == EV_PLUGIN_WRAPPER and self.slot_plugin is not None and len(v) >= 8:
            self.slot_plugin.wrapper_insert, self.slot_plugin.wrapper_slot = \
                struct.unpack_from("<II", v)
        elif eid == EV_PLUGIN_DATA and self.slot_plugin is not None:
            self.slot_plugin.state = v
            decode_plugin_state(self.slot_plugin)
        elif eid == EV_SLOT_INDEX:
            plug = self.slot_plugin
            self.slot_plugin = None
            if plug is not None and plug.internal_name:
                slot = plug.wrapper_slot
                if slot is None or slot > 63:
                    slot = _u(v) & 0xFF
                ins.slots[slot] = plug
        elif eid == EV_INSERT_OUTPUT:
            self.insert_index += 1
            self.slot_plugin = None

    def apply_mixer_params(self) -> None:
        v = self.mixer_params
        p = self.project
        for off in range(0, len(v) - 11, 12):
            pid, ptype, target, msg = struct.unpack_from("<BBHi", v, off + 4)
            if ptype == 0 or target < 0x2000:
                continue
            if target >= 0x7000:
                index = (target - 0x7000) >> 6
            else:
                index = (target >> 6) & 0x7F
            slot = target & 0x3F
            ins = p.insert(index)
            if ins is None:
                continue
            if ptype == 0x20:
                ins.route_levels[pid] = msg
            elif pid == MIXER_SLOT_ENABLED:
                ins.slot_enabled[slot] = bool(msg)
            elif pid == MIXER_SLOT_MIX:
                ins.slot_mix[slot] = msg
            elif pid == MIXER_VOLUME:
                ins.volume = msg
            elif pid == MIXER_PAN:
                ins.pan = msg
            elif 64 <= pid < 192:
                ins.route_levels[pid - 64] = msg


def read_automation(v: bytes) -> AutomationData | None:
    """Points of an automation clip (event 234; FLPKit).

    Header: u32 1, i32 LFO amount (64 = 0), u8, u32 4, u32 version, u32 count;
    points of 24 bytes [f64 delta beats][f64 value][f32 tension][u8 mode][3 bytes]
    (version >= 2) or 16 bytes with f32 (version 1). LFO on: u32 -1 32 bytes
    before the end.
    """
    if len(v) < 21:
        return None
    amount, = struct.unpack_from("<i", v, 4)
    version, count = struct.unpack_from("<II", v, 13)
    wide = version >= 2
    size = 24 if wide else 16
    if 21 + count * size > len(v):
        return None
    data = AutomationData()
    beat = 0.0
    off = 21
    for _ in range(count):
        if wide:
            delta, value, tension = struct.unpack_from("<ddf", v, off)
            mode = v[off + 20]
        else:
            delta, value, tension = struct.unpack_from("<fff", v, off)
            mode = v[off + 12]
        beat += max(0.0, delta)
        data.points.append(AutomationPoint(beat, min(1.0, max(0.0, value)), tension, mode))
        off += size
    tail = v[off:]
    if len(tail) >= 32 and struct.unpack_from("<I", tail, len(tail) - 32)[0] == 0xFFFFFFFF:
        data.lfo_on = True
        data.lfo_amount = max(-1.0, min(1.0, (amount - 64) / 64.0))
    return data


def _pattern_offset(raw: int) -> float | None:
    if raw in (0xFFFFFFFF, F32_MINUS_ONE):
        return None
    return float(raw)


def _channel_offset(raw: int) -> float | None:
    value = struct.unpack("<f", struct.pack("<I", raw))[0]
    if raw == 0xFFFFFFFF or value != value or value < 0:
        return None
    return value


def playlist_record_size(v: bytes, version: tuple[int, ...]) -> int | None:
    """Size of one playlist record, checked against the data.

    FL 11-20.9: 32 bytes; FL 21: 60 (PyFLP); FL 2025: 80; FL 2026: 88 (FLPKit).
    Every record must carry the pattern base 0x5000 at offset 4.
    """
    if version >= (26,):
        order = (88, 80, 60, 32)
    elif version >= (25,):
        order = (80, 88, 60, 32)
    elif version >= (21,):
        order = (60, 80, 32, 88)
    else:
        order = (32, 60, 80, 88)
    for size in order:
        if len(v) % size:
            continue
        if all(struct.unpack_from("<H", v, off + 4)[0] == PATTERN_BASE
               for off in range(0, len(v), size)):
            return size
    return None


def read_records(blob: bytes, start: int = 0) -> list[tuple[int, bytes]]:
    """Records [u32 id][u64 size][data] used by Fruity Wrapper and Patcher."""
    out = []
    i = start
    while i + 12 <= len(blob):
        rid, size = struct.unpack_from("<IQ", blob, i)
        i += 12
        if size > len(blob) - i:
            break
        out.append((rid, blob[i:i + size]))
        i += size
    return out


def _utf8(b: bytes) -> str:
    return b.decode("utf-8", "replace").rstrip("\0")


def _utf16(b: bytes) -> str:
    return b.decode("utf-16-le", "replace").rstrip("\0")


def decode_plugin_state(plugin: Plugin) -> None:
    """Fill what can be read from the state of the plugin (best effort)."""
    state = plugin.state
    name = plugin.internal_name.lower()
    try:
        if name == "fruity wrapper":
            for rid, data in read_records(state, 4):
                if rid == 54:
                    plugin.vst_name = _utf8(data)
                elif rid == 55:
                    plugin.vst_path = _utf8(data)
                elif rid == 56:
                    plugin.vst_vendor = _utf8(data)
            if not plugin.vst_name and plugin.vst_path:
                base = plugin.vst_path.replace("\\", "/").rsplit("/", 1)[-1]
                plugin.vst_name = base.rsplit(".", 1)[0]
        elif name == "patcher":
            plugin.inner = decode_patcher(state)
    except (struct.error, ValueError):
        pass


def decode_patcher(state: bytes) -> list[Plugin]:
    """Plugins inside a Patcher (FLPKit, FL 2025/2026 layout; best effort)."""
    inner = []
    for rid, data in read_records(state, 4):
        if rid != 0:
            continue
        sub = dict()
        for sid, sdata in read_records(data):
            sub.setdefault(sid, sdata)
        if 5000 not in sub:
            continue
        names = [_utf16(sub[k]) for k in (5004, 5008, 5010) if k in sub]
        names = [n for n in names if n]
        if not names:
            continue
        plug = Plugin(internal_name=names[0], display_name=names[-1],
                      state=sub.get(5005, b""))
        if plug.state:
            decode_plugin_state(plug)
        inner.append(plug)
    return inner


def read_flp(path) -> Project:
    with open(path, "rb") as fh:
        data = fh.read()
    return _Reader(data).run()
