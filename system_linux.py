"""Linux: PulseAudio/PipeWire through pactl and parecord."""
import asyncio
import fcntl
import json
import os
import re
import shutil
from pathlib import Path

from common import RATE, BaseMic

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "cdtracker"
DISCORD_DIRS = ("", "app/com.discordapp.Discord", "app/dev.vencord.Vesktop",
                ".flatpak/com.discordapp.Discord/xdg-run", ".flatpak/dev.vencord.Vesktop/xdg-run")


async def pactl(*args):
    p = await asyncio.create_subprocess_exec(
        "pactl", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env={**os.environ, "LC_ALL": "C"})
    out, _ = await p.communicate()
    return out.decode(errors="replace")


async def set_spotify_mute(mute):
    """Mutes or unmutes only Spotify's audio stream. Returns whether one was found."""
    try:
        inputs = json.loads(await pactl("-f", "json", "list", "sink-inputs") or "[]")
    except json.JSONDecodeError:
        return False
    found = False
    for s in inputs:
        props = s.get("properties", {})
        names = " ".join(str(props.get(k, "")) for k in (
            "application.name", "application.process.binary", "media.name"))
        if "spotify" in names.lower():
            found = True
            if s.get("mute") != mute:
                await pactl("set-sink-input-mute", str(s["index"]), "1" if mute else "0")
    return found


async def list_sources():
    """(id, label) of everything that can be listened to, microphones first."""
    try:
        sources = json.loads(await pactl("-f", "json", "list", "sources") or "[]")
    except json.JSONDecodeError:
        return []
    sources.sort(key=lambda s: s["name"].endswith(".monitor"))
    return [(s["name"], s.get("description") or s["name"]) for s in sources]


class Mic(BaseMic):
    proc = task = None

    async def get_volume(self):
        m = re.search(r"(\d+)%", await pactl("get-source-volume", self.source))
        return int(m.group(1)) if m else None

    async def set_volume(self, percent):
        await pactl("set-source-volume", self.source, f"{percent}%")

    async def _open(self):
        self.proc = await asyncio.create_subprocess_exec(
            "parecord", "-d", self.source, "--raw", "--format=s16le", f"--rate={RATE}",
            "--channels=1", "--latency-msec=100", stdout=asyncio.subprocess.PIPE)
        self.task = asyncio.create_task(self._read())

    async def _read(self):
        while chunk := await self.proc.stdout.read(4096):
            self.push(chunk)

    def _alive(self):
        return self.task is not None and not self.task.done()

    async def _close(self):
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            await self.proc.wait()
        if self.task:
            await self.task


async def start_spotify():
    cmd = ["spotify"] if shutil.which("spotify") else ["flatpak", "run", "com.spotify.Client"]
    await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True)


def discord_endpoints():
    run = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    return [str(p) for d in DISCORD_DIRS for i in range(10)
            if (p := run / d / f"discord-ipc-{i}").exists()]


async def open_discord(endpoint):
    return await asyncio.open_unix_connection(endpoint)


def lock_file(f):
    """Raises OSError when another process holds the lock."""
    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
