"""Running Ardour's headless Lua interpreter (ardourN-lua).

The interpreter ships with Ardour on Linux, Windows and macOS. It creates
sessions, tracks, buses and plugins with Ardour's own code, so the session
file is always in the format of the installed Ardour version.
"""

from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

PLUGIN_TYPE_NAMES = {2: "LV2", 3: "VST", 4: "VST", 5: "VST", 6: "Lua", 7: "VST3"}
TYPE_PREFERENCE = {2: 0, 7: 1, 6: 2, 4: 3, 3: 3, 5: 3}


class ArdourError(Exception):
    pass


def lua_str(text: str) -> str:
    """Lua string literal (UTF-8 bytes are kept as they are)."""
    out = ['"']
    for ch in text:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ord(ch) < 32:
            out.append("\\%03d" % ord(ch))
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def find_ardour_lua(explicit: str | None = None) -> str:
    """Path of ardourN-lua: option, PATH, then the usual install folders."""
    if explicit:
        if Path(explicit).is_file():
            return explicit
        raise ArdourError(f"ardour-lua not found: {explicit}")
    for version in range(12, 6, -1):
        for name in (f"ardour{version}-lua", f"ardour{version}-lua.exe"):
            found = shutil.which(name)
            if found:
                return found
    patterns = []
    if sys.platform.startswith("win"):
        for root in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                     os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")):
            patterns.append(os.path.join(root, "Ardour*", "bin", "ardour*-lua.exe"))
    elif sys.platform == "darwin":
        patterns.append("/Applications/Ardour*.app/Contents/MacOS/ardour*-lua")
    else:
        patterns += ["/opt/Ardour-*/bin/ardour*-lua", "/usr/local/bin/ardour*-lua"]
    for pattern in patterns:
        hits = sorted(glob.glob(pattern), reverse=True)
        if hits:
            return hits[0]
    raise ArdourError(
        "ardour-lua (Ardour's headless Lua interpreter) not found. Install Ardour 8 or later, "
        "or give its path with --ardour-lua (Windows: C:\\Program Files\\Ardour8\\bin\\"
        "ardour8-lua.exe).")


# Extra environment of ardourN-lua (temporary configuration, see use_plugin_dirs).
LUA_ENV: dict[str, str] = {}


def ardour_major(exe: str) -> str:
    m = re.search(r"ardour(\d+)", Path(exe).name, re.I)
    return m.group(1) if m else "8"


def _dir_name(major: str) -> str:
    if sys.platform.startswith("win") or sys.platform == "darwin":
        return f"Ardour{major}"
    return f"ardour{major}"


