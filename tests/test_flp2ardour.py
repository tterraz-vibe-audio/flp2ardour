"""Tests of flp2ardour on a synthetic FL 21 project.

    python3 -m unittest discover -s tests -v      (from the flp_vers_ardour folder)

The end-to-end test needs ardourN-lua; it is skipped without it.
"""

from __future__ import annotations

import math
import struct
import sys
import tempfile
import unittest
import wave
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import flp_writer as fw  # noqa: E402
from ardour_lua import ArdourError, ArdourPlugin, find_ardour_lua  # noqa: E402
from audio_tools import prepare, read_wav, wav_info  # noqa: E402
from converter import Converter, Options, fl_gain  # noqa: E402
from flp_reader import read_flp  # noqa: E402
from plugin_search import choose_effect  # noqa: E402

PPQ = 96
TEMPO = 128.0
TEMPO_AT = 1536                 # tempo ramp 128 -> 160 BPM over 4 beats from beat 16


def write_wav(path: Path, rate: int, channels: int, seconds: float, freq: float) -> None:
    n = int(rate * seconds)
    frames = bytearray()
    for i in range(n):
        v = int(12000 * math.sin(2 * math.pi * freq * i / rate))
        frames += struct.pack("<h", v) * channels
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))


def make_project(folder: Path) -> Path:
    """Synthetic FL 21 project; samples in folder/samples."""
    samples = folder / "samples" / "Drums"
    samples.mkdir(parents=True)
    write_wav(samples / "Kick.wav", 44100, 1, 0.25, 60.0)
    write_wav(folder / "samples" / "vox.wav", 48000, 2, 3.0, 440.0)

    f = fw.Flp()
    f.n_channels = 4
    f.text(199, "")  # replaced below: version is ASCII
    f.events = bytearray()
    f.events += bytes([199]) + fw._varint(len(f.version) + 1) + f.version.encode() + b"\0"
    f.ev(156, int(TEMPO * 1000))
    f.ev(17, 4)
    f.ev(18, 4)
    # Automation links (source channel, parameter, target).
    for src, param, target in ((4, 5, 0x4000),                    # tempo
                                (5, 0x1F00 | 192, 0x2000 + (2 << 6)),   # Synths volume
                                (6, 0x1F00 | (64 + 3), 0x2000 + (1 << 6)),  # Drums -> Verb
                                (7, 0x1F00 | 64, 0x2000 + (3 << 6)),    # Verb -> Master
                                (8, 1, 0),                         # Kick pan
                                (9, 4, 2)):                        # 3x Osc pitch: not converted
        f.ev(227, fw.automation_link(src, param, target))
    # Pattern 1 "Drums": kick (channel 0) on each beat, 3x Osc (channel 2) two notes.
    f.ev(65, 1)
    notes = b"".join(fw.note(p, 0, 60, 0) for p in (0, 96, 192, 288))
    notes += fw.note(0, 48, 64, 2) + fw.note(192, 300, 67, 2)       # second note overruns
    notes += fw.note(96, 0, 72, 0, vel=50)                          # kick an octave up
    f.ev(224, notes)
    # Pattern 2 "Lead": channel 3 (VST).
    f.ev(65, 2)
    f.ev(224, fw.note(0, 96, 60, 3) + fw.note(96, 96, 62, 3))

    def channel(iid, kind, name, insert, plugin="", state=b"", sample=""):
        f.ev(64, iid)
        f.ev(21, kind)
        f.text(201, plugin)
        f.text(203, name)
        if state:
            f.ev(213, state)
        f.ev(22, insert)
        f.ev(219, struct.pack("<IIi", 6400, 10000, 0) + bytes(12))
        if sample:
            f.text(196, sample)

    channel(0, 0, "Kick", 1,
            sample=r"%FLStudioFactoryData%\Data\Patches\Packs\Drums\Kick.wav")
    f.ev(65, 1)
    f.text(193, "Drums")
    f.ev(65, 2)
    f.text(193, "Lead")
    channel(1, 4, "Vox", 2, sample=r"C:\Users\someone\Music\vox.wav")
    channel(2, 2, "3x Osc", 2, plugin="3x Osc")
    channel(3, 2, "Lead synth", 0, plugin="Fruity Wrapper",
            state=fw.wrapper_state("Surge XT", "Surge Synth Team"))

    def auto_channel(iid, name, points, lo=0, hi=12800):
        f.ev(64, iid)
        f.ev(21, 5)
        f.text(203, name)
        f.ev(219, struct.pack("<IIi", lo, hi, 0) + bytes(12))
        f.ev(234, fw.automation_data(points))

    auto_channel(4, "Tempo", [(0, (TEMPO - 10) / 512, 0, 0), (4, (160 - 10) / 512, 0, 0)])
    auto_channel(5, "Synths vol", [(0, 0.0, 0, 0), (2, 0.8, 0, 0)])
    auto_channel(6, "Drums - To Verb", [(0, 0.8, 0, 0), (1, 0.0, 0.5, 0), (2, 0.4, 0, 2)])
    auto_channel(7, "Verb - To Master", [(0, 0.4, 0, 0), (1, 0.8, 0, 0)])
    auto_channel(8, "Kick pan", [(0, 0.0, 0, 0), (1, 1.0, 0, 0)])
    auto_channel(9, "Osc pitch", [(0, 0.5, 0, 0), (1, 0.7, 0, 0)])

    # Arrangement.
    f.ev(99, 0)
    f.text(241, "Arrangement")
    items = fw.playlist_item(0, 384, 0, pattern=1)
    items += fw.playlist_item(192, 384, 1, pattern=1)             # cuts the first one at 192
    items += fw.playlist_item(768, 384, 0, pattern=1, start=240, end=624)
    items += fw.playlist_item(384, 192, 2, pattern=2)
    items += fw.playlist_item(1152, 192, 2, pattern=2, muted=True)
    items += fw.playlist_item(96, 192, 3, channel=1, start=0.5, end=2.5)
    items += fw.playlist_item(TEMPO_AT, 384, 4, channel=4)          # tempo ramp after the rest
    items += fw.playlist_item(0, 192, 5, channel=5)
    items += fw.playlist_item(384, 192, 6, channel=6)
    items += fw.playlist_item(96, 96, 7, channel=7, start=0.5)      # starts mid-ramp
    items += fw.playlist_item(0, 96, 8, channel=8)
    items += fw.playlist_item(0, 96, 9, channel=9)
    f.ev(233, items)
    f.ev(148, 384)
    f.text(205, "Drop")
    f.ev(148, 768 | 0x08000000)
    f.ev(33, 3)
    f.ev(34, 4)
    f.text(205, "3/4")
    for _ in range(500):
        f.ev(238, struct.pack("<III", 0, 0x485156, 0) + b"\x01" + bytes(53))
    f.ev(100, 0)

    # Mixer: 0 master, 1 Drums, 2 Synths, 3 Verb, 4 unused.
    params = fw.mixer_param(192, 1, 0, 12800) + fw.mixer_param(193, 1, 0, -3200)
    params += fw.mixer_param(192, 2, 0, 6400)
    params += fw.mixer_param(64 + 3, 1, 0, 6400)                   # Drums -> Verb at 50 %
    params += fw.mixer_param(0, 1, 1, 0)                           # Drums slot 2 off
    f.ev(225, params)

    def insert(name, slots, routes):
        f.text(204, name)
        f.ev(236, struct.pack("<III", 0, 0x4C, 0))
        for k in range(10):
            if k in slots:
                plug, state = slots[k]
                f.text(201, plug)
                f.ev(212, struct.pack("<II", 0, k) + bytes(44))
                if state:
                    f.ev(213, state)
            f.ev(98, k)
        f.ev(235, bytes(1 if r in routes else 0 for r in range(127)))
        f.ev(154, 0xFFFFFFFF)
        f.ev(147, 0xFFFFFFFF)

    insert("Master", {0: ("Fruity Limiter", b"")}, [])
    insert("Drums", {0: ("Fruity Parametric EQ 2", b""), 1: ("Fruity Reeverb 2", b""),
                     2: ("Gross Beat", b""),
                     3: ("Fruity Wrapper", fw.wrapper_state("OTT", "Xfer Records")),
                     4: ("Fruity NoteBook 2", b"")}, [0, 3])
    insert("Synths", {0: ("Fruity Delay 3", b"")}, [0])
    insert("Verb", {0: ("Fruity Reeverb 2", b"")}, [0])
    insert("Unused", {0: ("Fruity Compressor", b"")}, [0])

    path = folder / "synthetic.flp"
    path.write_bytes(f.bytes())
    return path


