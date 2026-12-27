import asyncio
import json
import os
import struct
import sys
import tempfile
import time
import unittest
from unittest import mock
import cdtracker
import common
import discord_status
from cdtracker import DEFAULTS, Heard, Sync, norm, pick_track
from discord_status import Discord


def track(name, album="A", ms=200000, kind="album", artist="X"):
    return {"name": name, "uri": f"t:{album}:{name}", "duration_ms": ms,
            "artists": [{"name": artist}],
            "album": {"name": album, "uri": f"a:{album}", "id": album, "album_type": kind}}


class Fake:
    def __init__(self, clock):
        self.clock, self.cur, self.calls = clock, None, []
        self.cat = {"A": [track("One"), track("Two")], "B": [track("Other", "B")]}

    async def state(self):
        return self.cur

    async def device(self):
        return "pc"

    async def find(self, h):
        return next((t for a in self.cat.values() for t in a if t["name"] == h.title), None)

    async def album_tracks(self, i):
        return self.cat[i]

    async def shuffle_off(self, d):
        pass

    async def play(self, d, album, uri, ms):
        item = next(t for a in self.cat.values() for t in a if t["uri"] == uri)
        self.cur = {"item": item, "is_playing": True, "start": self.clock() - ms / 1000}
        self.calls.append(("play", item["name"], ms))

    async def seek(self, ms):
        self.cur["start"] = self.clock() - ms / 1000
        self.calls.append(("seek", ms))

    async def pause(self):
        self.cur["is_playing"] = False
        self.calls.append(("pause",))


class SyncTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.t = 1000.0
        self.sp = Fake(lambda: self.t)

        async def mute():
            pass
        self.s = Sync(self.sp, DEFAULTS, mute, lambda: self.t)

    async def hear(self, title, start, rms=1000):
        await self.s.update(Heard(title, "X", "A", "", start) if title else None, rms)
        self.t += 10

    async def test_album_flow(self):
        await self.hear("One", 950)
        self.assertEqual(self.sp.calls, [("play", "One", 50000)])
        await self.hear("One", 950.3)
        self.assertEqual(len(self.sp.calls), 1)
        await self.hear("Two", 1015)
        self.assertEqual(self.sp.calls[-1], ("play", "Two", 5000))

    async def test_drift_needs_confirmation(self):
        await self.hear("One", 950)
        await self.hear("One", 900)
        self.assertEqual(len(self.sp.calls), 1)
        await self.hear("One", 900)
        self.assertEqual(self.sp.calls[-1], ("seek", 120000))

    async def test_single_misrecognition_ignored(self):
        await self.hear("One", 950)
        await self.hear("Other", 1000)
        await self.hear("One", 950)
        self.assertEqual(len(self.sp.calls), 1)

    async def test_disc_change(self):
        await self.hear("One", 950)
        await self.hear("Other", 1000)
        await self.hear("Other", 1000)
        self.assertEqual(self.sp.calls[-1], ("play", "Other", 20000))

    async def test_silence_pauses_and_resumes(self):
        await self.hear("One", 950)
        for _ in range(3):
            await self.hear(None, 0, 20)
        self.assertEqual(self.sp.calls[-1], ("pause",))
        self.assertFalse(self.s.is_silence(100))
        await self.hear("One", 1000, 100)
        self.assertEqual(self.sp.calls[-1][0], "play")

    async def test_unrecognized_but_loud_keeps_playing(self):
        await self.hear("One", 950)
        for _ in range(10):
            await self.hear(None, 0)
        self.assertNotIn(("pause",), self.sp.calls)
        for _ in range(10):
            await self.hear(None, 0)
        self.assertEqual(self.sp.calls[-1], ("pause",))

    async def test_offspeed_player_needs_two_matches(self):
        for n in (0, 1):
            self.assertEqual(self.sp.calls, [])
            await self.s.update(Heard("One", "X", "A", "", 950, sure=False), 1000)
            self.t += 10
        self.assertEqual(self.sp.calls, [("play", "One", 60000)])

    async def test_track_missing_on_spotify(self):
        await self.hear("One", 950)
        await self.hear("Rare", 1000)
        await self.hear("Rare", 1000)
        self.assertEqual(self.sp.calls[-1], ("pause",))
        self.assertEqual(self.s.now["title"], "Rare")
        for _ in range(3):
            await self.hear(None, 0, 20)
        self.assertIsNone(self.s.now)
        self.assertEqual(self.sp.calls.count(("pause",)), 1)

    async def test_check_schedule(self):
        self.assertEqual(self.s.next_check(), 10)
        await self.hear("One", 950)
        await self.hear("One", 950)
        self.assertEqual(self.s.next_check(), 30)
        self.t = 1145  # the track ends at 1150
        self.assertEqual(self.s.next_check(), 15)

    def test_matching(self):
        h = Heard("Song", "X & Y", "Real", "", 0)
        items = [track("Song", "Hits", kind="compilation"),
                 track("Song - 2011 Remaster", "Real (Deluxe)"), track("Song", "Real", artist="Q")]
        self.assertEqual(pick_track(h, items)["album"]["name"], "Real (Deluxe)")
        self.assertIsNone(pick_track(h, [track("Nope")]))
        self.assertEqual(norm("Zażółć (Live)"), "zazolc")


