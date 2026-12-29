<p align="center">
  <img src="studio/assets/app-icon.png" width="100" alt="Snapphonic">
</p>
<h1 align="center">Snapphonic Studio</h1>
<p align="center">Play music with the motors of your Snapmaker U1.</p>

<p align="center">
  <a href="https://www.youtube.com/shorts/uI4mveJ8EAw"><img src="https://i.ytimg.com/vi/uI4mveJ8EAw/oardefault.jpg" width="300" alt="Watch a Snapmaker U1 play music with its motors"></a>
</p>
<p align="center"><a href="https://www.youtube.com/shorts/uI4mveJ8EAw"><b>▶ Hear it in 33 seconds</b></a> · <a href="https://www.youtube.com/watch?v=aVEuOqKTGH0">Full video</a></p>

> 🗳️ Snapphonic Studio is in the **Snapmaker Innovation Fund** community vote until January 3, 2027. If you like it, [vote for #45479](https://app.easypromosapp.com/p/3055899).

## Install

Open [Releases](https://github.com/DominikaJakubczyk/snapphonic/releases/latest) on the right side of this page and download the installer for Windows, Linux, macOS or Android.

## Pick a melody

Choose a built-in song or one of your own. Set a tune for a finished print or a print error. Pick the whole song or just your favorite part.

![Melody library with built-in songs and a separate collection for your own music](screenshots/library.png)

## Make it yours

Import a MIDI file or write a melody. Select notes to move them together, shift an octave or repeat a phrase. Listen on your computer, then play it on the U1 when the bed is clear.

![Piano roll with a phrase selected in Ride of the Valkyries](screenshots/editor.png)

## Tune your U1

The printer plays 57 notes from E1 to C6. Watch the vibration chart fill in as it plays. Your custom motor settings stay intact.

<p align="center">
  <img src="screenshots/tuning.png" width="620" alt="Tuning results with measured vibration levels for all 57 notes">
</p>

Share a melody as a Snapphonic file, MIDI or WAV.

## License

Snapphonic Studio source code is licensed under the [GNU GPL v3.0 only](LICENSE) (GPL-3.0-only). Bundled melodies are excluded.

© 2026 Dominika Jakubczyk

## Requirements

Your U1 needs SSH turned on: **Settings > Maintenance > Root Access** on its screen. Connect the computer to the same network, then open **Install on U1** in Snapphonic Studio.

### Portable version for Linux

`snapphonic-linux-x64.AppImage` runs without installing. It needs:

- a 64-bit Intel or AMD computer
- Ubuntu 22.04, Debian 12, Fedora 36 or newer (glibc 2.35 or newer)
- FUSE, the `fuse3` package, already there on most desktops

Open a terminal in the download folder and run:

```bash
chmod +x snapphonic-linux-x64.AppImage
./snapphonic-linux-x64.AppImage
```

If it says that FUSE is missing, start it without FUSE:

```bash
./snapphonic-linux-x64.AppImage --appimage-extract-and-run
```