ACE = [ArdourPlugin(2, "ACE EQ", "urn:ardour:a-eq", False),
       ArdourPlugin(2, "ACE Reverb", "urn:ardour:a-reverb", False),
       ArdourPlugin(2, "ACE Delay", "urn:ardour:a-delay", False),
       ArdourPlugin(2, "ZaMaximX2", "urn:zamaudio:ZaMaximX2", False)]


class ReaderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.folder = Path(cls.tmp.name)
        cls.flp = make_project(cls.folder)
        cls.project = read_flp(cls.flp)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_header(self):
        p = self.project
        self.assertEqual(p.version_tuple[:2], (21, 2))
        self.assertEqual(p.ppq, PPQ)
        self.assertAlmostEqual(p.tempo, TEMPO)

    def test_channels(self):
        ch = self.project.channels
        self.assertEqual(ch[0].label, "Kick")
        self.assertTrue(ch[0].plays_sample)
        self.assertEqual(ch[0].routed_to, 1)
        self.assertEqual(ch[3].plugin.vst_name, "Surge XT")
        self.assertEqual(ch[3].plugin.vst_vendor, "Surge Synth Team")

    def test_playlist(self):
        arr = self.project.arrangement()
        self.assertEqual(arr.record_size, 60)
        self.assertEqual(len(arr.items), 12)
        first = arr.items[0]
        self.assertEqual((first.pattern, first.track, first.start), (1, 0, None))
        audio = arr.items[5]
        self.assertEqual((audio.channel, audio.start, audio.end), (1, 0.5, 2.5))
        self.assertTrue(arr.items[4].muted)
        self.assertEqual([(m.position, m.name, m.is_signature) for m in arr.markers],
                         [(384, "Drop", False), (768, "3/4", True)])

    def test_mixer(self):
        ins = self.project.inserts
        self.assertEqual([i.label for i in ins[:5]], ["Master", "Drums", "Synths", "Verb", "Unused"])
        self.assertEqual(ins[1].slots[3].vst_name, "OTT")
        self.assertEqual(ins[1].route_levels[3], 6400)
        self.assertEqual(ins[1].pan, -3200)
        self.assertFalse(ins[1].slot_enabled[1])


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        folder = Path(self.tmp.name)
        self.flp = make_project(folder)
        self.project = read_flp(self.flp)
        opt = Options(search_dirs=[folder / "samples"], platform="windows")
        self.plan = Converter(self.project, ACE, opt, folder).build(None)
        self.tracks = {t.name: t for t in self.plan.tracks}

    def tearDown(self):
        self.tmp.cleanup()

    def test_tracks(self):
        self.assertEqual(sorted(self.tracks), ["3x Osc", "Kick", "Lead synth", "Vox"])
        self.assertEqual(self.tracks["Kick"].kind, "audio")
        self.assertEqual(self.tracks["3x Osc"].kind, "midi")

    def test_pattern_cut_and_trim(self):
        regs = self.tracks["3x Osc"].midi_regions
        # clip at 0 cut at 192 by the clip at 192; clip at 768 trimmed to [240, 624).
        self.assertEqual([(r.position, r.length) for r in regs],
                         [(0, 192 * 20), (192 * 20, 384 * 20), (768 * 20, 384 * 20)])
        # Clip at 0 keeps only the first note; the overrunning note is cut at the clip end.
        self.assertEqual(regs[0].notes, [(0, 48 * 20, 64, 100, 64)])
        self.assertEqual(regs[1].notes[-1], (192 * 20, 192 * 20, 67, 100, 64))
        # Left trim through a note: plays from the clip start, shortened.
        self.assertEqual(regs[2].notes, [(0, (492 - 240) * 20, 67, 100, 64)])

    def test_sampler_hits(self):
        regs = self.tracks["Kick"].audio_regions
        speeds = sorted({round(r.source.speed, 6) for r in regs})
        self.assertEqual(speeds, [1.0, 2.0])
        self.assertTrue(all(not r.opaque for r in regs))
        loud = [r.gain for r in regs if r.source.speed == 2.0]
        self.assertEqual(loud[0], 0.5)

    def test_audio_clip(self):
        (reg,) = self.tracks["Vox"].audio_regions
        beat = 60 / TEMPO
        self.assertAlmostEqual(reg.position, beat)
        self.assertAlmostEqual(reg.start, 0.5 * beat)
        self.assertAlmostEqual(reg.length, 2 * beat)

    def test_muted_clip(self):
        regs = self.tracks["Lead synth"].midi_regions
        self.assertEqual([r.muted for r in regs], [False, True])

    def test_mixer(self):
        buses = self.plan.buses
        self.assertEqual(sorted(buses), [0, 1, 2, 3])        # "Unused" carries no signal
        drums = buses[1]
        self.assertEqual([p.name for p in drums.plugins], ["ACE EQ", "ACE Reverb"])
        self.assertFalse(drums.plugins[1].active)            # slot switched off in FL
        self.assertEqual(drums.routes[0], (0, 1.0))
        self.assertAlmostEqual(drums.routes[1][1], fl_gain(6400, 12800))
        self.assertAlmostEqual(drums.pan, -0.5)
        self.assertEqual([p.name for p in buses[0].plugins], ["ZaMaximX2"])

    def test_messages(self):
        rep = self.plan.report
        missing = "\n".join(rep.missing)
        # Windows: suggest projects built for Windows, never apt.
        self.assertIn("ZAM Plugins", missing)
        self.assertIn("Dragonfly", missing)
        self.assertIn("Gate-12", missing)
        self.assertNotIn("apt", missing)
        lost = "\n".join(rep.lost)
        self.assertIn("3x Osc", lost)
        self.assertIn("Surge XT", lost)


class AutomationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        folder = Path(self.tmp.name)
        self.project = read_flp(make_project(folder))
        conv = Converter(self.project, ACE, Options(search_dirs=[folder / "samples"]), folder)
        self.conv = conv
        self.plan = conv.build(None)
        self.lanes = {(l.owner, l.control, l.dest): l for l in self.plan.lanes}

    def tearDown(self):
        self.tmp.cleanup()

    def test_reader(self):
        p = self.project
        self.assertEqual(len(p.automation_links), 6)
        data = p.channels[6].automation
        self.assertEqual([(pt.beat, pt.mode) for pt in data.points], [(0, 0), (1, 0), (2, 2)])
        self.assertFalse(data.lfo_on)

    def test_curves(self):
        from automation import double_curve, single_curve
        for t in (-0.7, 0.0, 0.4):
            self.assertAlmostEqual(single_curve(0, t), 0)
            self.assertAlmostEqual(single_curve(1, t), 1)
            self.assertAlmostEqual(double_curve(0.5, t), 0.5)
        vals = [single_curve(k / 10, -0.5) for k in range(11)]
        self.assertEqual(vals, sorted(vals))                # monotonic

    def test_tempo(self):
        tm = self.conv.tempo_map
        beat = 60 / TEMPO
        self.assertAlmostEqual(tm.seconds(TEMPO_AT), 16 * beat)
        ramp = 60 / 8 * math.log(160 / 128)       # linear ramp 128 -> 160 over 4 beats
        self.assertAlmostEqual(tm.seconds(TEMPO_AT + 384) - tm.seconds(TEMPO_AT), ramp, places=4)
        self.assertAlmostEqual(tm.seconds(TEMPO_AT + 480) - tm.seconds(TEMPO_AT + 384), 60 / 160)
        self.assertEqual(self.plan.tempos[0], (0, TEMPO))
        self.assertEqual(len(self.plan.tempos), 6)      # 128, 4 ramp beats, 160

    def test_lanes(self):
        gain = self.lanes[("bus2", "gain", 0)]
        self.assertAlmostEqual(gain.points[0][1], 0.0)
        self.assertAlmostEqual(gain.points[-1][1], 1.0)
        self.assertGreater(len(gain.points), 8)             # gain sampled along the ramp
        send = self.lanes[("bus1", "send", 3)]
        self.assertAlmostEqual(send.points[0][1], 1.0)
        hold = [p for p in send.points if p[1] == 0.0]
        self.assertTrue(hold)                               # hold segment kept
        master = self.lanes[("bus3", "gain", 0)]           # level to master on the fader
        beat = 60 / TEMPO
        self.assertAlmostEqual(master.points[0][0], beat)
        self.assertAlmostEqual(master.points[0][1], fl_gain(0.6 * 16000, 12800))
        pan = self.lanes[("ch0", "pan", 0)]
        self.assertEqual([round(v, 6) for _t, v in pan.points], [0.0, 1.0])
        self.assertEqual(len(self.plan.lanes), 4)

    def test_report(self):
        lost = "\n".join(self.plan.report.lost)
        self.assertIn("hauteur du canal '3x Osc'", lost)
        self.assertIn(3, self.plan.buses[1].automated_sends)


