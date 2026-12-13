"""Plan -> Ardour session on disk.

1. ardourN-lua creates the session, tempo map, buses, tracks, plugins and
   routing (Ardour's own code writes the session file).
2. Samples and MIDI files are written into the session's interchange folder.
3. Sources, regions, markers and the session range are added to the session
   XML (headless Ardour cannot import files).
4. ardourN-lua loads the session again, counts the regions and saves it, which
   rewrites the file in Ardour's own form.
"""

from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from ardour_lua import LUA_HEADER, ArdourError, lua_str, run_lua
from audio_tools import prepare
from converter import Plan, SourceKey, TrackPlan
from vst_state import ardour_chunk
from midi_file import write_smf

UNITY = 1e-3      # route level within 0.1 % of 0 dB: direct connection


def _num(x: float) -> str:
    return repr(float(x))


def build_lua(plan: Plan, session_dir: Path, name: str, rate: int) -> str:
    L = [LUA_HEADER,
         f"local s = create_session({lua_str(str(session_dir))}, {lua_str(name)}, {rate})",
         'if not s then say("ERROR cannot create the session") return end',
         "local NG = PBD.GroupControlDisposition.NoGroup",
         "local MAXO = ARDOUR.PresentationInfo.max_order",
         "local routes, sends, procs, sendctl = {}, {}, {}, {}",
         "-- routing is made below, explicitly",
         "ARDOUR.config():set_output_auto_connect(ARDOUR.AutoConnectOption.ManualConnect)",
         "ARDOUR.config():set_input_auto_connect(ARDOUR.AutoConnectOption.ManualConnect)",
         """
local function add_plugin(key, route, idx, typ, uid, active, label, slot)
  local p = ARDOUR.LuaAPI.new_plugin(s, uid, typ, "")
  if p:isnil() then say("WARN\\tplugin not loaded\\t" .. label .. "\\t" .. uid) return idx end
  route:add_processor_by_index(p, idx, nil, true)
  if not active then p:deactivate() end
  procs[key] = procs[key] or {}
  procs[key][slot] = p
  say("PROC\t" .. key .. "\t" .. slot .. "\t" .. p:to_stateful():id():to_s())
  return idx + 1
end
local function setup(key, r, gain, pan, mute)
  routes[key] = r
  sends[key] = 0
  say("MAP\\t" .. key .. "\\t" .. r:name())
  r:gain_control():set_value(gain, NG)
  local pc = r:pan_azimuth_control()
  if pc and not pc:isnil() then pc:set_value(0.5 + pan / 2, NG) end
  if mute then r:mute_control():set_value(1, NG) end
end
local function connect(src, dst)
  local out = src:output()
  for i = 0, 1 do
    local port = out:audio(i)
    if port:isnil() then say("WARN\tno audio output\t" .. src:name()) return end
    out:connect(port, dst:input():audio(i):name(), nil)
  end
end
local function send(key, src, dst, gain, dkey)
  src:add_aux_send(dst, src:main_outs())
  local snd = src:nth_send(sends[key])
  sends[key] = sends[key] + 1
  if not snd:isnil() then
    local gc = snd:to_send():gain_control()
    gc:set_value(gain, NG)
    sendctl[key .. ">" .. dkey] = gc
  end
end
local function auto(ac, pts, label)
  if ac == nil or ac:isnil() then say("WARN\\tautomation not set\\t" .. label) return end
  local al = ac:alist()
  al:clear_list()
  for i = 1, #pts, 2 do al:add(Temporal.timepos_t(pts[i]), pts[i + 1], false, false) end
  ac:set_automation_state(ARDOUR.AutoState.Play)
  say("AUTO\\t" .. label .. "\\t" .. al:size())
end
local function auto_plugin(proc, n, pts, label)
  if proc == nil or proc:isnil() then say("WARN\\tautomation not set\\t" .. label) return end
  local ok, al, _, pd = pcall(ARDOUR.LuaAPI.plugin_automation, proc, n)
  if not ok or al == nil or al:isnil() then say("WARN\\tparameter not found\\t" .. label) return end
  local cid = proc:to_insert():plugin(0):nth_parameter(n, true)
  local ac = proc:to_automatable():automation_control(
    Evoral.Parameter(ARDOUR.AutomationType.PluginAutomation, 0, cid), false)
  local lo, hi = pd.lower, pd.upper
  for i = 2, #pts, 2 do
    local v = pts[i]
    if pd.logarithmic and lo > 0 and hi > lo then v = lo * (hi / lo) ^ v else v = lo + v * (hi - lo) end
    if pd.integer_step or pd.toggled then v = math.floor(v + 0.5) end
    pts[i] = v
  end
  auto(ac, pts, label)
end
"""]
    # Tempo map.
    # Tempo map: Ardour 8 keeps tempo changes on whole beats only.
    L.append("local tm = Temporal.TempoMap.write_copy()")
    # Meters before the later tempos: Ardour keeps a tempo point at its bar and beat, so a
    # meter added afterwards would move it.
    tempos = plan.tempos or [(0, plan.tempo)]
    if tempos[0][0] != 0:
        tempos = [(0, plan.tempo)] + tempos
    bpm0 = _num(tempos[0][1])
    L.append(f"tm:set_tempo(Temporal.Tempo({bpm0}, {bpm0}, 4), Temporal.timepos_t(0))")
    for ticks, num, den in plan.meters:
        pos = "Temporal.timepos_t(0)" if ticks == 0 else f"Temporal.timepos_t.from_ticks({ticks})"
        L.append(f"tm:set_meter(Temporal.Meter({num}, {den}), {pos})")
    for beat, bpm in tempos[1:]:
        L.append(f"tm:set_tempo(Temporal.Tempo({_num(bpm)}, {_num(bpm)}, 4), "
                 f"Temporal.timepos_t.from_ticks({beat * 1920}))")
    L.append("Temporal.TempoMap.update(tm)")

    # Master and buses.
    for idx, bus in sorted(plan.buses.items()):
        key = f"bus{idx}"
        if idx == 0:
            L.append("do local r = s:master_out()")
        else:
            L.append(f"do local r = s:new_audio_route(2, 2, nil, 1, {lua_str(bus.name)}, "
                     "ARDOUR.PresentationInfo.Flag.AudioBus, MAXO):front()")
        L.append(f"  setup({lua_str(key)}, r, {_num(bus.gain)}, {_num(bus.pan)}, "
                 f"{'true' if bus.mute else 'false'})")
        L.append("  local i = 0")
        for pl in bus.plugins:
            L.append(f"  i = add_plugin({lua_str(key)}, r, i, {pl.type}, {lua_str(pl.uid)}, "
                     f"{'true' if pl.active else 'false'}, {lua_str(pl.fl_label)}, {pl.slot})")
        L.append("end")

    # Tracks.
    for t in plan.tracks:
        if t.kind == "audio":
            L.append(f"do local r = s:new_audio_track({t.channels}, 2, nil, 1, {lua_str(t.name)}, "
                     "MAXO, ARDOUR.TrackMode.Normal, false, false):front()")
        else:
            if t.instrument is not None:
                L.append(f"do local inst = ARDOUR.LuaAPI.new_plugin_info({lua_str(t.instrument.uid)}, "
                         f"{t.instrument.type})")
            else:
                L.append("do local inst = ARDOUR.PluginInfo()")
            L.append("  local r = s:new_midi_track(ARDOUR.ChanCount(ARDOUR.DataType('midi'), 1), "
                     "ARDOUR.ChanCount(ARDOUR.DataType('audio'), 2), true, inst, nil, nil, 1, "
                     f"{lua_str(t.name)}, MAXO, ARDOUR.TrackMode.Normal, false, false):front()")
        L.append(f"  setup({lua_str(t.key)}, r, {_num(t.gain)}, {_num(t.pan)}, "
                 f"{'true' if t.mute else 'false'})")
        if t.kind == "midi" and t.instrument is not None:
            L.append(f"  procs[{lua_str(t.key)}] = {{inst = r:nth_plugin(0)}}")
            L.append(f'  say("PROC\\t{t.key}\\tinst\\t" .. r:nth_plugin(0):to_stateful():id():to_s())')
        if t.comment:
            L.append(f"  r:set_comment({lua_str(t.comment)}, nil)")
        L.append("end")

    # Routing (auto-connection is off: every connection is made here).
    for t in plan.tracks:
        target = t.output if t.output in plan.buses else 0
        L.append(f'connect(routes["{t.key}"], routes["bus{target}"])')
    for idx, bus in sorted(plan.buses.items()):
        if idx == 0:
            continue
        key = f"bus{idx}"
        routes = [(tgt, g) for tgt, g in bus.routes if tgt in plan.buses]
        for tgt, g in routes:
            if abs(g - 1.0) < UNITY and tgt not in bus.automated_sends:
                L.append(f'connect(routes["{key}"], routes["bus{tgt}"])')
            else:
                L.append(f'send("{key}", routes["{key}"], routes["bus{tgt}"], {_num(g)}, "bus{tgt}")')
    L += automation_lua(plan, rate)
    L.append('s:save_state("", false, false, false, false, false)')
    L.append("close_session()")
    L.append('say("DONE")')
    return "\n".join(L) + "\n"


