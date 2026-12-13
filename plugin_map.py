"""Open-source equivalents of FL Studio plugins.

Each FL plugin maps to a role (equalizer, reverb...). A role lists candidate
open-source plugins, preferred first; the first one Ardour knows is used. When
none of them is installed, the converter says which project to install (its
source code and releases), choosing one that exists for the current system,
and falls back on a plugin shipped with Ardour (ACE) when there is one.

Candidates are matched against the plugins Ardour lists (name or unique id,
regular expressions, case ignored), so LV2 and VST3 builds both match.
Settings are never converted: the FL plugin states are not documented.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

ALL = ("linux", "windows", "macos")


@dataclass(frozen=True)
class SourceProject:
    name: str
    url: str
    platforms: tuple[str, ...]
    note: str = ""


PROJECTS = {
    "ardour": SourceProject("Ardour (greffons ACE)", "fourni avec Ardour", ALL),
    "zam": SourceProject("ZAM Plugins", "https://github.com/zamaudio/zam-plugins", ALL),
    "dragonfly": SourceProject("Dragonfly Reverb", "https://github.com/michaelwillis/dragonfly-reverb",
                               ALL),
    "lsp": SourceProject("LSP Plugins", "https://github.com/lsp-plugins/lsp-plugins", ("linux",),
                         "pas de version Windows"),
    "calf": SourceProject("Calf Studio Gear", "https://github.com/calf-studio-gear/calf", ("linux",),
                          "Linux seulement"),
    "x42": SourceProject("x42-plugins", "https://github.com/x42/x42-plugins", ("linux", "macos"),
                         "Windows : compiler les sources (MinGW) ou binaires de x42-plugins.com"),
    "carla": SourceProject("Carla", "https://github.com/falkTX/Carla", ALL),
    "gate12": SourceProject("Gate-12", "https://github.com/tiagolr/gate12", ALL),
    "time12": SourceProject("Time-12", "https://github.com/tiagolr/time12", ALL),
    "brimstone": SourceProject("Brimstone Maximizer",
                               "https://github.com/tterraz-vibe-audio/brimstone_maximizer",
                               ("linux", "windows"), "VST3"),
    "tinplate": SourceProject("Tinplate Reverb", "https://github.com/tterraz-vibe-audio/tinplate_reverb",
                              ("linux", "windows"), "VST3"),
}


@dataclass(frozen=True)
class Candidate:
    label: str
    project: str
    patterns: tuple[str, ...]

    def matches(self, name: str, uid: str) -> bool:
        return any(re.search(p, name, re.I) or re.search(p, uid, re.I) for p in self.patterns)


def _lv2(label: str, project: str, uri: str, *names: str) -> Candidate:
    pats = ["^" + re.escape(uri) + "$"] + ["^" + re.escape(n) + "$" for n in names or (label,)]
    return Candidate(label, project, tuple(pats))


def _lsp(label: str, slug: str) -> Candidate:
    return _lv2(label, "lsp", "http://lsp-plug.in/plugins/lv2/" + slug, label)


def _calf(label: str, slug: str) -> Candidate:
    return _lv2(label, "calf", "http://calf.sourceforge.net/plugins/" + slug, label)


def _zam(slug: str) -> Candidate:
    return _lv2(slug, "zam", "urn:zamaudio:" + slug, slug)


ACE_EQ = _lv2("ACE EQ", "ardour", "urn:ardour:a-eq")
ACE_COMP = _lv2("ACE Compressor (stereo)", "ardour", "urn:ardour:a-comp#stereo")
ACE_DELAY = _lv2("ACE Delay", "ardour", "urn:ardour:a-delay")
ACE_REVERB = _lv2("ACE Reverb", "ardour", "urn:ardour:a-reverb")
ACE_FILTER = Candidate("ACE High/Low Pass Filter", "ardour", (r"^ACE High/Low Pass Filter$",))
ACE_AMP = Candidate("ACE Amplifier", "ardour", (r"^ACE Amplifier$",))
ACE_MUTE = Candidate("ACE Mute", "ardour", (r"^ACE Mute$",))

X42_EQ = Candidate("x42-eq (fil4)", "x42", (r"^http://gareus\.org/oss/lv2/fil4#stereo$", r"^x42-eq"))
X42_DPL = Candidate("x42-dpl (Digital Peak Limiter)", "x42",
                    (r"^http://gareus\.org/oss/lv2/dpl#stereo$", r"^x42-dpl"))
X42_DARC = Candidate("x42-darc (compressor)", "x42",
                     (r"^http://gareus\.org/oss/lv2/darc#stereo$", r"^x42-darc"))
X42_AUTOTUNE = Candidate("x42-autotune (fat1)", "x42",
                         (r"^http://gareus\.org/oss/lv2/fat1$", r"^x42-autotune"))
X42_CONVOLVER = Candidate("x42-convolver (zeroconvolv)", "x42",
                          (r"^http://gareus\.org/oss/lv2/zeroconvolv#Stereo$", r"^x42-convolver"))
X42_BALANCE = Candidate("x42-balance", "x42", (r"^http://gareus\.org/oss/lv2/balance$",
                                               r"^x42-.*balance"))

DRAGONFLY_ROOM = _lv2("Dragonfly Room Reverb", "dragonfly", "urn:dragonfly:room")
DRAGONFLY_HALL = _lv2("Dragonfly Hall Reverb", "dragonfly",
                      "https://github.com/michaelwillis/dragonfly-reverb")
DRAGONFLY_PLATE = _lv2("Dragonfly Plate Reverb", "dragonfly", "urn:dragonfly:plate")

CARLA_PATCHBAY = Candidate("Carla-Patchbay", "carla",
                           (r"^http://kxstudio\.sf\.net/carla/plugins/carlapatchbay$",
                            r"^Carla-?Patchbay"))
GATE12 = Candidate("Gate-12", "gate12", (r"^gate-?12",))
TIME12 = Candidate("Time-12", "time12", (r"^time-?12",))
BRIMSTONE = Candidate("Brimstone Maximizer", "brimstone", (r"^Brimstone",))
TINPLATE = Candidate("Tinplate Reverb", "tinplate", (r"^Tinplate",))


@dataclass(frozen=True)
class Role:
    description: str
    candidates: tuple[Candidate, ...]
    note: str = ""


ROLES = {
    "eq": Role("egaliseur parametrique",
               (_lsp("LSP Parametric Equalizer x8 Stereo", "para_equalizer_x8_stereo"), X42_EQ,
                _calf("Calf Equalizer 8 Band", "Equalizer8Band"), _zam("ZamEQ2"), ACE_EQ)),
    "graphic_eq": Role("egaliseur graphique",
                       (_zam("ZamGEQ31"), _calf("Calf Equalizer 12 Band", "Equalizer12Band"),
                        ACE_EQ)),
    "compressor": Role("compresseur",
                       (_lsp("LSP Compressor Stereo", "compressor_stereo"), _zam("ZamCompX2"),
                        _calf("Calf Compressor", "Compressor"), X42_DARC, ACE_COMP)),
    "limiter": Role("limiteur",
                    (_lsp("LSP Limiter Stereo", "limiter_stereo"), _zam("ZaMaximX2"), X42_DPL,
                     _calf("Calf Limiter", "Limiter"), BRIMSTONE),
                    "Fruity Limiter devient un limiteur (son mode COMP n'est pas lu)"),
    "multiband": Role("compresseur multibande",
                      (_lsp("LSP Multiband Compressor Stereo", "mb_compressor_stereo"),
                       _zam("ZaMultiCompX2"),
                       _calf("Calf Multiband Compressor", "MultibandCompressor"))),
    "ott": Role("compresseur multibande montant et descendant (OTT)",
                (_lsp("LSP GOTT Compressor Stereo", "gott_compressor_stereo"),
                 _zam("ZaMultiCompX2"),
                 _calf("Calf Multiband Compressor", "MultibandCompressor"))),
    "reverb": Role("reverberation algorithmique",
                   (DRAGONFLY_ROOM, DRAGONFLY_HALL, _zam("ZamVerb"), _calf("Calf Reverb", "Reverb"),
                    TINPLATE, ACE_REVERB)),
    "convolver": Role("reverberation a convolution",
                      (_lsp("LSP Impulse Reverb Stereo", "impulse_reverb_stereo"), X42_CONVOLVER),
                      "la reponse impulsionnelle est a recharger a la main"),
    "delay": Role("delay",
                  (_zam("ZamDelay"), _calf("Calf Vintage Delay", "VintageDelay"),
                   _lsp("LSP Artistic Delay Stereo", "art_delay_stereo"), ACE_DELAY)),
    "distortion": Role("distorsion, saturation",
                       (_calf("Calf Saturator", "Saturator"), _zam("ZamTube"), _zam("ZamAutoSat"))),
    "clipper": Role("ecreteur doux",
                    (_lsp("LSP Clipper Stereo", "clipper_stereo"), _zam("ZamAutoSat"),
                     _calf("Calf Saturator", "Saturator"))),
    "chorus": Role("chorus", (_calf("Calf Multi Chorus", "MultiChorus"),)),
    "flanger": Role("flanger", (_lsp("LSP Flanger Stereo", "flanger_stereo"),
                                _calf("Calf Flanger", "Flanger"))),
    "phaser": Role("phaser", (_calf("Calf Phaser", "Phaser"),)),
    "filter": Role("filtre", (_lsp("LSP Filter Stereo", "filter_stereo"), _calf("Calf Filter", "Filter"),
                              ACE_FILTER)),
    "stereo": Role("largeur stereo", (_calf("Calf Stereo Tools", "StereoTools"),
                                    _calf("Calf Haas Stereo Enhancer", "HaasEnhancer"))),
    "balance": Role("gain et balance", (X42_BALANCE, _calf("Calf Stereo Tools", "StereoTools"),
                                         ACE_AMP)),
    "vocoder": Role("vocoder", (_calf("Calf Vocoder", "Vocoder"),),
                    "le routage du modulateur est a refaire a la main"),
    "pitch": Role("correction de hauteur", (X42_AUTOTUNE,)),
    "gross_beat": Role("decoupe du volume et du temps", (GATE12, TIME12),
                       "Gate-12 couvre la partie volume de Gross Beat, Time-12 la partie temps"),
    "transient": Role("transitoires", (_calf("Calf Transient Designer", "TransientDesigner"),)),
    "bass": Role("renfort de basses", (_calf("Calf Bass Enhancer", "BassEnhancer"),)),
    "mute": Role("mute", (ACE_MUTE,)),
    "patcher": Role("hote de greffons avec graphe de connexions", (CARLA_PATCHBAY,),
                    "le contenu du Patcher est liste, pas reconstruit"),
}

# FL Studio internal plugin names (event 201), lower case.
FL_EFFECTS = {
    "fruity parametric eq 2": "eq",
    "fruity parametric eq": "eq",
    "equo": "eq",
    "fruity 7 band eq": "graphic_eq",
    "fruity compressor": "compressor",
    "fruity multiband compressor": "multiband",
    "fruity limiter": "limiter",
    "maximus": "multiband",
    "soundgoodizer": "multiband",
    "fruity reeverb 2": "reverb",
    "fruity reeverb": "reverb",
    "fruity convolver": "convolver",
    "fruity delay 3": "delay",
    "fruity delay 2": "delay",
    "fruity delay": "delay",
    "fruity delay bank": "delay",
    "fruity blood overdrive": "distortion",
    "fruity fast dist": "distortion",
    "fruity waveshaper": "distortion",
    "fruity squeeze": "distortion",
    "distructor": "distortion",
    "hardcore": "distortion",
    "fruity soft clipper": "clipper",
    "fruity chorus": "chorus",
    "fruity flanger": "flanger",
    "fruity flangus": "flanger",
    "fruity phaser": "phaser",
    "fruity filter": "filter",
    "fruity free filter": "filter",
    "fruity fast lp": "filter",
    "fruity love philter": "filter",
    "fruity stereo enhancer": "stereo",
    "fruity stereo shaper": "stereo",
    "fruity balance": "balance",
    "fruity vocoder": "vocoder",
    "vocodex": "vocoder",
    "pitcher": "pitch",
    "gross beat": "gross_beat",
    "transient processor": "transient",
    "fruity bass boost": "bass",
    "fruity mute 2": "mute",
    "patcher": "patcher",
}

# Well-known free (not open) third-party plugins with an open equivalent.
THIRD_PARTY = {
    "ott": "ott",
}

# Plugins with nothing to convert (display, notes, controllers).
FL_IGNORED = {
    "fruity notebook 2", "fruity notebook", "fruity html notebook", "wave candy",
    "fruity spectroman", "fruity db meter", "fruity big clock", "fruity scope",
    "fruity peak controller", "fruity formula controller", "fruity x-y controller",
    "fruity envelope controller", "fruity keyboard controller", "control surface",
    "fruity lsd", "edison", "fruity center", "fruity send", "fruity phase inverter",
}

IGNORED_REASON = {
    "fruity send": "envoi vers un autre insert : non reconstruit, ajouter un envoi auxiliaire dans Ardour",
    "edison": "editeur audio : rien a convertir",
    "fruity center": "suppression de la composante continue : inutile",
    "fruity phase inverter": "polarite : bouton de polarite du bus dans Ardour",
}


@dataclass
class Choice:
    """Outcome of the search for one FL plugin."""
    fl_name: str
    role: Role | None = None
    used: Candidate | None = None        # candidate found in Ardour
    used_entry: tuple | None = None      # (type, name, uid) from Ardour
    fallback: bool = False               # used is a fallback, not the preferred one
    missing: list[Candidate] = field(default_factory=list)
    ignored: str = ""                    # reason when nothing is to be done


def role_of(fl_name: str, vst_name: str = "") -> Role | None:
    key = fl_name.lower()
    if key == "fruity wrapper" and vst_name:
        rk = THIRD_PARTY.get(vst_name.lower())
        return ROLES[rk] if rk else None
    rk = FL_EFFECTS.get(key)
    return ROLES[rk] if rk else None


def best_for_platform(role: Role, platform: str) -> Candidate | None:
    """First candidate, other than the Ardour fallback, built for the platform."""
    for cand in role.candidates:
        proj = PROJECTS[cand.project]
        if cand.project != "ardour" and platform in proj.platforms:
            return cand
    return None