class ChoiceTest(unittest.TestCase):
    def test_preferred_found(self):
        from flp_reader import Plugin
        plugins = ACE + [ArdourPlugin(7, "LSP Parametric Equalizer x8 Stereo", "ABCDEF", False)]
        c = choose_effect(Plugin(internal_name="Fruity Parametric EQ 2"), plugins)
        self.assertEqual(c.used_entry[1], "LSP Parametric Equalizer x8 Stereo")
        self.assertFalse(c.missing)


class VstStateTest(unittest.TestCase):
    def test_wrapper_to_vstpreset(self):
        import struct
        from vst_state import fl_vst3_blocks, vstpreset
        comp, cont = b"component-state", b"ctl"
        data = bytearray(struct.pack("<I", 1) + bytes(76))
        for typ, blob in ((3, comp), (2, cont), (4, b"\0" * 8)):
            data += struct.pack("<IQ", typ, len(blob)) + blob
        state = struct.pack("<I", 10)
        for rid, blob in ((52, b"x" * 16), (53, bytes(data))):
            state += struct.pack("<IQ", rid, len(blob)) + blob
        blocks = fl_vst3_blocks(state)
        self.assertEqual(blocks, {3: comp, 2: cont})
        uid = "56535456697461766974616C00000000"
        out = vstpreset(uid, blocks)
        self.assertEqual(out[:8], b"VST3\x01\0\0\0")
        self.assertEqual(out[8:40], uid.encode())
        (list_off,) = struct.unpack_from("<q", out, 40)
        self.assertEqual(out[48:48 + len(comp)], comp)
        self.assertEqual(out[list_off:list_off + 4], b"List")
        n, = struct.unpack_from("<i", out, list_off + 4)
        entries = [struct.unpack_from("<4sqq", out, list_off + 8 + 20 * k) for k in range(n)]
        self.assertEqual([(e[0], out[e[1]:e[1] + e[2]]) for e in entries],
                         [(b"Comp", comp), (b"Cont", cont)])
        self.assertIsNone(fl_vst3_blocks(struct.pack("<I", 10)))