def automation_lua(plan: Plan, rate: int) -> list[str]:
    L = []
    for k, lane in enumerate(plan.lanes):
        flat = []
        last = -1
        for sec, value in lane.points:
            smp = max(0, round(sec * rate))
            if smp <= last:
                smp = last + 1
            last = smp
            flat += [str(smp), repr(round(value, 7))]
        pts = "{" + ",".join(flat) + "}"
        label = lua_str(f"{k} {lane.owner} {lane.label}")
        owner = f'routes["{lane.owner}"]'
        if lane.control == "gain":
            L.append(f"if {owner} then auto({owner}:gain_control(), {pts}, {label}) end")
        elif lane.control == "pan":
            L.append(f"if {owner} then auto({owner}:pan_azimuth_control(), {pts}, {label}) end")
        elif lane.control == "trim":
            L.append(f"auto(s:master_out():trim_control(), {pts}, {label})")
        elif lane.control == "send":
            L.append(f'auto(sendctl["{lane.owner}>bus{lane.dest}"], {pts}, {label})')
        elif lane.control == "plugin":
            slot = '"inst"' if lane.slot is None else str(lane.slot)
            L.append(f'auto_plugin((procs["{lane.owner}"] or {{}})[{slot}], {lane.param}, {pts}, '
                     f"{label})")
    return L


