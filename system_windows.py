"""Windows: PortAudio for recording, Core Audio (pycaw) for volume and muting."""
import asyncio
import msvcrt
import os
from pathlib import Path

import comtypes
import sounddevice
from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

from common import DEFAULT_SOURCE, RATE, BaseMic, log

CONFIG_DIR = Path(os.environ.get("APPDATA", Path.home())) / "cdtracker"
_reported = set()


def _with_com(func, *args):
    """Core Audio is COM, which has to be set up on every thread that uses it."""
    comtypes.CoInitialize()
    try:
        return func(*args)
    finally:
        comtypes.CoUninitialize()


def _mute(mute):
    found = False
    for s in AudioUtilities.GetAllSessions():
        if s.Process and s.Process.name().lower() == "spotify.exe":
            s.SimpleAudioVolume.SetMute(int(mute), None)
            found = True
    return found


async def set_spotify_mute(mute):
    """Mutes or unmutes only Spotify's audio session. Returns whether one was found."""
    try:
        return await asyncio.to_thread(_with_com, _mute, mute)
    except Exception as e:  # no output device, or the session has just disappeared
        if type(e) not in _reported:  # this runs often, so say it once
            _reported.add(type(e))
            log(f"Could not change Spotify's mute state ({type(e).__name__}: {e})")
        return False


async def list_sources():
    """(id, label) of the recording devices."""
    try:
        api = sounddevice.query_hostapis(sounddevice.default.hostapi)
        names = [sounddevice.query_devices(i)["name"] for i in api["devices"]
                 if sounddevice.query_devices(i)["max_input_channels"] > 0]
    except (sounddevice.PortAudioError, ValueError):
        return []
    return [(f"{name}, {api['name']}", name) for name in names]


def _endpoint_volume(source):
    if source == DEFAULT_SOURCE:
        device = AudioUtilities.GetMicrophone()
        if device is None:
            return None
        iface = device.Activate(IAudioEndpointVolume._iid_, comtypes.CLSCTX_ALL, None)
        return iface.QueryInterface(IAudioEndpointVolume)
    name = source.rsplit(", ", 1)[0]  # PortAudio cuts long names short
    for device in AudioUtilities.GetAllDevices():
        if device.id.startswith("{0.0.1.") and (device.FriendlyName or "").startswith(name):
            return device.EndpointVolume
    return None


def _mic_volume(source, percent=None):
    volume = _endpoint_volume(source)
    if volume is None:
        return None
    if percent is not None:
        volume.SetMasterVolumeLevelScalar(percent / 100, None)
    return round(volume.GetMasterVolumeLevelScalar() * 100)


class Mic(BaseMic):
    stream = None

    async def get_volume(self):
        return await asyncio.to_thread(_with_com, _mic_volume, self.source)

    async def set_volume(self, percent):
        await asyncio.to_thread(_with_com, _mic_volume, self.source, percent)

    async def _open(self):
        device = None if self.source == DEFAULT_SOURCE else self.source
        try:
            self.stream = sounddevice.RawInputStream(
                samplerate=RATE, channels=1, dtype="int16", device=device,
                callback=lambda data, frames, when, status: self.push(bytes(data)))
            self.stream.start()
        except (sounddevice.PortAudioError, ValueError) as e:
            log(f"Can't open the microphone: {e}")
            await self._close()

    def _alive(self):
        return self.stream is not None and self.stream.active

    async def _close(self):
        if self.stream:
            self.stream.close()
            self.stream = None


async def start_spotify():
    os.startfile("spotify:")


def discord_endpoints():
    return [rf"\\.\pipe\discord-ipc-{i}" for i in range(10)]


async def open_discord(endpoint):
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    transport, _ = await loop.create_pipe_connection(lambda: protocol, endpoint)
    return reader, asyncio.StreamWriter(transport, protocol, reader, loop)


def lock_file(f):
    """Raises OSError when another process holds the lock."""
    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
