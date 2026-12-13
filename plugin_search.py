"""Search of the open-source equivalents among the plugins Ardour knows.

Ardour's own list is the reference (it is what Ardour can load). The plugin
folders of the system are also scanned, only to tell the user when a plugin
is installed but not seen by Ardour (VST3 not scanned yet, for instance).
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

from ardour_lua import TYPE_PREFERENCE, ArdourPlugin
from flp_reader import Plugin
from plugin_map import (FL_IGNORED, IGNORED_REASON, PROJECTS, Candidate, Choice, best_for_platform,
                        role_of)


def current_platform() -> str:
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def find_candidate(cand: Candidate, plugins: list[ArdourPlugin]) -> ArdourPlugin | None:
    hits = [p for p in plugins if cand.matches(p.name, p.uid)]
    if not hits:
        return None
    return min(hits, key=lambda p: TYPE_PREFERENCE.get(p.type, 9))


def _norm(name: str) -> str:
    name = re.sub(r"\((x64|x86|64[- ]?bit|32[- ]?bit|stereo|vst3?|lv2|clap)\)", "", name, flags=re.I)
    return re.sub(r"[^a-z0-9]", "", name.lower())


def find_by_name(name: str, plugins: list[ArdourPlugin],
                 instrument: bool | None = None) -> ArdourPlugin | None:
    """Same plugin as the one used in FL (third-party plugin with a Linux build)."""
    key = _norm(name)
    if not key:
        return None
    hits = [p for p in plugins if _norm(p.name) == key
            and (instrument is None or p.instrument == instrument or p.type == 6)]
    if not hits:
        return None
    return min(hits, key=lambda p: TYPE_PREFERENCE.get(p.type, 9))


def choose_effect(plugin: Plugin, plugins: list[ArdourPlugin]) -> Choice:
    fl_name = plugin.internal_name
    key = fl_name.lower()
    choice = Choice(fl_name=plugin.label)
    if key in FL_IGNORED:
        choice.ignored = IGNORED_REASON.get(key, "affichage ou commande : rien a convertir")
        return choice
    if key == "fruity wrapper" and plugin.vst_name:
        same = find_by_name(plugin.vst_name, plugins, instrument=False)
        if same is not None:
            choice.used_entry = (same.type, same.name, same.uid)
            choice.used = Candidate(same.name, "", ())
            return choice
    role = role_of(fl_name, plugin.vst_name)
    choice.role = role
    if role is None:
        return choice
    for idx, cand in enumerate(role.candidates):
        found = find_candidate(cand, plugins)
        if found is None:
            continue
        choice.used = cand
        choice.used_entry = (found.type, found.name, found.uid)
        # A fallback when a better candidate (not shipped with Ardour) exists.
        choice.fallback = cand.project == "ardour"
        choice.missing = [c for c in role.candidates[:idx] if c.project != "ardour"]
        return choice
    choice.missing = [c for c in role.candidates if c.project != "ardour"]
    return choice


def install_hint(choice: Choice, platform: str) -> str:
    """One line telling which project to install, from its source/releases."""
    if choice.role is None:
        return ""
    cand = best_for_platform(choice.role, platform)
    if cand is None:
        return f"aucun equivalent libre connu pour {platform}"
    proj = PROJECTS[cand.project]
    note = f" ({proj.note})" if proj.note else ""
    return f"installer {cand.label} : projet {proj.name}, {proj.url}{note}"


PLUGIN_EXT = (".vst3", ".lv2", ".clap", ".so", ".dll", ".vst")
SKIP_DIRS = {"node_modules", "__pycache__", ".git", "build", "proc", "sys"}


def find_on_disk(names: list[str], roots: list[Path], depth: int = 5) -> dict[str, list[Path]]:
    """Plugin files or bundles named like `names` under `roots` (depth-limited)."""
    keys = {_norm(n): n for n in names if _norm(n)}
    found: dict[str, list[Path]] = {}
    if not keys:
        return found
    for root in roots:
        if not root.is_dir():
            continue
        base = len(root.parts)
        for cur, dirs, files in os.walk(root):
            level = len(Path(cur).parts) - base
            keep = []
            for d in dirs:
                if d.lower().endswith(PLUGIN_EXT):
                    k = _norm(d.rsplit(".", 1)[0])
                    if k in keys:
                        found.setdefault(keys[k], []).append(Path(cur) / d)
                    continue
                if d in SKIP_DIRS or (d.startswith(".") and d.lower() not in (".vst3", ".lv2")):
                    continue
                if level < depth:
                    keep.append(d)
            dirs[:] = keep
            for f in files:
                if f.lower().endswith(PLUGIN_EXT):
                    k = _norm(f.rsplit(".", 1)[0])
                    if k in keys:
                        found.setdefault(keys[k], []).append(Path(cur) / f)
    return found


def plugin_folders(extra: list[Path] | None = None) -> list[Path]:
    home = Path.home()
    env = list(extra or [])
    for var in ("LV2_PATH", "VST3_PATH"):
        env += [Path(p) for p in os.environ.get(var, "").split(os.pathsep) if p]
    platform = current_platform()
    if platform == "windows":
        common = Path(os.environ.get("COMMONPROGRAMFILES", r"C:\Program Files\Common Files"))
        appdata = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
        local = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
        dirs = [common / "LV2", appdata / "LV2", common / "VST3", local / "Programs" / "Common" / "VST3"]
    elif platform == "macos":
        dirs = [Path("/Library/Audio/Plug-Ins/LV2"), home / "Library/Audio/Plug-Ins/LV2",
                Path("/Library/Audio/Plug-Ins/VST3"), home / "Library/Audio/Plug-Ins/VST3"]
    else:
        dirs = [home / ".lv2", Path("/usr/lib/lv2"), Path("/usr/local/lib/lv2"),
                Path("/usr/lib/x86_64-linux-gnu/lv2"), home / ".vst3", Path("/usr/lib/vst3"),
                Path("/usr/local/lib/vst3")]
    return [d for d in env + dirs if d.is_dir()]


def installed_files(extra: list[Path] | None = None) -> list[str]:
    names = []
    for folder in plugin_folders(extra):
        try:
            names += [str(folder / e) for e in os.listdir(folder)]
        except OSError:
            pass
    return names


PROJECT_FILE_PATTERNS = {
    "zam": r"za[mM]", "dragonfly": r"dragonfly", "lsp": r"lsp", "calf": r"calf",
    "x42": r"x42", "carla": r"carla", "gate12": r"gate-?12", "time12": r"time-?12",
    "brimstone": r"brimstone", "tinplate": r"tinplate",
}


def unseen_installs(missing: list[Candidate], files: list[str]) -> list[str]:
    """Files of a missing project present on disk (Ardour does not list them)."""
    out = []
    for cand in missing:
        pat = PROJECT_FILE_PATTERNS.get(cand.project)
        if not pat:
            continue
        for f in files:
            if re.search(pat, Path(f).name, re.I):
                out.append(f)
    return sorted(set(out))
