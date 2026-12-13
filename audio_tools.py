"""Sample preparation: decode, resample, transpose, reverse, write float WAV.

ffmpeg is used when found (any format, good resampling). Without it, WAV
files are handled in pure Python (linear interpolation): slower, WAV only.
"""

from __future__ import annotations

import math
import shutil
import struct
import subprocess
from array import array
from pathlib import Path


class AudioError(Exception):
    pass


def find_ffmpeg(explicit: str | None = None) -> str | None:
    if explicit:
        return explicit if Path(explicit).is_file() else None
    return shutil.which("ffmpeg") or shutil.which("ffmpeg.exe")


# -- WAV -------------------------------------------------------------------

def wav_info(path: Path) -> tuple[int, int, int]:
    """(rate, channels, frames) of a WAV file."""
    with open(path, "rb") as fh:
        head = fh.read(12)
        if head[:4] != b"RIFF" or head[8:12] != b"WAVE":
            raise AudioError(f"not a WAV file: {path}")
        rate = channels = block = None
        while True:
            hdr = fh.read(8)
            if len(hdr) < 8:
                break
            cid, size = struct.unpack("<4sI", hdr)
            if cid == b"fmt ":
                fmt = fh.read(size)
                _tag, channels, rate, _bps, block = struct.unpack_from("<HHIIH", fmt)
                if size % 2:
                    fh.read(1)
            elif cid == b"data":
                if block is None:
                    raise AudioError(f"WAV without fmt chunk: {path}")
                return rate, channels, size // block
            else:
                fh.seek(size + (size % 2), 1)
    raise AudioError(f"WAV without data chunk: {path}")


def read_wav(path: Path) -> tuple[int, list[array]]:
    """Rate and one float array per channel (PCM 8-32 bits, float 32/64)."""
    data = Path(path).read_bytes()
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise AudioError(f"not a WAV file (install ffmpeg for other formats): {path}")
    i = 12
    fmt = None
    pcm = None
    while i + 8 <= len(data):
        cid, size = struct.unpack_from("<4sI", data, i)
        body = data[i + 8:i + 8 + size]
        if cid == b"fmt ":
            fmt = body
        elif cid == b"data":
            pcm = body
        i += 8 + size + (size % 2)
    if fmt is None or pcm is None:
        raise AudioError(f"incomplete WAV file: {path}")
    tag, channels, rate, _bps, block, bits = struct.unpack_from("<HHIIHH", fmt)
    if tag == 0xFFFE and len(fmt) >= 26:
        tag = struct.unpack_from("<H", fmt, 24)[0]
    width = bits // 8
    n = len(pcm) // block
    total = n * channels
    if tag == 3 and width == 4:
        flat = array("f")
        flat.frombytes(pcm[:total * 4])
    elif tag == 3 and width == 8:
        flat = array("d")
        flat.frombytes(pcm[:total * 8])
        flat = array("f", flat)
    elif tag == 1 and width == 2:
        raw = array("h")
        raw.frombytes(pcm[:total * 2])
        flat = array("f", (x / 32768.0 for x in raw))
    elif tag == 1 and width == 1:
        flat = array("f", ((b - 128) / 128.0 for b in pcm[:total]))
    elif tag == 1 and width == 3:
        flat = array("f", (int.from_bytes(pcm[k:k + 3], "little", signed=True) / 8388608.0
                           for k in range(0, total * 3, 3)))
    elif tag == 1 and width == 4:
        raw = array("i")
        raw.frombytes(pcm[:total * 4])
        flat = array("f", (x / 2147483648.0 for x in raw))
    else:
        raise AudioError(f"WAV encoding not supported without ffmpeg (format {tag}, "
                         f"{bits} bits): {path}")
    return rate, [flat[c::channels] for c in range(channels)]


def write_wav_float(path: Path, rate: int, chans: list[array]) -> None:
    n = min(len(c) for c in chans) if chans else 0
    nc = len(chans)
    inter = array("f", bytes(4 * n * nc))
    for c, data in enumerate(chans):
        inter[c::nc] = data[:n]
    payload = inter.tobytes()
    fmt = struct.pack("<HHIIHH", 3, nc, rate, rate * nc * 4, nc * 4, 32)
    with open(path, "wb") as fh:
        fh.write(b"RIFF" + struct.pack("<I", 4 + 8 + len(fmt) + 8 + len(payload)) + b"WAVE")
        fh.write(b"fmt " + struct.pack("<I", len(fmt)) + fmt)
        fh.write(b"data" + struct.pack("<I", len(payload)) + payload)