class UnseenPluginTest(unittest.TestCase):
    def test_find_on_disk(self):
        from plugin_search import find_on_disk
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Synths" / "lib" / "vst3" / "Surge XT.vst3" / "Contents").mkdir(parents=True)
            (root / ".hidden" / "Surge XT.vst3").mkdir(parents=True)
            found = find_on_disk(["Surge XT", "Absent"], [root])
            self.assertEqual(list(found), ["Surge XT"])
            self.assertEqual(found["Surge XT"], [root / "Synths" / "lib" / "vst3" / "Surge XT.vst3"])

    def test_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            flp = make_project(folder)
            (folder / "plugins" / "Surge XT.vst3").mkdir(parents=True)
            opt = Options(search_dirs=[folder / "samples"], plugin_dirs=[folder / "plugins"],
                          search_home=False)
            plan = Converter(read_flp(flp), ACE, opt, folder).build(None)
            unseen = "\n".join(plan.report.unseen)
            self.assertIn("Surge XT, pour instrument 'Lead synth'", unseen)
            self.assertIn("--plugin-path", unseen)


class AudioTest(unittest.TestCase):
    def test_pure_python_prepare(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "a.wav"
            write_wav(src, 44100, 1, 0.5, 100.0)
            dst = Path(tmp) / "b.wav"
            frames = prepare(src, dst, 48000, 2, reverse=True, speed=2.0, ffmpeg=None)
            rate, chans = read_wav(dst)
            self.assertEqual((rate, len(chans)), (48000, 2))
            self.assertAlmostEqual(frames, 12000, delta=2)
            self.assertEqual(wav_info(dst), (48000, 2, frames))


class EndToEndTest(unittest.TestCase):
    def test_session(self):
        try:
            find_ardour_lua()
        except ArdourError:
            self.skipTest("ardour-lua not installed")
        import flp2ardour
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            flp = make_project(folder)
            out = folder / "session" / "essai"
            code = flp2ardour.main([str(flp), "-o", str(out), "--samples", str(folder / "samples"),
                                   "--no-recent"])
            self.assertEqual(code, 0)
            root = ET.parse(out / "essai.ardour").getroot()
            routes = {r.get("name") for r in root.find("Routes").iter("Route")}
            self.assertTrue({"Kick", "Vox", "3x Osc", "Lead synth", "Drums", "Synths",
                             "Verb"} <= routes)
            report = (out / "flp2ardour_rapport.txt").read_text()
            self.assertIn("Kick (audio) : 9 region(s)", report)
            self.assertIn("3x Osc (MIDI) : 3 region(s), 4 note(s)", report)
            self.assertIn("Vox (audio) : 1 region(s)", report)
            names = [loc.get("name") for loc in root.iter("Location")]
            self.assertIn("Drop", names)
            meters = root.find("TempoMap").find("Meters")
            self.assertEqual(len(list(meters)), 2)
            tempos = root.find("TempoMap").find("Tempos")
            self.assertEqual(len(list(tempos)), 6)
            played = {}
            for r in root.find("Routes").iter("Route"):
                for al in r.iter("AutomationList"):
                    ev = al.find("events")
                    if al.get("state") == "Play" and ev is not None and ev.text:
                        played[(r.get("name"), al.get("automation-id"))] = len(ev.text.split())
            self.assertIn(("Synths", "gain"), played)
            self.assertIn(("Verb", "gain"), played)
            self.assertIn(("Kick", "pan-azimuth"), played)
            self.assertEqual(report.count("automation convertie"), 1)


if __name__ == "__main__":
    unittest.main()
