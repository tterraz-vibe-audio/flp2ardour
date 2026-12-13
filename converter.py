"""FL Studio project -> plan of an Ardour session.

Mapping (see LISEZMOI.md):
- channel rack channel used in the playlist -> one Ardour track;
  generators (native or VST) -> MIDI track, notes of the pattern clips;
  sampler and audio clip channels -> audio track, audio clips and one audio
  region per note (sample transposed to the note, like FL's sampler);
- mixer insert carrying signal -> audio bus, effects -> open-source equivalents,
  routing kept (direct output at 0 dB, aux send otherwise);
- master insert -> Ardour master; tempo, time signatures, markers.
Nothing here touches Ardour: see session_builder.py.
"""

from __future__ import annotations

import math
import os
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath

from ardour_lua import PLUGIN_TYPE_NAMES, ArdourPlugin
from audio_tools import source_channels
from automation import ClipUse, TempoMap, approximated_segments, assemble, cut_overlaps
from flp_reader import (CHANNEL_AUTOMATION, CHANNEL_LAYER, CHANNEL_TYPE_NAMES, Arrangement,
                        AutomationLink, Channel, Insert, PlaylistItem, Plugin, Project)
from plugin_map import Choice
from vst_state import fl_vst3_blocks
from plugin_search import (choose_effect, current_platform, find_by_name, find_on_disk,
                           install_hint, unseen_installs)

BEAT_TICKS = 1920                 # Ardour beat ticks per quarter note
FADER_EXPONENT = math.log(1.90) / math.log(1.25)   # FL fader: 125 % = +5.6 dB
VST3 = 7
VST_TYPES = {3, 4, 5, 7}          # Windows VST, Linux VST, Mac VST, VST3: FL's parameter numbers
NATIVE_GENERATORS_NOTE = ("synthe natif de FL : pas d'equivalent, la piste MIDI garde les notes "
                          "(exporter le stem depuis FL pour le son)")


def fl_gain(value: int, unity: int) -> float:
    """FL volume (fader, route level, channel volume) -> linear gain.

    Approximation fitted on two points of the FL fader: unity -> 0 dB,
    1.25 x unity -> +5.6 dB.
    """
    if value <= 0:
        return 0.0
    return (value / unity) ** FADER_EXPONENT


# -- report --------------------------------------------------------------------

@dataclass
class Report:
    missing: list[str] = field(default_factory=list)    # plugins to install
    unseen: list[str] = field(default_factory=list)     # installed, not seen by Ardour
    lost: list[str] = field(default_factory=list)       # not converted
    notes: list[str] = field(default_factory=list)      # information
    warnings: list[str] = field(default_factory=list)

    def text(self) -> str:
        parts = []
        for title, lines in (("GREFFONS PRESENTS MAIS NON VUS PAR ARDOUR", self.unseen),
                             ("GREFFONS LIBRES A INSTALLER", self.missing),
                             ("NON CONVERTI", self.lost),
                             ("AVERTISSEMENTS", self.warnings),
                             ("INFORMATIONS", self.notes)):
            if lines:
                parts.append(title)
                parts += ["  - " + ln for ln in dict.fromkeys(lines)]
        return "\n".join(parts)


# -- plan ------------------------------------------------------------------------

@dataclass(frozen=True)
class SourceKey:
    path: str
    reverse: bool
    speed: float
    channels: int


@dataclass
class AudioRegionPlan:
    name: str
    source: SourceKey
    position: float              # seconds
    start: float = 0.0           # seconds into the source
    length: float | None = None  # seconds; None = to the end of the source
    muted: bool = False
    opaque: bool = True
    gain: float = 1.0


@dataclass
class MidiRegionPlan:
    name: str
    position: int                # beat ticks (1920 per quarter)
    length: int
    notes: list[tuple[int, int, int, int, int]]   # start, duration, key, velocity, release
    muted: bool = False


@dataclass
class TrackPlan:
    key: str
    name: str
    kind: str                    # "audio" or "midi"
    channels: int = 2
    instrument: ArdourPlugin | None = None
    gain: float = 1.0
    pan: float = 0.0             # -1 left .. +1 right
    mute: bool = False
    output: int = 0              # FL insert index
    instrument_vst: bool = False # same VST as in FL: parameter numbers kept
    instrument_state: dict[int, bytes] | None = None   # FL's VST3 state (vst_state)
    audio_regions: list[AudioRegionPlan] = field(default_factory=list)
    midi_regions: list[MidiRegionPlan] = field(default_factory=list)
    comment: str = ""


@dataclass
class PluginPlan:
    type: int
    name: str
    uid: str
    active: bool
    fl_label: str
    slot: int = 0                # FL mixer slot
    same_vst: bool = False       # same VST as in FL: parameter numbers kept
    state: dict[int, bytes] | None = None   # FL's VST3 state (vst_state)


@dataclass
class BusPlan:
    insert: int
    name: str
    gain: float = 1.0
    pan: float = 0.0
    mute: bool = False
    plugins: list[PluginPlan] = field(default_factory=list)
    routes: list[tuple[int, float]] = field(default_factory=list)   # (insert, gain)
    automated_sends: set[int] = field(default_factory=set)          # routes made as aux sends


