"""FL Studio automation clips -> point lists, and the tempo map.

Curves (FLPKit, checked against FL): a segment takes the tension and the shape
of its end point. Shapes: 0 single curve, 1 double curve, 2 hold, 3 stairs,
4 smooth stairs, 5 pulse, 6 wave, 7 single curve 2, 8 double curve 2,
9 half sine, 10 smooth, 11 single curve 3, 12 double curve 3. Single and
double curves follow FLPKit's formulas; the other shapes are approximated
(counted in the report).

Clips on the playlist: a clip plays its points from its start offset for its
length; after its end the parameter keeps its last value; a later clip on the
same parameter cuts an earlier one.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from flp_reader import AutomationData, AutomationPoint

STEP_BEATS = 1.0 / 8.0          # sampling of curved segments
MAX_STEPS = 256                 # per segment
JUMP_TICKS = 1e-3               # a jump is a pair of points this close

SINGLE = {0, 7, 11}
DOUBLE = {1, 8, 12}
HOLD = 2
SMOOTH = {9, 10}
EXACT = SINGLE | DOUBLE | {HOLD} | SMOOTH


def single_curve(f: float, tension: float) -> float:
    a = -tension * math.log(1e6)
    if abs(a) < 1e-9:
        return f
    return math.expm1(a * f) / math.expm1(a)


def double_curve(f: float, tension: float) -> float:
    t = max(-0.999, min(0.999, tension))
    r = ((1 + t) / (1 - t)) ** 1.7

    def h(x: float) -> float:
        return x * r / (1 - x + x * r)
    if f < 0.5:
        return 0.5 * h(2 * f)
    return 1 - 0.5 * h(2 * (1 - f))


def segment_value(p0: AutomationPoint, p1: AutomationPoint, f: float) -> float:
    if p1.mode == HOLD:
        return p0.value if f < 1 else p1.value
    if p1.mode in DOUBLE:
        g = double_curve(f, p1.tension)
    elif p1.mode in SMOOTH:
        g = 0.5 - 0.5 * math.cos(math.pi * f)
    else:
        g = single_curve(f, p1.tension)
    return p0.value + (p1.value - p0.value) * g


def is_straight(p1: AutomationPoint) -> bool:
    return p1.mode != HOLD and abs(p1.tension) < 1e-6 and (p1.mode in SINGLE | DOUBLE)


def value_at(data: AutomationData, beat: float) -> float:
    pts = data.points
    if not pts:
        return 0.0
    if beat <= pts[0].beat:
        return pts[0].value
    for p0, p1 in zip(pts, pts[1:]):
        if beat < p1.beat:
            span = p1.beat - p0.beat
            return segment_value(p0, p1, (beat - p0.beat) / span if span > 0 else 1.0)
    return pts[-1].value


def sample_window(data: AutomationData, b0: float, b1: float, dense: bool) -> list[tuple[float, float]]:
    """(beat, value) describing the curve over [b0, b1]; beats of the clip data.

    Straight segments keep their end points only, unless dense (the target
    maps values non-linearly, as gain does).
    """
    pts = data.points
    out = [(b0, value_at(data, b0))]
    for p0, p1 in zip(pts, pts[1:]):
        if p1.beat <= b0 or p0.beat >= b1:
            continue
        lo, hi = max(b0, p0.beat), min(b1, p1.beat)
        span = p1.beat - p0.beat
        if p1.mode == HOLD:
            if p1.beat <= b1:
                out.append((p1.beat - JUMP_TICKS / 96, p0.value))
                out.append((p1.beat, p1.value))
            continue
        if dense or not is_straight(p1):
            n = min(MAX_STEPS, max(1, math.ceil((hi - lo) / STEP_BEATS)))
            for k in range(1, n):
                b = lo + (hi - lo) * k / n
                out.append((b, segment_value(p0, p1, (b - p0.beat) / span)))
        if p1.beat <= b1:
            out.append((p1.beat, p1.value))
    if out[-1][0] < b1:
        out.append((b1, value_at(data, b1)))
    return out


def approximated_segments(data: AutomationData) -> int:
    return sum(1 for p in data.points[1:] if p.mode not in EXACT)


@dataclass
class ClipUse:
    position: int            # ticks
    length: int              # ticks (after cuts)
    start: float             # beats into the clip data
    data: AutomationData
    to_out: object           # value 0..1 of the clip -> value of the target (0..1)


def assemble(clips: list[ClipUse], ppq: int, dense: bool) -> list[tuple[float, float]]:
    """(ticks, value) of a parameter driven by the clips (already sorted, cut)."""
    out: list[tuple[float, float]] = []
    for clip in clips:
        b1 = clip.start + clip.length / ppq
        samples = sample_window(clip.data, clip.start, b1, dense)
        first = clip.to_out(samples[0][1])
        if out and abs(out[-1][1] - first) > 1e-9 and out[-1][0] < clip.position - JUMP_TICKS:
            out.append((clip.position - JUMP_TICKS, out[-1][1]))     # hold, then jump
        for b, v in samples:
            out.append((clip.position + (b - clip.start) * ppq, clip.to_out(v)))
    return thin(out)


def thin(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Drop the inner points of flat runs and points that go back in time."""
    out: list[tuple[float, float]] = []
    for t, v in points:
        if out and t <= out[-1][0]:
            if t < out[-1][0] - JUMP_TICKS:
                continue
            t = out[-1][0] + JUMP_TICKS / 10
        if len(out) >= 2 and abs(out[-1][1] - v) < 1e-9 and abs(out[-2][1] - v) < 1e-9:
            out[-1] = (t, v)
        else:
            out.append((t, v))
    return out


