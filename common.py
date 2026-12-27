"""Code shared by the main program and the per-system modules."""
import asyncio
import sys
import threading
import time

RATE = 16000
DEFAULT_SOURCE = "@DEFAULT_SOURCE@"  # PulseAudio's own name for it, used on Windows too
log_sinks = []  # the window adds itself here


def log(msg):
    if sys.stdout:
        print(time.strftime("%H:%M:%S"), msg, flush=True)
    for sink in log_sinks:
        sink(msg)


class BaseMic:
    """Keeps the last few seconds of audio. Subclasses implement _open, _alive, _close and volume."""

    def __init__(self, cfg):
        self.source, self.volume = cfg["mic_source"], cfg["mic_volume"]
        self.keep = int(cfg["sample_seconds"] * RATE) * 2
        self.buf, self.last, self.lock = bytearray(), 0.0, threading.Lock()
        self.old_volume = None

    def push(self, chunk):
        with self.lock:
            self.buf += chunk
            self.last = time.monotonic()
            extra = len(self.buf) - self.keep
            if extra > 0:
                del self.buf[:extra + extra % 2]

    async def start(self):
        if self.volume is not None:
            self.old_volume = await self.get_volume()
            await self.set_volume(self.volume)
        await self._open()

    async def sample(self):
        """Returns (pcm, moment the sample began) once the buffer is full."""
        while True:
            if not self._alive():
                log("Microphone stopped sending audio, restarting recording.")
                await self._close()
                await asyncio.sleep(2)
                with self.lock:
                    self.buf.clear()
                await self._open()
            with self.lock:
                if len(self.buf) >= self.keep - 4:
                    pcm = bytes(self.buf[:len(self.buf) // 2 * 2])
                    return pcm, self.last - len(pcm) / 2 / RATE
            await asyncio.sleep(0.2)

    async def stop(self):
        await self._close()
        if self.old_volume is not None:
            await self.set_volume(self.old_volume)