@dataclass
class AutomationLane:
    """Automation of one Ardour control.

    control: gain, pan, trim (route), send (aux send to bus `dest`), plugin
    (parameter `param` of the instrument, slot None, or of the plugin of FL slot `slot`).
    Values: gain factor, azimuth 0..1, or 0..1 of the plugin parameter range.
    """
    owner: str                   # route key (chN, busN)
    control: str
    label: str
    points: list[tuple[float, float]] = field(default_factory=list)   # (seconds, value)
    dest: int = 0
    slot: int | None = None
    param: int = 0


@dataclass
class Plan:
    tempo: float
    meters: list[tuple[int, int, int]]          # (beat ticks, divisions, note value)
    markers: list[tuple[float, str]]            # (seconds, name)
    tracks: list[TrackPlan]
    buses: dict[int, BusPlan]                   # insert index -> bus; 0 = master
    report: Report
    end: float = 0.0                            # seconds
    tempos: list[tuple[int, float]] = field(default_factory=list)   # (beat, bpm)
    lanes: list[AutomationLane] = field(default_factory=list)


# -- samples -----------------------------------------------------------------------

class SampleResolver:
    """Finds the samples named in the FLP on this computer.

    FL stores Windows paths, often with variables (%FLStudioFactoryData%...).
    Tried in order: the path itself, the variables given by the user, then a
    search by file name in the project folder and the given folders.
    """

    def __init__(self, project_dir: Path, search_dirs: list[Path], fl_vars: dict[str, Path]):
        self.roots = [project_dir] + [d for d in search_dirs if d.is_dir()]
        self.fl_vars = {k.lower(): v for k, v in fl_vars.items()}
        self._index: dict[str, list[Path]] | None = None

    def _build_index(self) -> dict[str, list[Path]]:
        index: dict[str, list[Path]] = defaultdict(list)
        for root in self.roots:
            for folder, _dirs, files in os.walk(root):
                for f in files:
                    index[f.lower()].append(Path(folder) / f)
        return index

    def resolve(self, fl_path: str) -> Path | None:
        if not fl_path:
            return None
        direct = Path(fl_path)
        if direct.is_file():
            return direct
        parts = PureWindowsPath(fl_path).parts
        if parts and parts[0].startswith("%") and parts[0].endswith("%"):
            base = self.fl_vars.get(parts[0].strip("%").lower())
            if base is not None:
                cand = base.joinpath(*parts[1:])
                if cand.is_file():
                    return cand
        if self._index is None:
            self._index = self._build_index()
        hits = self._index.get(parts[-1].lower() if parts else "", [])
        if not hits:
            return None
        wanted = [p.lower() for p in parts]

        def score(hit: Path) -> int:
            got = [p.lower() for p in hit.parts]
            n = 0
            while n < min(len(got), len(wanted)) and got[-1 - n] == wanted[-1 - n]:
                n += 1
            return n
        return max(hits, key=score)


# -- conversion ------------------------------------------------------------------------

@dataclass
class Options:
    arrangement: int | None = None
    search_dirs: list[Path] = field(default_factory=list)
    fl_vars: dict[str, Path] = field(default_factory=dict)
    platform: str = field(default_factory=current_platform)
    plugin_dirs: list[Path] = field(default_factory=list)     # --plugin-path
    search_home: bool = True          # look for unseen plugins in the home folder


def unique_names(names: list[str], reserved: set[str], suffixes: list[str] | None = None) \
        -> list[str]:
    """Names made unique (Ardour needs it); suffixes[i] is tried first for names[i]."""
    used = {n.lower() for n in reserved}
    out = []
    for i, name in enumerate(names):
        base = re.sub(r"[\x00-\x1f:]", " ", name).strip() or "Track"
        cand = base
        suffix = suffixes[i] if suffixes else ""
        if cand.lower() in used and suffix:
            base = cand = f"{base} {suffix}"
        k = 2
        while cand.lower() in used:
            cand = f"{base} {k}"
            k += 1
        used.add(cand.lower())
        out.append(cand)
    return out


