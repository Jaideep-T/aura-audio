<div align="center">

<img src="app_logo.png" alt="AURA AUDIO emblem" width="128" height="128">

# AURA AUDIO

**A dark-mode audiophile music player for Windows**

For 64-bit Windows · gapless playback with 32-bit floating-point audio · Studio Pro 11-band EQ · synced lyrics · Subsonic & internet radio

![Platform](https://img.shields.io/badge/platform-Windows%2010%20%7C%2011%20x64-0B0E14?style=flat-square)
![Python](https://img.shields.io/badge/python-3.11%20%E2%80%93%203.13-3B82F6?style=flat-square)
![UI](https://img.shields.io/badge/UI-Qt%206%20%28PySide6%29-00E5FF?style=flat-square)
![Version](https://img.shields.io/badge/version-3.0.0-F8FAFC?style=flat-square)
[![License: MIT](https://img.shields.io/badge/license-MIT-242C3A?style=flat-square)](LICENSE)

Made by **Jaideep**

</div>

---

AURA AUDIO is a native Windows desktop music player written in Python with Qt 6. It decodes with FFmpeg, processes
audio in 32-bit float and plays through WASAPI, with gapless playback, crossfades, ReplayGain and a parametric
equalizer. The interface is dark by default and takes its accent colors from the cover of the playing track.

Up to version 2 the program was called **AuraPlay**.

## Download

Get **`AuraAudio_Setup.exe`** from the [latest release](../../releases/latest), run it and follow the wizard.

- Windows 10 or 11, 64-bit. A per-user install doesn't need administrator rights.
- The installer isn't code-signed, so Windows SmartScreen may warn you. Click **More info → Run anyway**.
- Prefer to check the code first? Everything the installer contains is built from this repository. See
  [Build the Windows app](#build-the-windows-app).

## Contents

- [Download](#download)
- [Features](#features)
- [Supported formats](#supported-formats)
- [Keyboard shortcuts](#keyboard-shortcuts)
- [Run from source](#run-from-source)
- [Build the Windows app](#build-the-windows-app)
- [Build the installer](#build-the-installer)
- [Where your data lives](#where-your-data-lives)
- [Project structure](#project-structure)
- [Tests](#tests)
- [Tips and troubleshooting](#tips-and-troubleshooting)
- [Acknowledgements](#acknowledgements)
- [License](#license)

## Features

### Playback and audio engine
- **Signal path:** FFmpeg (PyAV) decoding, a 32-bit float DSP chain (NumPy / SciPy), and output through PortAudio on WASAPI.
- **Gapless playback**, or a crossfade of up to 10 s with an equal-power curve. Pause and stop fade instead of cutting off.
- **ReplayGain** in track or album mode, with preamp and clipping prevention.
- **Output picker:** *System Default (Auto-Follow Windows)* or any connected device.
  - Playback moves to a new output at the same position.
  - It follows a change of the Windows default within about 0.2 s.
  - If the output you picked is unplugged, the music falls back to the default and returns when that output is plugged in again.

### Studio Pro equalizer and DSP (`Ctrl+E`)
- **Parametric equalizer:** 11 bands from 31 Hz to 16 kHz plus a preamp. You can use the faders or drag the points of the response curve.
- **Dials** for Q, sub-bass, stereo width, headphone crossfeed and ReplayGain trim.
- **`ENABLE DSP`:** compare against the untouched signal without a click in the audio.
- **Presets:** 12 built in, and you can save your own.

### Interface
- **Four themes:** Adaptive Obsidian, Pure OLED Black, Frosted Slate and Clean Daylight. Accent colors follow the album art.
- **Now Playing header:** cover, an audio spec badge (e.g. `FLAC 24-bit / 96kHz • 2840 kbps`), transport, shuffle, four repeat modes, volume and output.
- **Waveform seek bar** with a time bubble. Waveforms are analyzed in the background and cached.
- **Visualizer** at 60 fps: frequency bars with peak hold, oscilloscope, minimal pulse, or off.
- **Stage mode** (`F11`): full-screen, full-resolution cover with an ambient glow, lyrics that move with the song, and a transport bar that hides itself.
- **Mini-player** (`Ctrl+M`): a floating pill with a progress ring that can stay on top of other windows.
- **Command palette** (`Ctrl+K`): fuzzy search over tracks, artists, albums, playlists, EQ presets, themes and commands.

### Library
- **Background scanning:** a multi-threaded scanner and a folder watcher keep the library current.
- **List or album grid** (`Ctrl+G`), with grouping by artist, album artist, genre, year or folder.
- **Search filters:** `artist:`, `album:`, `genre:`, `format:`, `title:` and `year:`.
- **Batch tag editor** with MusicBrainz lookup and cover handling.
- **Album Cover Manager:** finds albums without art and fetches it from the Cover Art Archive or a local image.
- **Better covers:** if a track's cover is missing or smaller than 300 px, a larger one is looked up online. Your files are never changed.

### Lyrics and context
- **Lyrics sources:** embedded tags, `.lrc` sidecar files, or LRCLIB.
- **Synced lyrics:** the current line is highlighted, and you can double-click a line to seek to it.
- **Lyric editor:** saves to the tag or to a `.lrc` file.
- **Context panel:** a large cover, technical details and the artist's Wikipedia bio.

### Playlists and discovery
- **Playlist tabs** with sortable, reorderable columns and in-place star ratings.
- **Drag and drop** from Windows Explorer anywhere on the window. Your files always stay where they are.
- **Import and export** M3U, M3U8, PLS and XSPF.
- **Smart playlists** built from templates: Top Rated, Recently Added, Most Played, Bitrate > 320 kbps and more.
- **Auto-mixes** built from your own tags, ratings and history: *Similar Vibe*, *Forgotten Favorites* and *Lossless Showcase*.
- **Insights:** listening time, top artists and albums, most-played tracks, and the library's format breakdown.

### Streaming
- **Subsonic API:** Navidrome, Airsonic and Gonic, with salted-token authentication.
- **Internet radio** from `.m3u` / `.pls` links or direct MP3, AAC and FLAC streams.
- **Scrobbling** to Last.fm and ListenBrainz, with an offline queue that retries later.

### Windows integration
- **System tray** with minimize-to-tray, plus global media keys (Play/Pause, Next, Previous, Stop).
- **Track notifications:** off, only while in the tray, or always.
- **Single instance:** files opened from Explorer go to the window that is already open.
- **File associations** (optional, set up by the installer): `.mp3`, `.flac`, `.wav`, `.ogg` and `.m4a`.
- **Diagnostic log viewer** (Help → View Logs) with level filters. Login tokens are masked.

## Supported formats

| Kind | Formats |
|------|---------|
| Lossless | FLAC, WAV, AIFF, ALAC (M4A), WavPack, APE |
| Lossy | MP3, AAC (M4A), OGG Vorbis, Opus, WMA |
| Network | Internet radio (`.m3u`, `.pls`, direct streams), Subsonic servers |
| Playlists | M3U, M3U8, PLS, XSPF |

## Keyboard shortcuts

Every shortcut can be changed in **Settings → Keyboard Shortcuts**. If the new keys are already taken, you can reassign
them, swap the two commands, or cancel. Single keys such as `Space`, `M` and the arrow keys never get in the way of typing in
search boxes, the tag editor or the command palette.

**Playback**

| Keys | Action |
|------|--------|
| `Space` | Play / pause |
| `Ctrl+Right` or `N` | Next track |
| `Ctrl+Left` or `P` | Previous track |
| `Ctrl+S` | Stop |
| `Right` / `Left` | Seek 5 s forward / back |
| `Up` / `Down` | Volume up / down |
| `M` / `S` / `R` | Mute / shuffle / cycle repeat mode |
| `Ctrl+Shift+1` / `2` / `3` | Auto-mix: Similar Vibe / Forgotten Favorites / Lossless Showcase |

**Views**

| Keys | Action |
|------|--------|
| `Ctrl+K` | Command palette |
| `F11` | Full-screen stage mode (`Esc` also leaves) |
| `Ctrl+M` | Mini-player |
| `Ctrl+E` | Studio Pro equalizer |
| `Ctrl+F` | Search the library |
| `Alt+1` … `Alt+6` | Now Playing, Library, Playlists, Files, Streaming, Insights |
| `Ctrl+G` | Library: list / album grid |
| `Ctrl+J` | Jump to the playing track |
| `Ctrl+B` | Next visualizer style |
| `Ctrl+Shift+T` | Next theme |
| `Ctrl+,` | Settings |
| `Ctrl+Q` | Quit |

**Library and playlists**

| Keys | Action |
|------|--------|
| `Ctrl+O` | Add a music folder to the library |
| `F5` | Rescan the library |
| `F2` | Edit tags of the selected tracks |
| `Ctrl+Shift+C` | Album Cover Manager |
| `Ctrl+Shift+F` / `Ctrl+Shift+O` | Add files / a folder to the playlist |
| `Ctrl+N` | New playlist |
| `Ctrl+Shift+S` | Save playlist as |
| `Ctrl+Shift+Delete` | Clear the playlist (asks first) |

Diagnostic Logs, Add Stream URL, Import Playlist, DSP On/Off and Choose Audio Output have no keys by default. You can
assign them in the same settings tab.

## Run from source

**Requirements:** Windows 10 or 11 (64-bit) and **Python 3.11, 3.12 or 3.13 (64-bit)** from
[python.org](https://www.python.org/downloads/). During Python setup, tick **"Add python.exe to PATH"**. All libraries
install from pip, and you don't need to download any DLLs: PyAV includes FFmpeg and sounddevice includes PortAudio.

Clone or download this repository, open a terminal in its folder and run:

```bat
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
python main.py
```

On first start, drop a music folder on the welcome card or click it to pick one; the scan runs in the background.
You can also open files or folders directly:

```bat
python main.py "D:\Music\Some Album"
```

## Build the Windows app

Double-click **`build.bat`**, or run it from a terminal. It will:

1. Create `venv\` if it doesn't exist and install `requirements.txt`.
2. Render `app.ico` and `app_logo.png` with `icon_generator.py`.
3. Build `dist\AuraAudio\AuraAudio.exe` with PyInstaller (`--windowed --onedir`, with the app icon and version info).
4. Remove the parts of Qt the program never uses.

Ship the whole `dist\AuraAudio` folder, not just the exe. If a copy of the app is running from `dist`, quit it first (tray
icon → Quit). The script stops and tells you if the exe is in use.

## Build the installer

1. Install **Inno Setup 6.5.2 or newer** from [jrsoftware.org](https://jrsoftware.org/isdl.php), or with
   `winget install JRSoftware.InnoSetup`. Versions before 6.5.2 can't read the PNG image used in the wizard.
2. Run `build.bat` first, so that `dist\AuraAudio` exists.
3. Compile `installer.iss`, either in the Inno Setup Compiler (**Compile**, `Ctrl+F9`) or from the command line:

   ```bat
   "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" installer.iss
   ```

   For a per-user install of Inno Setup, the compiler is `%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe`.

The result is **`Output\AuraAudio_Setup.exe`**. It provides:

- A Start menu entry and an optional desktop shortcut.
- Optional file associations. Windows may still ask you to confirm the default app.
- A per-user or all-users install. An all-users install doesn't replace the PC-wide default player.
- An in-place update of an earlier AuraPlay or AURA AUDIO install.
- An uninstaller that can also remove your library data if you choose.

## Where your data lives

| What | Where |
|------|-------|
| Library, playlists, settings | `%APPDATA%\AuraPlay\library.db` (the folder keeps its pre-3.0 name so existing libraries carry over) |
| Online covers and icon cache | `%APPDATA%\AuraPlay\cache\` (safe to delete) |
| Diagnostic log | `%LOCALAPPDATA%\AuraAudio\logs\aura_audio.log` (rotated, up to 3 older files of 2 MB) |

Your music files are never changed unless you edit their tags, lyrics or covers yourself.

## Project structure

| Area | Files |
|------|-------|
| Entry point | `main.py` (single-instance lock, start-up), `brand.py` (name, version, author), `logger.py` |
| Audio | `audio_engine.py` (decoding, gapless, crossfade, ReplayGain, output), `dsp.py` (EQ and effects), `audio_devices.py` |
| Library and data | `database.py` (SQLite), `scanner.py`, `tagging.py` (mutagen), `playlist_io.py`, `automix.py`, `cover_art.py`, `color_engine.py` |
| Online services | `lyrics_and_meta.py` (LRCLIB, MusicBrainz, Cover Art Archive, Wikipedia, scrobblers), `subsonic_client.py` |
| Main window | `ui_main.py`, `ui_shell.py` (top bar, Now Playing header), `ui_widgets.py`, `styles.py` (themes, painted icons) |
| Views and dialogs | `ui_album_grid.py`, `ui_stage.py`, `ui_miniplayer.py`, `ui_command_palette.py`, `ui_context_lyrics.py`, `ui_insights.py`, `ui_equalizer.py`, `ui_tag_editor.py`, `ui_cover_manager.py`, `ui_smart_playlist.py`, `ui_settings.py`, `ui_shortcuts.py`, `ui_about.py`, `ui_logs.py` |
| Shortcuts | `shortcuts.py`: every command and its default keys, in one place |
| Branding | `icon_generator.py`: draws the emblem and writes `app.ico` and `app_logo.png` |
| Build | `build.bat`, `version_info.txt`, `installer.iss`, `requirements.txt` |

## Tests

The scripts in `tests\` are standalone; run each one with the project's Python, for example:

```bat
venv\Scripts\python.exe tests\shelltest.py
```

- `shelltest.py` and `uitest.py` run the interface offscreen on a temporary profile with generated music. They cover the
  header, About dialog, shortcuts, album grid, Studio Pro panel and stage mode.
- `dsptest.py` checks the DSP chain on synthetic audio. `devicetest.py` checks output switching, partly with simulated devices.
- `exetest.py`, `exetest2.py` and `exequit.py` test the packaged `dist\AuraAudio\AuraAudio.exe`, so run `build.bat` first.
- `realtest.py` reads a real music library (read-only). Set `ROOT` at the top of the file to your music folder.

## Tips and troubleshooting

- **Gapless vs crossfade:** a crossfade of 0 s gives sample-accurate gapless playback.
- **Search syntax:** `artist:"Pink Floyd" format:flac year:197` combines filters. Plain words match title, artist, album and genre.
- **Media keys don't respond:** another app (Spotify, for example) may own them; the status bar says so. Close that app, then
  turn the media keys off and on in Settings → Keyboard Shortcuts.
- **Last.fm:** create an API account, enter the key and secret with your login, then click **Authenticate**. Only the
  session key is stored, not your password.
- **Subsonic:** the server password is kept in the local settings database so the app can reconnect.
- **Something went wrong?** Open Help → View Logs, or the log file listed above.
- **Old icon after an update:** Windows caches icons. Run `ie4uinit.exe -ClearIconCache` and press `F5` in the folder, or sign
  out and back in.

## Acknowledgements

Built with [Qt 6 / PySide6](https://doc.qt.io/qtforpython-6/), [PyAV](https://github.com/PyAV-Org/PyAV) (FFmpeg),
[python-sounddevice](https://github.com/spatialaudio/python-sounddevice) (PortAudio), [NumPy](https://numpy.org/),
[SciPy](https://scipy.org/), [mutagen](https://github.com/quodlibet/mutagen), [Pillow](https://python-pillow.org/),
[Requests](https://requests.readthedocs.io/), [PyInstaller](https://pyinstaller.org/) and
[Inno Setup](https://jrsoftware.org/isinfo.php).

Online data from [LRCLIB](https://lrclib.net/), [MusicBrainz](https://musicbrainz.org/),
[Cover Art Archive](https://coverartarchive.org/) and [Wikipedia](https://www.wikipedia.org/); scrobbling to
[Last.fm](https://www.last.fm/) and [ListenBrainz](https://listenbrainz.org/).

## License

AURA AUDIO is released under the [MIT License](LICENSE). Copyright © 2026 Jaideep.

The license covers AURA AUDIO's own source code. The libraries listed above, some of which are bundled inside the built
app and installer, keep their own licenses. For example, Qt for Python (PySide6) is available under the LGPLv3.

---

<div align="center">

**AURA AUDIO** · Made by **Jaideep**

</div>