def user_config_dir(major: str, env: dict | None = None) -> Path:
    """Ardour's configuration folder (libs/ardour/filesystem_paths.cc)."""
    env = env if env is not None else os.environ
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Preferences" / _dir_name(major)
    if sys.platform.startswith("win"):
        base = env.get("XDG_CONFIG_HOME") or env.get(
            "LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
        return Path(base) / _dir_name(major)
    return Path(env.get("XDG_CONFIG_HOME") or Path.home() / ".config") / _dir_name(major)


def user_cache_dir(major: str, env: dict | None = None) -> Path:
    env = env if env is not None else os.environ
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / _dir_name(major)
    if sys.platform.startswith("win"):
        base = env.get("XDG_DATA_HOME") or env.get(
            "LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
        return Path(base) / _dir_name(major) / "cache"
    return Path(env.get("XDG_CACHE_HOME") or Path.home() / ".cache") / _dir_name(major)


def recent_file(exe: str) -> Path:
    """Ardour's list of recent sessions (ardourN-lua adds every session it opens)."""
    return user_config_dir(ardour_major(exe)) / "recent"


def find_vst3_scanner(exe: str) -> Path | None:
    major = ardour_major(exe)
    name = "ardour-vst3-scanner.exe" if sys.platform.startswith("win") else "ardour-vst3-scanner"
    real = Path(exe).resolve()
    dirs = [real.parent, real.parent.parent / "lib", Path(f"/usr/lib/ardour{major}"),
            Path(f"/usr/local/lib/ardour{major}")]
    dirs += [Path(d) / "lib" for d in sorted(glob.glob(f"/opt/Ardour-{major}*"), reverse=True)]
    for d in dirs:
        if (d / name).is_file():
            return d / name
    return None


def vst3_bundles(folder: Path) -> list[Path]:
    out = []
    for root, dirs, files in os.walk(folder):
        for d in list(dirs):
            if d.lower().endswith(".vst3"):
                out.append(Path(root) / d)
                dirs.remove(d)            # do not look inside a bundle
        out += [Path(root) / f for f in files if f.lower().endswith(".vst3")]
    return out


def use_plugin_dirs(exe: str, folders: list[Path], tmp: Path) -> list[str]:
    """Let ardourN-lua see the plugins of `folders` for this run only.

    A copy of the user's Ardour configuration (VST3 path extended) and VST3
    cache (bundles of the folders scanned by Ardour's scanner) is used through
    XDG_* variables, and LV2_PATH is extended. Nothing of the user's
    configuration is changed. Returns warnings.
    """
    warnings = []
    if sys.platform == "darwin":
        return ["--plugin-path : non gere sous macOS (dossiers d'Ardour fixes) ; ajouter le "
                "dossier dans les preferences d'Ardour"]
    major = ardour_major(exe)
    env = {"XDG_CONFIG_HOME": str(tmp / "config")}
    if sys.platform.startswith("win"):
        env["XDG_DATA_HOME"] = str(tmp / "data")
    else:
        env["XDG_CACHE_HOME"] = str(tmp / "cache")
    cfg_dir, cache_dir = user_config_dir(major, env), user_cache_dir(major, env)
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "vst").mkdir(parents=True, exist_ok=True)
    src_cfg = user_config_dir(major) / "config"
    sep = ";" if sys.platform.startswith("win") else ":"
    extra = sep.join(str(f) for f in folders)
    if src_cfg.is_file():
        text = src_cfg.read_text(encoding="utf-8", errors="replace")
        m = re.search(r'<Option name="plugin-path-vst3" value="([^"]*)"/>', text)
        if m:
            old = m.group(1)
            value = f"{old}{sep}{extra}" if old and old != "@default@" else extra
            text = text.replace(m.group(0), f'<Option name="plugin-path-vst3" value="{value}"/>')
        else:
            text = text.replace("<Config>", f'<Config>\n    <Option name="plugin-path-vst3" '
                                f'value="{extra}"/>', 1)
    else:
        text = (f'<?xml version="1.0" encoding="UTF-8"?>\n<Ardour>\n  <Config>\n'
                f'    <Option name="plugin-path-vst3" value="{extra}"/>\n  </Config>\n</Ardour>\n')
    (cfg_dir / "config").write_text(text, encoding="utf-8")
    user_vst_cache = user_cache_dir(major) / "vst"
    if user_vst_cache.is_dir():
        for f in user_vst_cache.iterdir():
            if f.is_file():
                shutil.copy2(f, cache_dir / "vst" / f.name)
    bundles = [b for f in folders for b in vst3_bundles(f)]
    if bundles:
        scanner = find_vst3_scanner(exe)
        if scanner is None:
            warnings.append("scanner VST3 d'Ardour introuvable : les VST3 de --plugin-path "
                            "ne seront pas vus")
        else:
            run_env = dict(os.environ, **env)
            if not sys.platform.startswith("win"):
                run_env["LD_LIBRARY_PATH"] = os.pathsep.join(
                    x for x in (str(scanner.parent), os.environ.get("LD_LIBRARY_PATH", "")) if x)
            for b in bundles:
                proc = subprocess.run([str(scanner), "-q", "-f", str(b)], capture_output=True,
                                      env=run_env, timeout=300)
                if proc.returncode != 0:
                    warnings.append(f"scanner VST3 d'Ardour : echec sur {b}")
    lv2 = [str(f) for f in folders if any(f.glob("*.lv2"))]
    if lv2:
        if sys.platform.startswith("win"):
            default = [os.path.expandvars(r"%APPDATA%\LV2"), os.path.expandvars(r"%COMMONPROGRAMFILES%\LV2")]
        else:
            default = [str(Path.home() / ".lv2"), "/usr/local/lib/lv2", "/usr/lib/lv2"]
        current = os.environ.get("LV2_PATH", "")
        env["LV2_PATH"] = os.pathsep.join(lv2 + ([current] if current else default))
    LUA_ENV.clear()
    LUA_ENV.update(env)
    return warnings


def add_recent(exe: str, name: str, path: Path) -> None:
    """Put the converted session at the top of Ardour's recent sessions."""
    rec = recent_file(exe)
    try:
        lines = rec.read_text(encoding="utf-8").splitlines() if rec.is_file() else []
        pairs = [(lines[k], lines[k + 1]) for k in range(0, len(lines) - 1, 2)]
        pairs = [(name, str(path))] + [pr for pr in pairs if pr[1] != str(path)]
        rec.parent.mkdir(parents=True, exist_ok=True)
        rec.write_text("".join(f"{a}\n{b}\n" for a, b in pairs[:10]), encoding="utf-8")
    except OSError:
        pass


def run_lua(exe: str, script: str, workdir: Path, timeout: int = 600,
            with_stderr: bool = False) -> list[str]:
    """Run a Lua script; return its output lines. Raise on an ERROR line.

    Ardour's recent sessions file is restored afterwards.
    """
    path = workdir / "flp2ardour_script.lua"
    path.write_text(script, encoding="utf-8")
    rec = recent_file(exe)
    saved = rec.read_bytes() if rec.is_file() else None
    try:
        proc = subprocess.run([exe, str(path)], capture_output=True, timeout=timeout,
                              cwd=str(workdir), env=dict(os.environ, **LUA_ENV))
    except subprocess.TimeoutExpired as exc:
        raise ArdourError(f"ardour-lua did not finish within {timeout} s") from exc
    finally:
        try:
            if saved is not None:
                rec.write_bytes(saved)
            elif rec.is_file():
                rec.unlink()
        except OSError:
            pass
    out = proc.stdout.decode("utf-8", "replace").splitlines()
    err = proc.stderr.decode("utf-8", "replace").splitlines()
    lines = out + err
    errors = [ln for ln in lines if ln.startswith("ERROR") or ln.startswith("Error:")]
    if errors or "DONE" not in out:
        tail = "\n".join((errors or lines)[-15:])
        raise ArdourError(f"ardour-lua failed (code {proc.returncode}):\n{tail}\n"
                          f"(script kept: {path})")
    try:
        path.unlink()
    except OSError:
        pass
    return lines if with_stderr else out


LUA_HEADER = """\
local function say(...) print(...) io.stdout:flush() end
if not AudioEngine:set_backend("None (Dummy)", "", "") then
  say("ERROR no dummy audio backend") return
end
"""


@dataclass
class ArdourPlugin:
    type: int
    name: str
    uid: str
    instrument: bool

    @property
    def type_name(self) -> str:
        return PLUGIN_TYPE_NAMES.get(self.type, str(self.type))


def list_plugins(exe: str) -> list[ArdourPlugin]:
    """Plugins Ardour can load (needs a session: a temporary one is made)."""
    with tempfile.TemporaryDirectory(prefix="flp2ardour_") as tmp:
        sess = Path(tmp) / "probe"
        script = LUA_HEADER + f"""
local s = create_session({lua_str(str(sess))}, "probe", 48000)
if not s then say("ERROR cannot create a session") return end
for p in ARDOUR.LuaAPI.list_plugins():iter() do
  say(string.format("PLUGIN\\t%d\\t%s\\t%s\\t%s", p.type, p.name, p.unique_id,
                    p:is_instrument() and "1" or "0"))
end
close_session()
say("DONE")
"""
        lines = run_lua(exe, script, Path(tmp))
    seen = set()
    plugins = []
    for line in lines:
        if not line.startswith("PLUGIN\t"):
            continue
        parts = line.split("\t")
        if len(parts) < 5:
            continue
        key = (parts[1], parts[3])
        if key in seen:
            continue
        seen.add(key)
        plugins.append(ArdourPlugin(int(parts[1]), parts[2], parts[3], parts[4] == "1"))
    return plugins
