#!/usr/bin/env python3
"""Convert an FL Studio 21 project (.flp, or the zip of "Export project data
files") into an Ardour session, with open-source plugins in place of FL's.

Needs Python 3.9+ and Ardour 8+ (its headless Lua interpreter ardourN-lua).
ffmpeg is optional (non-WAV samples, better resampling).
Works on Linux and Windows. See LISEZMOI.md.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from ardour_lua import (ArdourError, add_recent, find_ardour_lua, list_plugins,  # noqa: E402
                        use_plugin_dirs)
from audio_tools import find_ffmpeg  # noqa: E402
from converter import Converter, Options  # noqa: E402
from flp_reader import FlpError, read_flp  # noqa: E402
from plugin_search import installed_files  # noqa: E402
from session_builder import SessionWriter, track_summary  # noqa: E402


def say(text: str = "") -> None:
    print(text, flush=True)


def extract_zip(path: Path, dest: Path) -> Path:
    """Extract a zipped FL project safely; return the .flp inside."""
    with zipfile.ZipFile(path) as zf:
        root = dest.resolve()
        for info in zf.infolist():
            target = (dest / info.filename).resolve()
            if root not in target.parents and target != root:
                raise FlpError(f"unsafe path in the zip: {info.filename}")
        zf.extractall(dest)
    flps = sorted(dest.rglob("*.flp"), key=lambda p: (len(p.parts), p.name))
    if not flps:
        raise FlpError("no .flp file in the zip")
    return flps[0]


def parse_args(argv):
    ap = argparse.ArgumentParser(
        description="Convertit un projet FL Studio 21 en session Ardour (greffons libres).")
    ap.add_argument("project", type=Path, nargs="?", help="projet .flp, ou .zip exporte par FL "
                    "(File > Export > Project data files)")
    ap.add_argument("-o", "--output", type=Path,
                    help="dossier de la session Ardour a creer (ne doit pas exister)")
    ap.add_argument("--samples", type=Path, action="append", default=[],
                    help="dossier ou chercher les samples (repetable)")
    ap.add_argument("--fl-data", action="append", default=[], metavar="VARIABLE=DOSSIER",
                    help="dossier d'une variable de chemin de FL, par exemple "
                    "FLStudioFactoryData=\"C:\\Program Files\\Image-Line\\FL Studio 21\"")
    ap.add_argument("--arrangement", type=int, help="numero de l'arrangement (defaut : courant)")
    ap.add_argument("--rate", type=int, default=48000, help="frequence de la session (48000)")
    ap.add_argument("--ardour-lua", help="chemin de ardourN-lua (sinon cherche)")
    ap.add_argument("--ffmpeg", help="chemin de ffmpeg (sinon cherche ; facultatif)")
    ap.add_argument("--plugin-path", type=Path, action="append", default=[], metavar="DOSSIER",
                    help="dossier de greffons (VST3, LV2) hors des dossiers d'Ardour, vu "
                    "pour la conversion seulement (repetable)")
    ap.add_argument("--no-home-search", action="store_true",
                    help="ne pas chercher dans le dossier personnel les greffons non vus "
                    "par Ardour")
    ap.add_argument("--no-recent", action="store_true",
                    help="ne pas ajouter la session aux sessions recentes d'Ardour")
    ap.add_argument("--dry-run", action="store_true",
                    help="lire et faire le rapport sans creer la session")
    ap.add_argument("--list-plugins", action="store_true",
                    help="afficher les greffons vus par Ardour et quitter")
    return ap.parse_args(argv)


def default_fl_vars() -> dict[str, Path]:
    """FL Studio data folders, when FL is installed here (Windows, or Wine)."""
    out = {}
    roots = []
    if sys.platform.startswith("win"):
        import os
        roots.append(Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Image-Line")
        docs = Path.home() / "Documents" / "Image-Line"
    else:
        roots.append(Path.home() / ".wine" / "drive_c" / "Program Files" / "Image-Line")
        docs = Path.home() / ".wine" / "drive_c" / "users" / Path.home().name / "Documents" \
            / "Image-Line"
    for root in roots:
        for d in sorted(root.glob("FL Studio*"), reverse=True):
            out.setdefault("FLStudioFactoryData", d)
    if (docs / "FL Studio").is_dir():
        out["FLStudioUserData"] = docs / "FL Studio"
    return out


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    args = parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="flp2ardour_env_") as env_tmp:
        return run(args, Path(env_tmp))


def run(args, env_tmp: Path) -> int:
    try:
        exe = find_ardour_lua(args.ardour_lua)
    except ArdourError as exc:
        say(f"ERREUR : {exc}")
        return 2
    say(f"Ardour (Lua) : {exe}")
    env_warnings = []
    if args.plugin_path:
        bad = [d for d in args.plugin_path if not d.is_dir()]
        if bad:
            say(f"ERREUR : --plugin-path : dossier absent : {bad[0]}")
            return 2
        say("Greffons de --plugin-path (copie temporaire de la configuration d'Ardour)...")
        env_warnings = use_plugin_dirs(exe, [d.resolve() for d in args.plugin_path], env_tmp)
    try:
        plugins = list_plugins(exe)
    except ArdourError as exc:
        say(f"ERREUR : liste des greffons impossible : {exc}")
        return 2
    if args.list_plugins:
        for p in sorted(plugins, key=lambda p: (p.type_name, p.name.lower())):
            say(f"{p.type_name:5} {'instr.' if p.instrument else '      '} {p.name}  [{p.uid}]")
        return 0
    if args.project is None:
        say("ERREUR : donner le projet .flp ou .zip")
        return 2
    if not args.dry_run and args.output is None:
        say("ERREUR : donner le dossier de la session avec -o")
        return 2
    if args.output is not None and args.output.exists():
        say(f"ERREUR : {args.output} existe deja")
        return 2
    ffmpeg = find_ffmpeg(args.ffmpeg)
    say(f"ffmpeg : {ffmpeg or 'absent (samples WAV seulement, reechantillonnage simple)'}")
    fl_vars = default_fl_vars()
    for item in args.fl_data:
        if "=" not in item:
            say(f"ERREUR : --fl-data attend VARIABLE=DOSSIER : {item}")
            return 2
        key, value = item.split("=", 1)
        fl_vars[key.strip().strip("%")] = Path(value)

    with tempfile.TemporaryDirectory(prefix="flp2ardour_zip_") as tmp:
        flp = args.project
        try:
            if flp.suffix.lower() == ".zip":
                flp = extract_zip(flp, Path(tmp))
            project = read_flp(flp)
        except (OSError, FlpError, zipfile.BadZipFile) as exc:
            say(f"ERREUR : lecture de {args.project} : {exc}")
            return 1
        say(f"Projet : {flp.name}, FL Studio {project.version}")
        options = Options(arrangement=args.arrangement, search_dirs=args.samples, fl_vars=fl_vars,
                          plugin_dirs=args.plugin_path, search_home=not args.no_home_search)
        conv = Converter(project, plugins, options, flp.parent, installed_files(args.plugin_path))
        plan = conv.build(ffmpeg)
        plan.report.warnings += env_warnings
        if args.plugin_path:
            plan.report.notes.append(
                "greffons de --plugin-path : pour les entendre en ouvrant la session, ajouter "
                "ces dossiers dans Ardour (Preferences > Greffons) : " +
                ", ".join(str(d) for d in args.plugin_path))
        if args.dry_run:
            for t in plan.tracks:
                n = len(t.audio_regions) + len(t.midi_regions)
                say(f"  piste {t.name} ({t.kind}) : {n} region(s), sortie insert {t.output}")
            for idx, b in sorted(plan.buses.items()):
                say(f"  bus {b.name} : {', '.join(p.name for p in b.plugins) or 'sans effet'}")
            say()
            say(plan.report.text())
            return 0

        out = args.output.resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        name = out.name
        writer = SessionWriter(plan, out, name, args.rate, ffmpeg)
        try:
            say("Creation de la session...")
            writer.create(exe)
            say("Samples et fichiers MIDI...")
            writer.prepare_sources()
            expected = writer.write_xml()
            say("Verification (relecture par Ardour)...")
            problems = writer.verify(exe, expected)
        except ArdourError as exc:
            say(f"ERREUR : {exc}")
            return 1
        plan.report.warnings += problems
        if not args.no_recent:
            add_recent(exe, name, out)
        lines = ["Session : " + str(out / f"{name}.ardour"), ""]
        lines += track_summary(plan, writer.found, writer.route_names)
        lines += ["", plan.report.text()]
        text = "\n".join(lines) + "\n"
        (out / "flp2ardour_rapport.txt").write_text(text, encoding="utf-8")
        say()
        say(text)
        say(f"Rapport ecrit dans {out / 'flp2ardour_rapport.txt'}")
        return 3 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