class Converter:
    def __init__(self, project: Project, plugins: list[ArdourPlugin], options: Options,
                 project_dir: Path, plugin_files: list[str] | None = None):
        self.p = project
        self.plugins = plugins
        self.opt = options
        self.report = Report()
        self.plugin_files = plugin_files or []
        self.resolver = SampleResolver(project_dir, options.search_dirs, options.fl_vars)
        self.tracks: dict[int, TrackPlan] = {}      # channel iid -> track
        self.sample_paths: dict[int, Path | None] = {}
        self.placeholder_noted = False
        self.absent_vst: dict[str, list[str]] = defaultdict(list)   # VST name -> uses
        self.tempo_map = TempoMap.constant(project.ppq, project.tempo)
        self.auto_targets: dict[tuple, list[AutomationLink]] = {}
        self.auto_lost: dict[str, list[str]] = defaultdict(list)
        self.folded: dict[int, float] = {}          # insert -> fader gain (level to master folded)
        self.folded_level: dict[int, float] = {}    # insert -> level to master folded into it

    # -- time -------------------------------------------------------------------------
    def seconds(self, ticks: float) -> float:
        return self.tempo_map.seconds(ticks)

    def bpm_at(self, ticks: float) -> float:
        a = self.tempo_map.seconds(ticks)
        b = self.tempo_map.seconds(ticks + self.p.ppq / 16)
        return 60.0 / ((b - a) * 16) if b > a else self.p.tempo

    def beat_ticks(self, ticks: float) -> int:
        return round(ticks * BEAT_TICKS / self.p.ppq)

    # -- channels ------------------------------------------------------------------
    def sample_of(self, ch: Channel) -> Path | None:
        if ch.iid not in self.sample_paths:
            path = self.resolver.resolve(ch.sample_path)
            if path is None and ch.sample_path:
                self.report.warnings.append(
                    f"sample introuvable pour '{ch.label}' : {ch.sample_path} "
                    "(piste creee vide ; donner son dossier avec --samples, ou exporter "
                    "le projet en zip depuis FL)")
            self.sample_paths[ch.iid] = path
        return self.sample_paths[ch.iid]

    def track_for(self, ch: Channel) -> TrackPlan | None:
        if ch.iid in self.tracks:
            return self.tracks[ch.iid]
        if ch.plays_sample:
            track = TrackPlan(key=f"ch{ch.iid}", name=ch.label, kind="audio")
            if self.sample_of(ch) is None:
                track.channels = 2       # empty track: keeps the name and the routing
                track.comment = f"FL : sample introuvable {ch.sample_path}"
            else:
                track.channels = source_channels(self.sample_of(ch), self.ffmpeg)
        elif ch.kind in (CHANNEL_AUTOMATION,):
            return None
        elif ch.kind in (0, 4) and not ch.sample_path:
            self.report.warnings.append(f"canal '{ch.label}' sans sample : ignore")
            return None
        else:
            track = TrackPlan(key=f"ch{ch.iid}", name=ch.label, kind="midi")
            self.choose_instrument(ch, track)
            if track.instrument is None:
                track.instrument = self.placeholder_synth()
        if ch.stretched and ch.plays_sample:
            self.report.lost.append(f"'{ch.label}' : etirement ou hauteur du sample (FL) non repris")
        track.gain = fl_gain(ch.volume, 10000)
        track.pan = max(-1.0, min(1.0, (ch.pan - 6400) / 6400.0))
        track.mute = not ch.enabled
        track.output = ch.routed_to if self.p.insert(ch.routed_to) is not None else 0
        self.tracks[ch.iid] = track
        return track

    def choose_instrument(self, ch: Channel, track: TrackPlan) -> None:
        plug = ch.plugin
        if plug is None or not plug.internal_name:
            return
        if plug.internal_name.lower() == "fruity wrapper":
            name = plug.vst_name or plug.display_name
            found = find_by_name(name, self.plugins, instrument=True)
            if found is not None:
                track.instrument = found
                track.instrument_vst = found.type in VST_TYPES
                track.instrument_state = self.vst_state(plug, found)
                how = "reglages repris" if track.instrument_state else self.no_state_reason(plug, found)
                self.report.notes.append(f"'{ch.label}' : {name} trouve ({found.type_name}), {how}")
            else:
                vendor = f" ({plug.vst_vendor})" if plug.vst_vendor else ""
                self.report.lost.append(
                    f"instrument '{ch.label}' : {name}{vendor} non vu par Ardour ; "
                    "la piste MIDI garde les notes")
                self.absent_vst[name].append(f"instrument '{ch.label}'")
            track.comment = f"FL : {name}"
            return
        if plug.internal_name.lower() == "midi out":
            track.comment = "FL : MIDI Out"
            return
        track.comment = f"FL : {plug.internal_name}"
        self.report.lost.append(f"instrument '{ch.label}' ({plug.internal_name}) : "
                                + NATIVE_GENERATORS_NOTE)

    def placeholder_synth(self) -> ArdourPlugin | None:
        """ACE Reasonable Synth (shipped with Ardour): keeps an audio output, so the
        routing to the bus is kept until the user picks an instrument."""
        for plug in self.plugins:
            if plug.uid == "https://community.ardour.org/node/7596" or \
                    plug.name == "ACE Reasonable Synth":
                if not self.placeholder_noted:
                    self.report.notes.append(
                        "pistes MIDI sans instrument : ACE Reasonable Synth mis en attendant "
                        "(garde la sortie audio et le routage vers le bus)")
                    self.placeholder_noted = True
                return plug
        return None

    def expand_layer(self, iid: int, depth: int = 0) -> list[int]:
        ch = self.p.channels.get(iid)
        if ch is None or depth > 8:
            return []
        if ch.kind == CHANNEL_LAYER:
            out = []
            for child in ch.children:
                if child != iid:
                    out += self.expand_layer(child, depth + 1)
            return out
        return [iid]

    # -- playlist -------------------------------------------------------------------
    def arrangement(self) -> Arrangement | None:
        arr = self.p.arrangement(self.opt.arrangement)
        if arr is None:
            self.report.warnings.append("aucun arrangement dans le projet")
        return arr

    @staticmethod
    def track_on(arr: Arrangement, item: PlaylistItem) -> bool:
        if 0 <= item.track < len(arr.track_enabled):
            return arr.track_enabled[item.track]
        return True

    def pattern_clips(self, arr: Arrangement):
        """(clip, effective length, muted) following FL's playback rules."""
        playing = defaultdict(list)
        out = []
        for item in arr.items:
            if item.pattern is None:
                continue
            if item.muted or not self.track_on(arr, item):
                out.append((item, item.length, True))
            else:
                playing[item.pattern].append(item)
        for clips in playing.values():
            by_pos = {}
            for clip in clips:            # same position: the last one plays
                by_pos[clip.position] = clip
            ordered = sorted(by_pos.values(), key=lambda c: c.position)
            for k, clip in enumerate(ordered):
                length = clip.length
                if k + 1 < len(ordered):  # one pattern plays once at a time
                    length = min(length, ordered[k + 1].position - clip.position)
                out.append((clip, length, False))
        out.sort(key=lambda x: (x[0].position, x[2]))
        return out

    def clip_notes(self, pattern_id: int, start: int, length: int):
        """Notes of a clip window, per channel: (rel. position, length, note)."""
        pat = self.p.patterns.get(pattern_id)
        per_channel = defaultdict(list)
        if pat is None:
            return per_channel
        step = max(1, self.p.ppq // 4)
        for note in pat.notes:
            if note.is_slide:
                continue
            n_len = note.length or step
            if note.position < start:
                if note.position + n_len <= start:
                    continue
                rel, dur = 0, note.position + n_len - start
            elif note.position >= start + length:
                continue
            else:
                rel, dur = note.position - start, n_len
            dur = min(dur, length - rel)
            if dur <= 0:
                continue
            for target in self.expand_layer(note.channel):
                per_channel[target].append((rel, dur, note))
        return per_channel

    # -- build ----------------------------------------------------------------------
    def build(self, ffmpeg: str | None) -> Plan:
        self.ffmpeg = ffmpeg
        p = self.p
        rep = self.report
        rep.notes.append(f"FL Studio {p.version}, {p.ppq} ticks par noire, tempo {p.tempo:g}")
        if not (21,) <= p.version_tuple < (22,):
            rep.warnings.append(f"projet FL {p.version} : le convertisseur vise FL 21, "
                                "la lecture des autres versions est moins sure")
        rep.warnings += [f"lecture : {w}" for w in p.warnings]
        arr = self.arrangement()
        markers = []
        meters = [(0, p.time_signature[0], p.time_signature[1])]
        end = 0.0
        if arr is not None:
            self.classify_automation(arr)
            self.build_tempo_map(arr)
            if len(p.arrangements) > 1:
                rep.notes.append(f"arrangement converti : '{arr.name}' ({len(p.arrangements)} "
                                 "dans le projet, choisir avec --arrangement N)")
            end = self.convert_playlist(arr)
            for m in arr.markers:
                if m.is_signature and m.numerator and m.denominator:
                    meters.append((self.beat_ticks(m.position), m.numerator, m.denominator))
                elif m.kind == 0 or m.name:
                    markers.append((self.seconds(m.position), m.name or "marqueur"))
        meters = sorted({t: (t, n, d) for t, n, d in meters}.values())
        in_playlist = set()
        if arr is not None:
            in_playlist = {it.channel for it in arr.items if it.channel is not None}
            for it in arr.items:
                if it.pattern is not None and it.pattern in p.patterns:
                    in_playlist |= {n.channel for n in p.patterns[it.pattern].notes}
        unused = [ch.label for ch in p.channels.values()
                  if ch.iid not in in_playlist and ch.iid not in self.tracks
                  and ch.kind not in (CHANNEL_AUTOMATION, CHANNEL_LAYER)]
        if unused:
            rep.notes.append("canaux sans clip dans l'arrangement (non crees) : " + ", ".join(unused))
        buses = self.convert_mixer()
        lanes = self.convert_automation(arr, buses) if arr is not None else []
        self.look_for_unseen()
        tracks = list(self.tracks.values())
        bus_names = [b.name for k, b in sorted(buses.items()) if k]
        names = unique_names([t.name for t in tracks] + bus_names,
                             {"Master", "Monitor", "Click", "Auditioner", "LTC"},
                             [""] * len(tracks) + ["(bus)"] * len(bus_names))
        for t, n in zip(tracks, names):
            t.name = n
        for (k, b), n in zip([kv for kv in sorted(buses.items()) if kv[0]], names[len(tracks):]):
            b.name = n
        return Plan(tempo=p.tempo, meters=meters, markers=markers, tracks=tracks, buses=buses,
                    report=rep, end=end, tempos=self.tempo_map.changes(), lanes=lanes)

    def convert_playlist(self, arr: Arrangement) -> float:
        rep = self.report
        end = 0.0
        for clip, length, muted in self.pattern_clips(arr):
            start = int(clip.start) if clip.start is not None else 0
            pat = self.p.patterns.get(clip.pattern)
            pname = (pat.name if pat and pat.name else f"Pattern {clip.pattern}")
            for iid, notes in self.clip_notes(clip.pattern, start, length).items():
                ch = self.p.channels.get(iid)
                if ch is None:
                    continue
                track = self.track_for(ch)
                if track is None:
                    continue
                if track.kind == "midi":
                    self.add_midi_region(track, pname, clip.position, length, notes, muted)
                else:
                    self.add_sampler_hits(track, ch, clip.position, notes, muted)
            end = max(end, self.seconds(clip.position + length))
        for item in arr.items:
            if item.channel is None:
                continue
            ch = self.p.channels.get(item.channel)
            if ch is None:
                continue
            if ch.kind == CHANNEL_AUTOMATION:
                continue
            track = self.track_for(ch)
            if track is None or track.kind != "audio" or self.sample_of(ch) is None:
                continue
            muted = item.muted or not self.track_on(arr, item)
            # Offset into the sample: beats at the tempo of the clip start.
            start = item.start * 60.0 / self.bpm_at(item.position) if item.start is not None else 0.0
            track.audio_regions.append(AudioRegionPlan(
                name=ch.label, source=self.source_key(ch, track, 1.0),
                position=self.seconds(item.position), start=start,
                length=self.seconds(item.position + item.length) - self.seconds(item.position),
                muted=muted))
            end = max(end, self.seconds(item.position + item.length))
        return end

    def add_midi_region(self, track, name, position, length, notes, muted) -> None:
        events = []
        fine = 0
        for rel, dur, note in notes:
            events.append((self.beat_ticks(rel), max(1, self.beat_ticks(dur)), note.key,
                           min(127, note.velocity), min(127, note.release)))
            if note.fine_pitch not in (0, 120):
                fine += 1
        if fine:
            self.report.lost.append(f"'{track.name}' : accord fin de {fine} note(s) non repris")
        track.midi_regions.append(MidiRegionPlan(
            name=name, position=self.beat_ticks(position), length=max(1, self.beat_ticks(length)),
            notes=events, muted=muted))

    def source_key(self, ch: Channel, track: TrackPlan, speed: float) -> SourceKey:
        return SourceKey(str(self.sample_of(ch)), ch.reverse, round(speed, 9), track.channels)

    def add_sampler_hits(self, track, ch, position, notes, muted) -> None:
        if self.sample_of(ch) is None:
            return
        for rel, _dur, note in notes:
            cents = (note.key - ch.root_note) * 100 + ch.pitch_cents
            if note.fine_pitch not in (0, 120):
                cents += (note.fine_pitch - 120) * 10
            speed = 2.0 ** (cents / 1200.0)
            track.audio_regions.append(AudioRegionPlan(
                name=ch.label, source=self.source_key(ch, track, speed),
                position=self.seconds(position + rel), muted=muted, opaque=False,
                gain=min(2.0, note.velocity / 100.0)))

    # -- mixer ------------------------------------------------------------------------
    def used_inserts(self) -> set[int]:
        todo = [t.output for t in self.tracks.values()]
        seen = {0}
        while todo:
            idx = todo.pop()
            if idx in seen:
                continue
            seen.add(idx)
            ins = self.p.insert(idx)
            if ins is not None:
                todo += [t for t, _g in self.routes_of(ins)]
        return seen

    def routes_of(self, ins: Insert) -> list[tuple[int, float]]:
        if ins.index == 0:
            return []
        out = []
        for target, on in enumerate(ins.routing):
            if not on or target == ins.index or self.p.insert(target) is None:
                continue
            level = ins.route_levels.get(target, 12800)
            if level > 0 or ("send", ins.index, target) in self.auto_targets:
                out.append((target, fl_gain(level, 12800)))
        return out

    def convert_mixer(self) -> dict[int, BusPlan]:
        buses = {}
        used = self.used_inserts()
        for ins in self.p.inserts:
            if ins.index not in used:
                if ins.slots and ins.index < len(self.p.inserts) - 1:
                    self.report.notes.append(f"insert '{ins.label}' sans signal : ignore")
                continue
            bus = BusPlan(insert=ins.index, name=ins.label, gain=fl_gain(ins.volume, 12800),
                          pan=max(-1.0, min(1.0, ins.pan / 6400.0)), mute=not ins.enabled,
                          routes=self.routes_of(ins))
            bus.automated_sends = {t for t, _g in bus.routes
                                   if ("send", ins.index, t) in self.auto_targets}
            if ins.index:
                self.fold_master_level(ins, bus)
            for slot in sorted(ins.slots):
                self.convert_slot(ins, slot, bus)
            if ins.flags & 1:
                self.report.lost.append(f"insert '{ins.label}' : inversion de polarite non reprise")
            if ins.flags & 2:
                self.report.lost.append(f"insert '{ins.label}' : inversion gauche/droite non reprise")
            if ins.index and not bus.routes:
                self.report.notes.append(f"insert '{ins.label}' : aucune sortie, comme dans FL")
            buses[ins.index] = bus
        if 0 not in buses:
            buses[0] = BusPlan(insert=0, name="Master")
        return buses

    def fold_master_level(self, ins: Insert, bus: BusPlan) -> None:
        """Ardour has no aux send to the master: the level of the route to the master
        goes into the bus fader when the master is the only output."""
        levels = [g for t, g in bus.routes if t == 0]
        if not levels:
            return
        automated = 0 in bus.automated_sends
        bus.automated_sends.discard(0)
        if len(bus.routes) == 1:
            self.folded[ins.index] = bus.gain
            self.folded_level[ins.index] = levels[0]
            bus.gain *= levels[0]
        elif abs(levels[0] - 1.0) > 1e-3 or automated:
            self.report.lost.append(f"insert '{ins.label}' : niveau d'envoi vers Master non "
                                    "repris (plusieurs sorties ; pas d'envoi vers le master "
                                    "dans Ardour)")
        bus.routes = [(t, 1.0 if t == 0 else g) for t, g in bus.routes]

    def convert_slot(self, ins: Insert, slot: int, bus: BusPlan) -> None:
        plug = ins.slots[slot]
        where = f"insert '{ins.label}', emplacement {slot + 1}"
        choice: Choice = choose_effect(plug, self.plugins)
        rep = self.report
        if choice.ignored:
            rep.notes.append(f"{where} : {choice.fl_name} ignore ({choice.ignored})")
            return
        if choice.used is None:
            if choice.role is None:
                vendor = f" ({plug.vst_vendor})" if plug.vst_vendor else ""
                rep.lost.append(f"{where} : {choice.fl_name}{vendor} non vu par Ardour, "
                                "sans equivalent connu")
                if plug.vst_name:
                    self.absent_vst[plug.vst_name].append(where)
            else:
                rep.lost.append(f"{where} : {choice.fl_name} ({choice.role.description}) "
                                "non remplace, aucun equivalent installe")
                self.missing(choice)
            return
        active = ins.effects_on and ins.slot_enabled.get(slot, True)
        t, name, uid = choice.used_entry
        same = (plug.internal_name.lower() == "fruity wrapper" and choice.role is None
                and t in VST_TYPES)
        state = None
        if same:
            found = next((p for p in self.plugins if p.type == t and p.uid == uid), None)
            state = self.vst_state(plug, found) if found is not None else None
        bus.plugins.append(PluginPlan(type=t, name=name, uid=uid, active=active,
                                      fl_label=choice.fl_name, slot=slot, same_vst=same,
                                      state=state))
        if choice.missing:
            self.missing(choice, used=name)
        elif same:
            how = "reglages repris" if state else self.no_state_reason(plug, found)
            rep.notes.append(f"{where} : {choice.fl_name} ({PLUGIN_TYPE_NAMES.get(t, t)}), {how}")
        else:
            rep.notes.append(f"{where} : {choice.fl_name} -> {name}")
        mix = ins.slot_mix.get(slot, 12800)
        if mix < 12800:
            rep.lost.append(f"{where} : dosage sec/traite {100 * mix / 12800:.0f} % non repris")
        if choice.role is not None and choice.role.note:
            rep.notes.append(f"{where} : {choice.role.note}")
        if plug.inner:
            inner = ", ".join(p.label for p in plug.inner)
            rep.lost.append(f"{where} : contenu du Patcher a refaire dans {name} : {inner}")

    # -- automation ---------------------------------------------------------------------
    def classify_link(self, link: AutomationLink) -> tuple | str:
        """Target key of a link, or the reason why it is not converted.

        Keys: ("tempo",), ("trim", 0), (control, "chN"|"busN") with control gain or pan,
        ("send", src, dst), ("plugin", "chN", None, n), ("plugin", "busN", slot, n).
        """
        p = self.p
        t, param = link.target, link.param
        if t == 0x4000:
            return {5: ("tempo",), 0: ("trim", 0)}.get(param, {2: "hauteur generale"}.get(
                param, f"parametre {param} du projet"))
        if t < 0x2000:
            ch = p.channels.get(t)
            if ch is None:
                return f"canal {t} absent"
            if ch.kind == CHANNEL_AUTOMATION:
                return f"clip d'automation imbrique ('{ch.label}')"
            what = {0: "gain", 1: "pan"}.get(param)
            if ch.kind == CHANNEL_LAYER:
                return f"{'volume' if param == 0 else 'parametre'} du Layer '{ch.label}'"
            if what:
                return (what, f"ch{t}")
            if param >= 0x8000:
                return ("plugin", f"ch{t}", None, param & 0x7FFF)
            return {2: "modulation X", 3: "modulation Y", 4: "hauteur"}.get(
                param, f"parametre {param:#x}") + f" du canal '{ch.label}'"
        index = ((t - 0x7000) >> 6) if t >= 0x7000 else (t >> 6) & 0x7F
        slot = t & 0x3F
        ins = p.insert(index)
        if ins is None:
            return f"insert {index} absent"
        pid, ptype = param & 0xFF, param >> 8
        if ptype >= 0x80:
            return ("plugin", f"bus{index}", slot, param & 0x7FFF)
        if ptype == 0x20:
            return ("send", index, pid)
        if pid == 192:
            return ("gain", f"bus{index}")
        if pid == 193:
            return ("pan", f"bus{index}")
        if 64 <= pid < 192:
            return ("send", index, pid - 64)
        what = {0: "activation", 1: "dosage sec/traite"}.get(pid, f"parametre {pid}")
        return f"{what} de l'emplacement {slot + 1} de l'insert '{ins.label}'"

    def classify_automation(self, arr: Arrangement) -> None:
        """Group the automation links by target (before the mixer: sends to keep)."""
        used = {it.channel for it in arr.items if it.channel is not None and not it.muted
                and self.track_on(arr, it)}
        linked = set()
        for link in self.p.automation_links:
            src = self.p.channels.get(link.source)
            if src is None or src.kind != CHANNEL_AUTOMATION or src.automation is None:
                continue      # internal controllers (Peak Controller...): not clips
            linked.add(link.source)
            if link.source not in used:
                continue
            key = self.classify_link(link)
            if isinstance(key, str):
                self.auto_lost[key].append(src.label)
            else:
                self.auto_targets.setdefault(key, []).append(link)
        for iid in used:
            ch = self.p.channels.get(iid)
            if ch is not None and ch.kind == CHANNEL_AUTOMATION and iid not in linked:
                self.auto_lost["clip sans cible"].append(ch.label)
        if self.p.pattern_automation:
            self.report.lost.append(f"automation enregistree dans les patterns "
                                    f"({self.p.pattern_automation} valeurs) : non convertie")

    def clip_uses(self, arr: Arrangement, links: list[AutomationLink], to_out) -> list[ClipUse]:
        clips = []
        for link in links:
            src = self.p.channels[link.source]
            lo, hi = src.pan, src.volume                   # range of the clip (levels)
            for it in arr.items:
                if it.channel != link.source or it.muted or not self.track_on(arr, it):
                    continue
                clips.append(ClipUse(
                    position=it.position, length=it.length,
                    start=it.start if it.start is not None else 0.0, data=src.automation,
                    to_out=(lambda v, lo=lo, hi=hi: to_out((lo + v * (hi - lo)) / 12800.0))))
        clips.sort(key=lambda c: c.position)
        return cut_overlaps(clips)

    def build_tempo_map(self, arr: Arrangement) -> None:
        links = self.auto_targets.get(("tempo",))
        if not links:
            return
        ppq = self.p.ppq
        clips = self.clip_uses(arr, links, lambda out: 10.0 + 512.0 * out)
        pts = assemble(clips, ppq, dense=True)
        if not pts:
            return
        before = pts[0][1] if pts[0][0] <= 0 else self.p.tempo
        times = [t for t, _v in pts]
        import bisect

        def bpm_at(tick: float) -> float:
            if tick < times[0]:
                return before
            k = bisect.bisect_right(times, tick) - 1
            if k + 1 >= len(pts):
                return pts[-1][1]
            (t0, v0), (t1, v1) = pts[k], pts[k + 1]
            return v0 + (v1 - v0) * (tick - t0) / (t1 - t0) if t1 > t0 else v1
        end = max((it.position + it.length for it in arr.items), default=0)
        self.tempo_map = TempoMap.from_curve(ppq, bpm_at, math.ceil(end / ppq) + 1)
        tempos = self.tempo_map.changes()
        self.report.notes.append(
            f"tempo automatise : {len(tempos)} changement(s) de tempo, de "
            f"{min(b for _k, b in tempos):.1f} a {max(b for _k, b in tempos):.1f} BPM "
            "(un tempo par temps)")
        self.note_clip_details(links)

    def note_clip_details(self, links: list[AutomationLink]) -> None:
        for link in links:
            src = self.p.channels[link.source]
            data = src.automation
            if data.lfo_on and data.lfo_amount:
                self.auto_lost["LFO du clip"].append(src.label)
            n = approximated_segments(data)
            if n:
                self.report.notes.append(f"clip d'automation '{src.label}' : {n} segment(s) "
                                         "a forme speciale (marches, pulsation...) approches")

    def convert_automation(self, arr: Arrangement, buses: dict[int, BusPlan]) -> list[AutomationLane]:
        lanes = []
        tracks = {t.key: t for t in self.tracks.values()}
        maps = {
            ("gain", "ch"): (lambda out: fl_gain(out * 12800, 10000), True),
            ("gain", "bus"): (lambda out: fl_gain(out * 16000, 12800), True),
            ("pan", "ch"): (lambda out: out, False),
            ("pan", "bus"): (lambda out: out, False),
        }
        for key, links in self.auto_targets.items():
            labels = [self.p.channels[ln.source].label for ln in links]
            kind = key[0]
            if kind == "tempo":
                continue
            lane = None
            if kind == "trim":
                lane = AutomationLane(owner="bus0", control="trim", label="volume general")
                fn, dense = (lambda out: fl_gain(out * 12800, 10240), True)
            elif kind in ("gain", "pan"):
                owner = key[1]
                where = "ch" if owner.startswith("ch") else "bus"
                fn, dense = maps[(kind, where)]
                exists = owner in tracks if where == "ch" else int(owner[3:]) in buses
                if not exists:
                    self.auto_lost[f"{'volume' if kind == 'gain' else 'pan'} d'une piste ou "
                                   "d'un bus non cree"] += labels
                    continue
                lane = AutomationLane(owner=owner, control=kind, label=f"{kind} {owner}")
                level = self.folded_level.get(int(owner[3:]), 1.0) if where == "bus" else 1.0
                if kind == "gain" and abs(level - 1.0) > 1e-9:
                    fn = (lambda out, f=fn, k=level: k * f(out))
            elif kind == "send" and key[2] == 0:
                src = key[1]
                if src not in self.folded or ("gain", f"bus{src}") in self.auto_targets:
                    self.auto_lost["envoi vers Master (pas d'envoi vers le master dans "
                                   "Ardour)"] += labels
                    continue
                fader = self.folded[src]
                lane = AutomationLane(owner=f"bus{src}", control="gain",
                                      label=f"envoi {src} -> Master (sur le fader)")
                fn, dense = (lambda out, f=fader: f * fl_gain(out * 16000, 12800), True)
            elif kind == "send":
                _k, src, dst = key
                bus = buses.get(src)
                if bus is None or dst not in buses or dst not in bus.automated_sends:
                    self.auto_lost["envoi entre inserts non cree"] += labels
                    continue
                lane = AutomationLane(owner=f"bus{src}", control="send", dest=dst,
                                      label=f"envoi {src} -> {dst}")
                fn, dense = (lambda out: fl_gain(out * 16000, 12800), True)
            elif kind == "plugin":
                _k, owner, slot, n = key
                why = self.plugin_lane_problem(owner, slot, tracks, buses)
                if why:
                    self.auto_lost[f"{why}, parametre {n}"] += labels
                    continue
                lane = AutomationLane(owner=owner, control="plugin", slot=slot, param=n,
                                      label=f"parametre {n}")
                fn, dense = (lambda out: out, False)
            if lane is None:
                continue
            clips = self.clip_uses(arr, links, fn)
            pts = assemble(clips, self.p.ppq, dense)
            if not pts:
                continue
            lane.points = [(self.seconds(t), v) for t, v in pts]
            lanes.append(lane)
            self.note_clip_details(links)
        self.report_automation(lanes)
        return lanes

    def plugin_lane_problem(self, owner: str, slot, tracks, buses) -> str:
        if slot is None:
            track = tracks.get(owner)
            if track is None:
                return "instrument d'une piste non creee"
            if track.instrument is None or not track.instrument_vst:
                plug = self.p.channels[int(owner[2:])].plugin
                name = plug.label if plug else "?"
                return (f"instrument {name} de '{track.name}' absent ou d'un autre format "
                        "(numeros de parametres inconnus)")
            return ""
        bus = buses.get(int(owner[3:]))
        ins = self.p.insert(int(owner[3:]))
        plug = ins.slots.get(slot) if ins else None
        name = plug.label if plug else f"emplacement {slot + 1}"
        if bus is None:
            return f"{name} d'un insert non cree"
        for pl in bus.plugins:
            if pl.slot == slot:
                if pl.same_vst:
                    return ""
                return f"{name} remplace par {pl.name} (parametres differents)"
        return f"{name} non converti"

    def report_automation(self, lanes: list[AutomationLane]) -> None:
        if lanes:
            kinds = defaultdict(int)
            for lane in lanes:
                kinds[lane.control] += 1
            names = {"gain": "volume", "pan": "panoramique", "trim": "volume general",
                     "send": "envoi", "plugin": "parametre de greffon"}
            self.report.notes.append("automation convertie : " + ", ".join(
                f"{n} {names[k]}" for k, n in sorted(kinds.items())))
        for reason, labels in self.auto_lost.items():
            uniq = list(dict.fromkeys(labels))
            shown = ", ".join(f"'{x}'" for x in uniq[:4]) + (" ..." if len(uniq) > 4 else "")
            self.report.lost.append(f"automation, {reason} : {len(uniq)} clip(s) ({shown})")

    @staticmethod
    def vst_state(plug: Plugin, found: ArdourPlugin) -> dict[int, bytes] | None:
        """FL's state of a wrapped VST3, when Ardour loads the same plugin as VST3."""
        if found.type != VST3 or not plug.state:
            return None
        return fl_vst3_blocks(plug.state)

    @staticmethod
    def no_state_reason(plug: Plugin, found: ArdourPlugin) -> str:
        if found.type != VST3:
            fl_vst3 = fl_vst3_blocks(plug.state) is not None if plug.state else False
            if fl_vst3:
                return f"reglages non repris (VST3 dans FL, {found.type_name} ici)"
            return "reglages non repris (VST2 dans FL : non gere)"
        return "reglages non repris (etat de FL illisible)"

    def look_for_unseen(self) -> None:
        """Third-party plugins of the project installed outside Ardour's folders."""
        if not self.absent_vst:
            return
        roots = list(self.opt.plugin_dirs) + ([Path.home()] if self.opt.search_home else [])
        found = find_on_disk(list(self.absent_vst), roots)
        for name, paths in sorted(found.items()):
            folders = list(dict.fromkeys(str(p.parent) for p in paths))
            uses = self.absent_vst[name]
            more = f" (et {len(uses) - 1} autre(s))" if len(uses) > 1 else ""
            self.report.unseen.append(
                f"{name}, pour {uses[0]}{more} : installe dans {', '.join(folders[:3])}, "
                "hors des dossiers d'Ardour. L'ajouter dans Ardour (Preferences > Greffons : "
                "chemins VST3 ou LV2, puis rechercher les greffons) et relancer la conversion "
                f"avec --plugin-path \"{folders[0]}\"")

    def missing(self, choice: Choice, used: str | None = None) -> None:
        hint = install_hint(choice, self.opt.platform)
        if used:
            line = f"{choice.fl_name} : remplace en attendant par {used} ; {hint}"
        else:
            line = f"{choice.fl_name} : {hint}"
        self.report.missing.append(line)
        unseen = unseen_installs(choice.missing, self.plugin_files)
        if unseen:
            self.report.missing.append(
                "  fichiers presents mais inconnus d'Ardour (relancer l'analyse des greffons "
                "dans Ardour) : " + ", ".join(unseen[:4]))


def channel_kind_name(ch: Channel) -> str:
    return CHANNEL_TYPE_NAMES.get(ch.kind, str(ch.kind))