class DiscordTest(unittest.IsolatedAsyncioTestCase):
    async def serve(self, handler, folder):
        """A stand-in for the Discord app; returns its address and a function closing it."""
        if sys.platform == "win32":
            loop = asyncio.get_running_loop()
            address = rf"\\.\pipe\cdtracker-test-{os.getpid()}"

            def factory():
                reader = asyncio.StreamReader()
                return asyncio.StreamReaderProtocol(reader, handler)
            server, = await loop.start_serving_pipe(factory, address)
        else:
            address = folder + "/discord"
            server = await asyncio.start_unix_server(handler, address)
        return address, server.close

    async def test_status_and_reconnect(self):
        got, writers = [], []

        async def handler(r, w):
            writers.append(w)
            try:
                while True:
                    op, n = struct.unpack("<II", await r.readexactly(8))
                    got.append((op, json.loads(await r.readexactly(n))))
                    if op == 0:
                        raw = b'{"evt": "READY"}'
                        w.write(struct.pack("<II", 1, len(raw)) + raw)
            except (EOFError, OSError):
                w.close()

        now = {"title": "T", "artist": "Art", "album": "Alb", "image": "https://x/y",
               "start": 1.0, "end": 2.0}
        missing = r"\\.\pipe\cdtracker-none" if sys.platform == "win32" else "/nonexistent/x"
        with tempfile.TemporaryDirectory() as d:
            dc = Discord("123", lambda m: None)
            with mock.patch.object(discord_status, "discord_endpoints", lambda: [missing]):
                await dc.show(now)  # Discord isn't running: no error
            self.assertFalse(dc.connected())
            address, close = await self.serve(handler, d)
            with mock.patch.object(discord_status, "discord_endpoints", lambda: [missing, address]):
                dc.retry_at = 0
                await dc.show(now)
                await dc.show(now)
                await asyncio.sleep(0.2)
                self.assertEqual([op for op, _ in got], [0, 1])
                act = got[1][1]["args"]["activity"]
                self.assertEqual((act["type"], act["state"]), (2, "Art"))
                self.assertEqual(act["timestamps"], {"start": 1000, "end": 2000})
                await dc.show(None)
                await asyncio.sleep(0.2)
                self.assertIsNone(got[2][1]["args"]["activity"])
                writers[0].close()
                await asyncio.sleep(0.2)
                dc.retry_at = 0
                await dc.show(now)
                await asyncio.sleep(0.2)
                self.assertEqual([op for op, _ in got[3:]], [0, 1])
            await dc.close()
            close()
            await asyncio.sleep(0.1)