def resample(data: array, step: float) -> array:
    """Read the input every `step` input samples (linear interpolation)."""
    n_in = len(data)
    if n_in == 0:
        return array("f")
    n_out = max(1, int(math.floor((n_in - 1) / step)) + 1)
    out = array("f", bytes(4 * n_out))
    pos = 0.0
    last = n_in - 1
    for k in range(n_out):
        i = int(pos)
        frac = pos - i
        if i >= last:
            out[k] = data[last]
        else:
            out[k] = data[i] + (data[i + 1] - data[i]) * frac
        pos += step
    return out


# -- preparation -------------------------------------------------------------

OGG_IN_WAV = {0x674F, 0x6750, 0x6751, 0x676F, 0x6770, 0x6771}   # Vorbis in WAV (FL samples)


def ogg_payload(src: Path) -> bytes | None:
    """Ogg stream of a WAV whose format is Vorbis (FL factory samples), else None."""
    try:
        with open(src, "rb") as fh:
            data = fh.read()
    except OSError:
        return None
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return None
    i, fmt = 12, None
    while i + 8 <= len(data):
        cid = data[i:i + 4]
        n = struct.unpack_from("<I", data, i + 4)[0]
        if cid == b"fmt " and n >= 2:
            fmt = struct.unpack_from("<H", data, i + 8)[0]
        elif cid == b"data":
            body = data[i + 8:i + 8 + n]
            if fmt in OGG_IN_WAV and body[:4] == b"OggS":
                return body
            return None
        i += 8 + n + (n & 1)
    return None


def prepare(src: Path, dst: Path, rate: int, channels: int, *, reverse: bool = False,
            speed: float = 1.0, ffmpeg: str | None = None) -> int:
    """Write `dst` (float WAV, `rate`, `channels`) from `src`; return its frames.

    speed > 1 plays faster and higher, like a sampler transposing up.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    ogg = ogg_payload(src)
    if ogg is not None:
        if not ffmpeg:
            raise AudioError(f"{src.name} : WAV en Ogg Vorbis (FL), ffmpeg necessaire")
        tmp = dst.with_name(dst.stem + ".tmp.ogg")
        tmp.write_bytes(ogg)
        try:
            return prepare(tmp, dst, rate, channels, reverse=reverse, speed=speed, ffmpeg=ffmpeg)
        finally:
            tmp.unlink()
    if ffmpeg:
        filters = [f"aresample={rate}"]
        if reverse:
            filters.append("areverse")
        if abs(speed - 1.0) > 1e-9:
            filters.append(f"asetrate={max(1, round(rate * speed))}")
            filters.append(f"aresample={rate}")
        cmd = [ffmpeg, "-v", "error", "-nostdin", "-y", "-i", str(src), "-vn",
               "-af", ",".join(filters), "-ac", str(channels), "-ar", str(rate),
               "-c:a", "pcm_f32le", "-f", "wav", str(dst)]
        proc = subprocess.run(cmd, capture_output=True)
        if proc.returncode != 0:
            msg = proc.stderr.decode("utf-8", "replace").strip().splitlines()
            raise AudioError(f"ffmpeg failed on {src}: {msg[-1] if msg else proc.returncode}")
        return wav_info(dst)[2]
    in_rate, chans = read_wav(src)
    if reverse:
        chans = [array("f", reversed(c)) for c in chans]
    step = in_rate * speed / rate
    if abs(step - 1.0) > 1e-12:
        chans = [resample(c, step) for c in chans]
    if len(chans) == 1 and channels == 2:
        chans = [chans[0], array("f", chans[0])]
    elif len(chans) > channels:
        if channels == 1:
            n = len(chans[0])
            mixed = array("f", bytes(4 * n))
            for c in chans:
                for k in range(n):
                    mixed[k] += c[k] / len(chans)
            chans = [mixed]
        else:
            chans = chans[:channels]
    write_wav_float(dst, rate, chans)
    return len(chans[0]) if chans else 0


def source_channels(src: Path, ffmpeg: str | None = None) -> int:
    """Number of channels of a sample (1 or 2 kept; more are folded to 2)."""
    if src.suffix.lower() == ".wav":
        try:
            return min(2, wav_info(src)[1])
        except AudioError:
            pass
    if ffmpeg:
        probe = Path(ffmpeg).with_name("ffprobe" + Path(ffmpeg).suffix)
        if probe.is_file() or shutil.which(str(probe.name)):
            proc = subprocess.run([str(probe if probe.is_file() else probe.name), "-v", "error",
                                   "-select_streams", "a:0", "-show_entries", "stream=channels",
                                   "-of", "csv=p=0", str(src)], capture_output=True)
            try:
                return min(2, int(proc.stdout.decode().strip().splitlines()[0]))
            except (ValueError, IndexError):
                pass
    return 2
