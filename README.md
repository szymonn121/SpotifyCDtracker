# CD tracker

Play a CD on your stereo and let Spotify (and Discord) show it as what you are listening to.

A microphone hears the music, Shazam recognizes it, and the Spotify app plays the same track at the
same position, muted. Your Spotify friends see it live, and Discord can show a
"Listening to …" status with the cover and a progress bar.

**You need:** Spotify Premium, the Spotify desktop app, and a microphone that can hear the stereo.

## Install

### Windows

Download `CDtracker.exe` from [Releases](../../releases) and run it. It isn't signed, so Windows may
warn you: choose *More info → Run anyway*.

The Windows version is new: it is tested automatically, but not yet with a real microphone and
Spotify. If something fails, please open an issue.

Or run it from source with Python 3.11 or newer:

```
git clone https://github.com/szymonn121/SpotifyCDtracker
cd SpotifyCDtracker
py -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python app.py
```

### Linux

Needs Python 3.11+ and `pactl` and `parecord` (package `pulseaudio-utils`; they work with PipeWire
too). Spotify can be the Flatpak or a regular package.

```
git clone https://github.com/szymonn121/SpotifyCDtracker
cd SpotifyCDtracker
./install.sh
```

Then start **CD tracker** from your menu. Don't move the folder afterwards, or run `install.sh` again.

## Connect Spotify

1. Open the [Spotify dashboard](https://developer.spotify.com/dashboard) and click *Create app*.
2. Select *Web API* and set the Redirect URI to exactly `http://127.0.0.1:8898/callback`.
3. Copy the **Client ID**. The Client Secret isn't needed, never share it.
4. In CD tracker click **Spotify…**, paste the ID and log in in the browser.

For friends to see what you play, turn on sharing your listening activity in the Spotify settings and
turn off the private session.

## Choose what to listen to (optional)

Click **Source…** to pick the microphone or line input; by default it is the system's default one.
*Volume while listening* sets its volume while the program runs and restores it afterwards. On Linux
the list also has "Monitor of …" entries, which hear the computer itself, for a CD playing in its drive.

## Connect Discord (optional)

1. Open the [Discord developer portal](https://discord.com/developers/applications) and click
   *New Application*. Its name is shown after "Listening to", so `a CD` works well.
2. Copy the **Application ID**.
3. In CD tracker click **Discord…** and paste it.

It works with the Discord desktop app, not the browser version. If Discord also shows its own Spotify
status, turn that off in Discord under *Connections*.

## Good to know

- The first track starts after about 20–30 seconds, because two matching recognitions are needed.
  Later tracks follow by themselves. After you skip a track on the CD player it can take 30 seconds.
- After about 20 seconds of silence Spotify is paused.
- Closing the window stops the program, pauses Spotify and unmutes it. Minimized, it keeps working.
- Shuffle is turned off in Spotify and stays off.
- Rare CDs may be missing from Shazam or Spotify.
- Shazam is used through the unofficial [shazamio](https://github.com/shazamio/ShazamIO) library, so
  it can stop working one day. Only an audio fingerprint is sent, not the recording.

## Troubleshooting

`cdtracker.py test` shows the microphone level and what is recognized, without touching Spotify
(Linux: `./cdtracker test`, Windows from source: `.venv\Scripts\python cdtracker.py test`).

- **CLIPPING:** the microphone is too loud. Lower the volume under **Source…**.
- **not recognized:** move the microphone closer to the speakers and check that the right one is
  selected under **Source…**.
- **Spotify stayed muted after a crash:** play something and run `cdtracker.py unmute`, or use the
  system volume mixer.

Settings and the login are stored only on your computer, in `~/.config/cdtracker` (Linux) or
`%APPDATA%\cdtracker` (Windows). The options are described in `DEFAULTS` in `cdtracker.py`.

## Development

`cdtracker.py` has the shared logic, `system_linux.py` and `system_windows.py` the parts that differ,
`app.py` the window. Run the tests with `python -m unittest`. GitHub Actions tests both systems and
builds the `.exe`; pushing a `v*` tag publishes a release.
