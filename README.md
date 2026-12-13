# flp2ardour

Converts an **FL Studio 21** project (`.flp`, or the `.zip` made by *File > Export > Project
data files*) into an **Ardour** session, replacing FL's native effects with free, open-source
plugins. Python 3.9+, no dependency; Windows and Linux (macOS untested).

Independent project, not affiliated with Image-Line. FL Studio and Fruity are trademarks of
Image-Line. The undocumented FLP format is read, for interoperability, from the descriptions
published by PyFLP and FLPKit.

Full documentation (in French): [LISEZMOI.md](LISEZMOI.md).

## Requirements

- **Ardour 8 or later**, with its Lua interpreter `ardourN-lua` (`ardour8-lua.exe` in
  `C:\Program Files\Ardour8\bin` on Windows). It is found automatically, or give it with
  `--ardour-lua`. The session is created by Ardour's own code, so it always matches the
  installed version.
- **ffmpeg** (optional): MP3, FLAC, OGG samples and good resampling. Without it, WAV only.
- Free plugins: the report says which ones are missing and where to get them (project pages,
  for the current platform).

## Usage

```
python flp2ardour.py MyProject.flp -o ~/Sessions/MyProject --samples ~/Samples
python flp2ardour.py MyProject.zip -o ~/Sessions/MyProject     (samples inside the zip)
python flp2ardour.py MyProject.flp --dry-run                    (report only)
python flp2ardour.py --list-plugins                             (plugins Ardour sees)
```

Useful options: `--samples DIR` (where to look for samples whose original path is missing),
`--fl-data VAR=DIR` (value of an FL path variable such as `%FLStudioFactoryData%`),
`--plugin-path DIR` (plugins installed outside Ardour's folders, used for this conversion only;
Ardour's configuration is not changed), `--arrangement N`, `--rate 48000`, `--no-recent`.

A report (`flp2ardour_rapport.txt` in the session, also printed) lists the plugins to install,
the plugins installed but not seen by Ardour, what was not converted and the warnings. The
session is read back by Ardour after it is written; the exit code is 3 if something is missing.

## What is converted

- Tempo, time signatures, markers; tempo automation (one tempo per beat).
- Sampler channels and audio clips → audio tracks (pitch by resampling, velocity as gain);
  factory samples stored as Ogg Vorbis inside WAV are decoded.
- Generator channels → MIDI tracks, one region per pattern clip.
- Third-party plugins (Fruity Wrapper) → the same plugin if Ardour finds it; **VST3 settings are
  carried over** (the plugin state saved by FL is loaded by Ardour).
- Mixer inserts → buses (gain, pan, mute, routing, aux sends).
- Native effects → an installed free equivalent (EQ, compressor, reverb, delay…), or a message.
- Automation clips → Ardour automation (track and bus gain and pan, sends, master volume,
  third-party plugin parameters), with FL's curve shapes.

Not converted (listed in the report): native FL synths (MIDI notes kept, placeholder synth),
VST2 plugin settings, native effect settings, Patcher contents, fine tuning and slides, sampler
envelopes and filters, LFOs of automation clips.

## Tests

```
python -m unittest discover -s tests -v
```

A synthetic FL 21 project is written by `tests/flp_writer.py`; the end-to-end test needs
`ardourN-lua` and is skipped without it.

## License

GPL 3.0 or later, see [LICENSE](LICENSE).