def safe_name(text: str) -> str:
    text = re.sub(r"[^A-Za-z0-9._+ -]", "_", text).strip(" .") or "sample"
    return text[:60]


class SessionWriter:
    def __init__(self, plan: Plan, session_dir: Path, name: str, rate: int, ffmpeg: str | None):
        self.plan = plan
        self.dir = session_dir
        self.name = name
        self.rate = rate
        self.ffmpeg = ffmpeg
        self.route_names: dict[str, str] = {}
        self.sources: dict[SourceKey, tuple[str, int]] = {}   # key -> (file name, frames)
        self.used_names: set[str] = set()
        self.auto_done = 0
        self.proc_ids: dict[tuple[str, str], str] = {}    # (route key, slot or "inst") -> id
        self.states_set = 0

    # -- step 1 -------------------------------------------------------------------
    def create(self, exe: str) -> None:
        lines = run_lua(exe, build_lua(self.plan, self.dir, self.name, self.rate), self.dir.parent)
        for line in lines:
            parts = line.split("\t")
            if parts[0] == "MAP" and len(parts) == 3:
                self.route_names[parts[1]] = parts[2]
            elif parts[0] == "WARN":
                self.plan.report.warnings.append("Ardour : " + " ".join(parts[1:]))
            elif parts[0] == "AUTO":
                self.auto_done += 1
            elif parts[0] == "PROC" and len(parts) == 4:
                self.proc_ids[(parts[1], parts[2])] = parts[3]
        if self.auto_done < len(self.plan.lanes):
            self.plan.report.warnings.append(
                f"automation : {self.auto_done} couloir(s) poses sur {len(self.plan.lanes)}")

    def interchange(self) -> Path:
        dirs = [d for d in (self.dir / "interchange").iterdir() if d.is_dir()]
        if not dirs:
            raise ArdourError("interchange folder missing in the new session")
        return dirs[0]

    def unique_file(self, base: str, ext: str) -> str:
        name = base + ext
        k = 2
        while name.lower() in self.used_names:
            name = f"{base}-{k}{ext}"
            k += 1
        self.used_names.add(name.lower())
        return name

    # -- step 2 -------------------------------------------------------------------
    def prepare_sources(self) -> None:
        audio_dir = self.interchange() / "audiofiles"
        report = self.plan.report
        keys = []
        for t in self.plan.tracks:
            keys += [r.source for r in t.audio_regions]
        for key in dict.fromkeys(keys):
            src = Path(key.path)
            base = safe_name(src.stem)
            if key.reverse:
                base += "-rev"
            if abs(key.speed - 1.0) > 1e-9:
                import math
                base += f"{12 * math.log2(key.speed):+.2f}st"
            fname = self.unique_file(base, ".wav")
            try:
                frames = prepare(src, audio_dir / fname, self.rate, key.channels,
                                 reverse=key.reverse, speed=key.speed, ffmpeg=self.ffmpeg)
            except Exception as exc:     # noqa: BLE001 - reported, conversion goes on
                report.warnings.append(f"sample non converti ({src.name}) : {exc}")
                continue
            self.sources[key] = (fname, frames)

    # -- step 3 -------------------------------------------------------------------
    def write_xml(self) -> dict[str, int]:
        path = self.dir / f"{self.name}.ardour"
        tree = ET.parse(path)
        root = tree.getroot()
        sc_rate = int(root.find("TempoMap").get("superclocks-per-second", "282240000")) \
            if root.find("TempoMap") is not None else 282240000
        next_id = [int(root.get("id-counter", "1000")) + 100]

        def new_id() -> str:
            next_id[0] += 1
            return str(next_id[0])

        sources_el = root.find("Sources")
        playlists = {pl.get("id"): pl for pl in root.iter("Playlist")}
        routes = {r.get("name"): r for r in root.find("Routes").iter("Route")}
        midi_dir = self.interchange() / "midifiles"
        audio_source_ids: dict[SourceKey, list[str]] = {}
        expected: dict[str, int] = {}

        def sc_of_frames(frames: int) -> int:
            return frames * sc_rate // self.rate

        for t in self.plan.tracks:
            rname = self.route_names.get(t.key, t.name)
            route = routes.get(rname)
            if route is None:
                self.plan.report.warnings.append(f"piste '{rname}' absente de la session")
                continue
            pl_id = route.get("audio-playlist" if t.kind == "audio" else "midi-playlist")
            playlist = playlists.get(pl_id)
            if playlist is None:
                continue
            layer = 0
            count = 0
            if t.kind == "audio":
                for reg in t.audio_regions:
                    if reg.source not in self.sources:
                        continue
                    fname, frames = self.sources[reg.source]
                    if reg.source not in audio_source_ids:
                        ids = []
                        for c in range(reg.source.channels):
                            sid = new_id()
                            ET.SubElement(sources_el, "Source", {
                                "name": fname, "take-id": "", "type": "audio", "flags": "",
                                "id": sid, "channel": str(c), "origin": Path(reg.source.path).name,
                                "gain": "1"})
                            ids.append(sid)
                        audio_source_ids[reg.source] = ids
                    total = sc_of_frames(frames)
                    start = min(total, round(reg.start * sc_rate))
                    length = total - start
                    if reg.length is not None:
                        length = min(length, round(reg.length * sc_rate))
                    if length <= 0:
                        continue
                    pos = round(reg.position * sc_rate)
                    attrs = self.region_attrs(reg.name, "audio", f"a{start}", f"a{length}@a{pos}",
                                              f"a{pos}", reg.muted, reg.opaque, layer, new_id())
                    attrs["scale-amplitude"] = repr(reg.gain)
                    for c, sid in enumerate(audio_source_ids[reg.source]):
                        attrs[f"source-{c}"] = sid
                    for c, sid in enumerate(audio_source_ids[reg.source]):
                        attrs[f"master-source-{c}"] = sid
                    attrs["channels"] = str(len(audio_source_ids[reg.source]))
                    ET.SubElement(playlist, "Region", attrs)
                    layer += 1
                    count += 1
                    self.plan.end = max(self.plan.end, (pos + length) / sc_rate)
            else:
                for reg in t.midi_regions:
                    fname = self.unique_file(safe_name(f"{t.name}-{reg.name}"), ".mid")
                    write_smf(midi_dir / fname, reg.notes, 1920, reg.length, reg.name)
                    sid = new_id()
                    ET.SubElement(sources_el, "Source", {
                        "name": fname, "take-id": "", "type": "midi", "flags": "Writable,CanRename",
                        "id": sid, "origin": ""})
                    attrs = self.region_attrs(reg.name, "midi", "b0",
                                              f"b{reg.length}@b{reg.position}", f"b{reg.position}",
                                              reg.muted, False, layer, new_id())
                    attrs["source-0"] = sid
                    attrs["master-source-0"] = sid
                    ET.SubElement(playlist, "Region", attrs)
                    layer += 1
                    count += 1
            expected[rname] = count

        # Markers and session range.
        locs = root.find("Locations")
        now = str(int(time.time()))
        for seconds, label in self.plan.markers:
            pos = f"a{round(seconds * sc_rate)}"
            ET.SubElement(locs, "Location", {"id": new_id(), "name": label, "start": pos,
                                             "end": pos, "flags": "IsMark", "locked": "0",
                                             "timestamp": now, "cue": "0"})
        if self.plan.end > 0:
            ET.SubElement(locs, "Location", {
                "id": new_id(), "name": "session", "start": "a0",
                "end": f"a{round(self.plan.end * sc_rate)}", "flags": "IsSessionRange",
                "locked": "0", "timestamp": now, "cue": "0"})
        self.set_plugin_states(root)
        root.set("id-counter", str(next_id[0] + 1))
        tree.write(path, encoding="UTF-8", xml_declaration=True)
        return expected

    def set_plugin_states(self, root: ET.Element) -> None:
        """FL's VST3 states in the plugins' <chunk> (loaded by Ardour at session load)."""
        wanted = {}
        for t in self.plan.tracks:
            if t.instrument_state:
                wanted[(t.key, "inst")] = (t.instrument_state, t.name)
        for idx, bus in self.plan.buses.items():
            for pl in bus.plugins:
                if pl.state:
                    wanted[(f"bus{idx}", str(pl.slot))] = (pl.state, f"{bus.name}/{pl.name}")
        if not wanted:
            return
        procs = {p.get("id"): p for p in root.iter("Processor")}
        for key, (blocks, label) in wanted.items():
            proc = procs.get(self.proc_ids.get(key, ""))
            vst3 = proc.find("vst3") if proc is not None else None
            if vst3 is None:
                self.plan.report.warnings.append(f"reglages de {label} non poses (greffon absent)")
                continue
            chunk = vst3.find("chunk")
            if chunk is None:
                chunk = ET.SubElement(vst3, "chunk")
            chunk.text = ardour_chunk(proc.get("unique-id", ""), blocks)
            self.states_set += 1

    @staticmethod
    def region_attrs(name, kind, start, length, position, muted, opaque, layer, rid) -> dict:
        return {
            "name": name, "muted": "1" if muted else "0", "opaque": "1" if opaque else "0",
            "locked": "0", "video-locked": "0", "automatic": "0", "whole-file": "0",
            "import": "0", "external": "0", "sync-marked": "0", "left-of-split": "0",
            "right-of-split": "0", "hidden": "0", "position-locked": "0",
            "valid-transients": "0", "start": start, "length": length, "position": position,
            "sync-position": start[0] + "0", "ancestral-start": start[0] + "0",
            "ancestral-length": f"{start[0]}0@{start[0]}0", "stretch": "1", "shift": "1",
            "layering-index": str(layer), "tags": "", "contents": "0", "rgroup": "0",
            "id": rid, "type": kind, "first-edit": "nothing"}

    # -- step 4 -------------------------------------------------------------------
    def verify(self, exe: str, expected: dict[str, int]) -> list[str]:
        script = LUA_HEADER + f"""
local s = load_session({lua_str(str(self.dir))}, {lua_str(self.name)})
if not s then say("ERROR cannot load the session") return end
for r in s:get_routes():iter() do
  local t = r:to_track()
  if not t:isnil() then
    local notes = 0
    for reg in t:playlist():region_list():iter() do
      local mr = reg:to_midiregion()
      if not mr:isnil() then
        for _ in ARDOUR.LuaAPI.note_list(mr:model()):iter() do notes = notes + 1 end
      end
    end
    say("TRACK\\t" .. r:name() .. "\\t" .. t:playlist():n_regions() .. "\\t" .. notes)
  end
end
s:save_state("", false, false, false, false, false)
close_session()
say("DONE")
"""
        lines = run_lua(exe, script, self.dir.parent, with_stderr=True)
        problems = []
        found = {}
        bad = [ln for ln in lines if "failed to load chunk-data" in ln]
        for ln in bad:
            problems.append("reglages d'un VST3 refuses par le greffon : " + ln.strip()[:120])
        for line in lines:
            parts = line.split("\t")
            if parts[0] == "TRACK" and len(parts) == 4:
                found[parts[1]] = (int(parts[2]), int(parts[3]))
        for name, count in expected.items():
            got = found.get(name, (None, None))[0]
            if got != count:
                problems.append(f"piste '{name}' : {got} region(s) relue(s) par Ardour, "
                                f"{count} ecrite(s)")
        expected_notes = {self.route_names.get(t.key, t.name): sum(len(r.notes) for r in t.midi_regions)
                          for t in self.plan.tracks if t.kind == "midi"}
        for name, n in expected_notes.items():
            got = found.get(name, (None, None))[1]
            if got is not None and got != n:
                problems.append(f"piste '{name}' : {got} note(s) relue(s), {n} ecrite(s)")
        self.found = found
        return problems


def track_summary(plan: Plan, found: dict[str, tuple[int, int]], names: dict[str, str]) -> list[str]:
    out = []
    for t in plan.tracks:
        name = names.get(t.key, t.name)
        n_reg, n_notes = found.get(name, (0, 0))
        what = f"{n_reg} region(s)" + (f", {n_notes} note(s)" if t.kind == "midi" else "")
        bus = plan.buses.get(t.output)
        dest = "Master" if bus is None or t.output == 0 else names.get(f"bus{t.output}", bus.name)
        out.append(f"{name} ({'MIDI' if t.kind == 'midi' else 'audio'}) : {what} -> {dest}")
    return out


__all__ = ["SessionWriter", "build_lua", "track_summary", "TrackPlan"]