def cut_overlaps(clips: list[ClipUse]) -> list[ClipUse]:
    """Later clip wins; same position: the last one listed wins."""
    by_pos: dict[int, ClipUse] = {}
    for c in clips:
        by_pos[c.position] = c
    ordered = sorted(by_pos.values(), key=lambda c: c.position)
    for a, b in zip(ordered, ordered[1:]):
        a.length = min(a.length, b.position - a.position)
    return [c for c in ordered if c.length > 0]


@dataclass
class TempoMap:
    """Tempo per beat (Ardour 8 places tempo changes on whole beats only).

    Each beat gets the tempo that makes it last as long as in FL, so beats
    fall at FL's times even under a ramp.
    """
    ppq: int
    beats: list[float] = field(default_factory=list)     # bpm of beat k
    base: float = 120.0                                   # after the list
    _starts: list[float] = field(default_factory=list)

    @classmethod
    def constant(cls, ppq: int, bpm: float) -> TempoMap:
        return cls(ppq=ppq, beats=[], base=bpm)

    @classmethod
    def from_curve(cls, ppq: int, bpm_at, n_beats: int, sub: int = 16) -> TempoMap:
        beats = []
        for k in range(n_beats):
            dur = sum(60.0 / max(1.0, bpm_at((k + (j + 0.5) / sub) * ppq)) for j in range(sub)) / sub
            beats.append(60.0 / dur)
        return cls(ppq=ppq, beats=beats, base=beats[-1] if beats else bpm_at(0))

    def __post_init__(self):
        acc = 0.0
        self._starts = []
        for bpm in self.beats:
            self._starts.append(acc)
            acc += 60.0 / bpm
        self._end = acc

    def seconds(self, ticks: float) -> float:
        beat = ticks / self.ppq
        k = int(math.floor(beat))
        if k < 0:
            return beat * 60.0 / (self.beats[0] if self.beats else self.base)
        if k < len(self.beats):
            return self._starts[k] + (beat - k) * 60.0 / self.beats[k]
        return self._end + (beat - len(self.beats)) * 60.0 / self.base

    def changes(self, tolerance: float = 1e-3) -> list[tuple[int, float]]:
        """(beat, bpm) where the tempo changes."""
        out = []
        for k, bpm in enumerate(self.beats):
            if not out or abs(out[-1][1] - bpm) > tolerance:
                out.append((k, bpm))
        if not out:
            out.append((0, self.base))
        return out