class SystemTest(unittest.IsolatedAsyncioTestCase):
    def test_second_copy_is_refused(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(cdtracker, "CONFIG_DIR", Path(d)):
            lock = cdtracker.single_instance()
            with self.assertRaises(cdtracker.Fatal):
                cdtracker.single_instance()
            lock.close()
            cdtracker.single_instance().close()

    @unittest.skipUnless(os.environ.get("CI"), "would mute a real Spotify")
    async def test_mute_without_spotify(self):
        self.assertFalse(await cdtracker.set_spotify_mute(True))

    async def test_mic_buffer(self):
        opened = []

        class Mic(common.BaseMic):
            async def get_volume(self):
                return 100

            async def set_volume(self, percent):
                opened.append(percent)

            async def _open(self):
                self.push(b"\0\1" * 40000)

            def _alive(self):
                return True

            async def _close(self):
                pass

        mic = Mic({**DEFAULTS, "sample_seconds": 2, "mic_volume": 30})
        await mic.start()
        pcm, start = await mic.sample()
        await mic.stop()
        self.assertEqual(len(pcm), 2 * common.RATE * 2)
        self.assertAlmostEqual(time.monotonic() - start, 2, delta=0.5)
        self.assertEqual(opened, [30, 100])

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_windows_audio_api(self):
        import comtypes
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
        self.assertTrue(callable(AudioUtilities.GetAllSessions))
        self.assertTrue(callable(AudioUtilities.GetMicrophone))
        self.assertTrue(hasattr(IAudioEndpointVolume, "SetMasterVolumeLevelScalar"))
        self.assertTrue(hasattr(comtypes, "CLSCTX_ALL"))
        self.assertTrue(callable(AudioUtilities.GetAllDevices))
        from pycaw.utils import AudioDevice
        self.assertTrue(hasattr(AudioDevice, "EndpointVolume"))

    async def test_list_sources(self):
        import system
        for name, label in await system.list_sources():
            self.assertTrue(name and label)


class RunTest(unittest.IsolatedAsyncioTestCase):
    async def test_reports_shazam_trouble_and_recovery(self):
        from pathlib import Path
        lines, answers = [], [cdtracker.RateLimited("429"), {}, {}]

        async def recognize(*args, **kwargs):
            answer = answers.pop(0)
            if not answers:
                raise asyncio.CancelledError
            if isinstance(answer, Exception):
                raise answer
            return answer

        class Mic:
            def __init__(self, cfg):
                pass

            async def start(self):
                pass

            stop = start

            async def sample(self):
                cdtracker.Recognizer.blocked_until = 0.0
                return b"\0\1" * 100, 0.0

        async def mute(value):
            return False

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.multiple(cdtracker, CONFIG_DIR=Path(d), TOKEN_FILE=Path(d), Mic=Mic,
                                    TICK=0, set_spotify_mute=mute, log=lines.append), \
                mock.patch.object(cdtracker.Shazam, "recognize", recognize), \
                mock.patch.object(cdtracker.Recognizer, "sent", []):
            with self.assertRaises(asyncio.CancelledError):
                await cdtracker.cmd_run({**DEFAULTS, "client_id": "x", "interval": 0,
                                         "sample_seconds": 0})
        self.assertIn("Shazam is limiting requests, retrying in a minute", lines)
        self.assertEqual(lines.count("Working again"), 1)


class WindowTest(unittest.TestCase):
    def test_source_dialog(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        import app
        from PySide6.QtWidgets import QApplication
        qt = QApplication.instance() or QApplication([])
        sources = [("mic1", "Microphone"), ("line", "Line in")]
        d = app.SourceDialog(None, {"mic_source": "line", "mic_volume": 50}, sources)
        self.assertEqual(d.values(), {"mic_source": "line", "mic_volume": 50})
        d.source.setCurrentIndex(0)
        d.volume.setValue(0)
        self.assertEqual(d.values(), {"mic_source": common.DEFAULT_SOURCE, "mic_volume": None})
        d = app.SourceDialog(None, {"mic_source": "gone", "mic_volume": None}, sources)
        self.assertEqual(d.values()["mic_source"], "gone")
        del qt

    def test_start_stop_and_errors(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        import app
        from PySide6.QtWidgets import QApplication
        qt = QApplication.instance() or QApplication([])
        cleaned = []

        async def run(cfg):
            common.log("Playing: X - One (1:05)")
            try:
                await asyncio.sleep(60)
            finally:
                cleaned.append(True)

        def wait(condition):
            end = time.monotonic() + 10
            while not condition() and time.monotonic() < end:
                qt.processEvents()
                time.sleep(0.01)
            self.assertTrue(condition())

        with mock.patch.object(app.core, "cmd_run", run):
            w = app.Window()
            w.toggle()
            wait(lambda: w.status.text() == "Playing from CD:\nX - One")
            w.read("Shazam is limiting requests, retrying in a minute")
            self.assertIn("limiting", w.status.text())
            w.read("Working again")
            self.assertEqual(w.status.text(), "Playing from CD:\nX - One")
            w.toggle()
            wait(lambda: w.status.text() == "Off")
            self.assertEqual(cleaned, [True])

        async def broken(cfg):
            raise cdtracker.Fatal("Nope")
        with mock.patch.object(app.core, "cmd_run", broken):
            w.toggle()
            wait(lambda: w.status.text() == "Nope")


if __name__ == "__main__":
    unittest.main()
