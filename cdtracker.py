#!/usr/bin/env python3
"""Listens to a CD through the microphone and plays the same thing (muted) on Spotify."""
import argparse
import asyncio
import base64
import difflib
import hashlib
import io
import json
import math
import os
import platform
import re
import secrets
import signal
import sys
import time
import unicodedata
import urllib.parse
import wave
import webbrowser
from array import array
from dataclasses import dataclass

import aiohttp
from aiohttp_retry import ExponentialRetry
from shazamio import Shazam
from shazamio.client import HTTPClient
from shazamio.exceptions import RateLimited

from common import DEFAULT_SOURCE, RATE, log
from discord_status import Discord
from system import CONFIG_DIR, Mic, lock_file, set_spotify_mute, start_spotify

CONFIG_FILE = CONFIG_DIR / "config.json"
TOKEN_FILE = CONFIG_DIR / "token.json"
REDIRECT_URI = "http://127.0.0.1:8898/callback"
SCOPES = "user-read-playback-state user-modify-playback-state"

DEFAULTS = {
    "client_id": "",
    "discord_client_id": "",  # empty = no Discord status
    "mic_source": DEFAULT_SOURCE,
    "mic_volume": None,     # % to set while running; null = leave it alone
    "sample_seconds": 8,    # length of the sample sent for recognition
    "interval": 10,         # seconds between Shazam checks while out of sync
    "settled_interval": 30, # ... and while everything is in sync
    "max_drift": 2.5,       # seek Spotify when it is off by more seconds than this
    "silence_ratio": 0.15,  # quieter than this fraction of the music = silence
    "lost_seconds": 180,    # pause after this long unrecognized (despite sound)
}
TICK = 5                    # seconds between (local) loudness checks
SHAZAM_LIMIT = (3, 65)      # Shazam blocks more than about 3 requests a minute
EXACT_SKEW, MAX_SKEW = 0.001, 0.03  # speed deviation: certain / acceptable match


class Fatal(Exception):
    """The program can't continue; the message is meant for the user."""


def save_private(path, data):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
    tmp.replace(path)


def load_config():
    cfg = dict(DEFAULTS)
    if CONFIG_FILE.exists():
        cfg.update(json.loads(CONFIG_FILE.read_text()))
    return cfg


# ---------- audio ----------

async def mute_soon(seconds=6):
    """The audio stream only appears once playback starts, so watch for it."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        await set_spotify_mute(True)
        await asyncio.sleep(0.1)


def levels(pcm):
    a = array("h", pcm)
    rms = math.sqrt(sum(v * v for v in a) / len(a))
    clipped = sum(1 for v in a if abs(v) >= 32700) / len(a)
    return rms, clipped


def to_wav(pcm):
    f = io.BytesIO()
    with wave.open(f, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return f.getvalue()


# ---------- recognition ----------

@dataclass
class Heard:
    title: str
    artist: str
    album: str
    isrc: str
    start: float  # moment (monotonic) the track began
    sure: bool = True  # False: speed differs from the reference, worth confirming


def parse_shazam(res, sample_start):
    track, matches = res.get("track"), res.get("matches")
    if not track or not matches:
        return None
    album = next((m.get("text", "") for s in track.get("sections", [])
                  for m in s.get("metadata", []) if m.get("title") == "Album"), "")
    return Heard(track["title"], track.get("subtitle", ""), album, track.get("isrc") or "",
                 sample_start - matches[0]["offset"],
                 max(abs(matches[0]["timeskew"]), abs(matches[0]["frequencyskew"])) <= EXACT_SKEW)


class Recognizer:
    sent, blocked_until = [], 0.0  # shared, so that restarting doesn't exceed the limit

    def __init__(self):
        # No retries: the default 20 attempts on a 429 only prolong the block.
        self.client = HTTPClient(ExponentialRetry(attempts=1))
        self.shazam = Shazam(http_client=self.client)
        self.failed = False

    def ready(self):
        now, (count, window) = time.monotonic(), SHAZAM_LIMIT
        self.sent[:] = [t for t in self.sent if now - t < window]
        return now >= Recognizer.blocked_until and len(self.sent) < count

    async def __call__(self, pcm, sample_start):
        self.sent.append(time.monotonic())
        try:
            res = await asyncio.wait_for(
                self.shazam.recognize(to_wav(pcm), max_skew=MAX_SKEW), 15)
        except Exception as e:  # unofficial API: network, limits, format changes
            Recognizer.blocked_until = time.monotonic() + 60
            self.failed = True
            log("Shazam is limiting requests, retrying in a minute" if isinstance(e, RateLimited)
                else f"Shazam did not respond ({type(e).__name__}), retrying in a minute")
            return None
        self.failed = False
        return parse_shazam(res, sample_start)

    async def close(self):
        await self.client.close()


# ---------- name matching ----------

def norm(s):
    s = unicodedata.normalize("NFKD", s.replace("ł", "l").replace("Ł", "L"))
    s = "".join(c for c in s if not unicodedata.combining(c)).casefold()
    s = re.sub(r"[(\[][^)\]]*[)\]]", " ", s)
    s = re.sub(r"\s-\s.*(remaster|version|mix|edit|mono|stereo|live|deluxe).*$", " ", s)
    return " ".join(re.findall(r"\w+", s))


def similar(a, b):
    a, b = norm(a), norm(b)
    return difflib.SequenceMatcher(None, a, b).ratio() if a and b else 0.0


def same_title(a, b):
    return similar(a, b) >= 0.85


def pick_track(heard, items):
    def score(t):
        artists = max([similar(heard.artist, a["name"]) for a in t["artists"]]
                      + [similar(heard.artist, " ".join(a["name"] for a in t["artists"]))])
        if any(norm(a["name"]) and norm(a["name"]) in norm(heard.artist) for a in t["artists"]):
            artists = 1.0
        title = similar(heard.title, t["name"])
        isrc = heard.isrc and (t.get("external_ids") or {}).get("isrc") == heard.isrc
        if not isrc and (title < 0.7 or artists < 0.6):
            return -1
        kind = {"album": 0.3, "single": 0.1}.get(t["album"].get("album_type"), 0)
        return (title + artists + 2 * similar(heard.album, t["album"]["name"])
                + kind + (0.5 if isrc else 0))
    items = [t for t in items if t and t.get("is_playable", True)]
    best = max(items, key=score, default=None)
    return best if best and score(best) >= 0 else None


# ---------- Spotify ----------

class SpotifyError(Exception):
    pass


class Spotify:
    API = "https://api.spotify.com/v1"
    TOKEN_URL = "https://accounts.spotify.com/api/token"

    def __init__(self, client_id):
        self.client_id, self.http, self.access, self.expires = client_id, None, None, 0
        self.blocked_until = 0

    async def open(self):
        self.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))

    async def close(self):
        if self.http:
            await self.http.close()

    async def token_request(self, **data):
        async with self.http.post(self.TOKEN_URL, data={"client_id": self.client_id, **data}) as r:
            body = await r.json(content_type=None)
            if r.status != 200:
                raise SpotifyError(f"login: {body}. Log in again")
        self.access = body["access_token"]
        self.expires = time.time() + body.get("expires_in", 3600) - 60
        if body.get("refresh_token"):
            save_private(TOKEN_FILE, {"refresh_token": body["refresh_token"]})

    async def call(self, method, path, params=None, body=None):
        if time.monotonic() < self.blocked_until:
            raise SpotifyError("waiting for the rate limit to end")
        for attempt in range(2):
            if not self.access or time.time() > self.expires:
                refresh = json.loads(TOKEN_FILE.read_text())["refresh_token"]
                await self.token_request(grant_type="refresh_token", refresh_token=refresh)
            async with self.http.request(
                    method, self.API + path, params=params, json=body,
                    headers={"Authorization": f"Bearer {self.access}"}) as r:
                if r.status == 401 and attempt == 0:
                    self.access = None
                    continue
                text = await r.text()
                if r.status == 429:
                    wait = int(r.headers.get("Retry-After", 60))
                    self.blocked_until = time.monotonic() + wait
                    raise SpotifyError(f"rate limited, pausing for {wait} s")
                if r.status >= 400:
                    raise SpotifyError(f"{method} {path}: {r.status} {text[:200]}")
                try:
                    return json.loads(text) if text else None
                except json.JSONDecodeError:
                    return None

    async def find(self, heard):
        queries = [f"isrc:{heard.isrc}"] if heard.isrc else []
        queries += [f'track:"{heard.title}" artist:"{heard.artist}" album:"{heard.album}"',
                    f"{heard.title} {heard.artist}"]
        items = []
        for q in queries:
            res = await self.call("GET", "/search", {"q": q, "type": "track", "limit": 10})
            items += res["tracks"]["items"]
            best = pick_track(heard, items)
            if best and (not heard.album or similar(heard.album, best["album"]["name"]) > 0.8):
                return best
        return pick_track(heard, items)

    async def album_tracks(self, album_id):
        out, offset = [], 0
        while True:
            page = await self.call("GET", f"/albums/{album_id}/tracks",
                                   {"limit": 50, "offset": offset})
            out += page["items"]
            offset += 50
            if not page.get("next"):
                return out

    async def state(self):
        """Player state plus 'start': when (monotonic) the track began."""
        t0 = time.monotonic()
        s = await self.call("GET", "/me/player")
        if s:
            s["start"] = (t0 + time.monotonic()) / 2 - (s.get("progress_ms") or 0) / 1000
        return s

    async def device(self):
        """Id of the Spotify app on this computer; starts it if needed."""
        host = platform.node().split(".")[0].lower()
        for attempt in range(20):
            devs = (await self.call("GET", "/me/player/devices"))["devices"]
            pcs = [d for d in devs if d["type"] == "Computer" and d["id"]
                   and not d.get("is_restricted") and "web player" not in d["name"].lower()]
            pcs.sort(key=lambda d: d["name"].split(".")[0].lower() != host)
            if pcs:
                return pcs[0]["id"]
            if attempt == 0:
                log("Starting the Spotify app...")
                try:
                    await start_spotify()
                except OSError as e:
                    raise SpotifyError(f"can't start the Spotify app: {e}") from e
            await asyncio.sleep(3)
        raise SpotifyError("can't find the Spotify app on this computer")

    async def play(self, device, album_uri, track_uri, ms):
        await self.call("PUT", "/me/player/play", {"device_id": device}, {
            "context_uri": album_uri, "offset": {"uri": track_uri}, "position_ms": ms})

    async def shuffle_off(self, device):
        await self.call("PUT", "/me/player/shuffle", {"state": "false", "device_id": device})

    async def seek(self, ms):
        await self.call("PUT", "/me/player/seek", {"position_ms": ms})

    async def pause(self):
        await self.call("PUT", "/me/player/pause")


# ---------- syncing ----------

class Sync:
    """Decides what to do with Spotify based on what is heard."""

    def __init__(self, sp, cfg, mute=mute_soon, clock=time.monotonic):
        self.sp, self.cfg, self.mute, self.clock = sp, cfg, mute, clock
        self.album = None        # {"uri", "tracks"}
        self.playing = False     # whether we started playback
        self.prev = None         # previous recognition
        self.music_rms = None
        self.last_heard = 0.0
        self.quiet = 0
        self.unknown = None      # track that isn't on Spotify
        self.mute_task = None
        self.settled = False     # Spotify plays the same thing at the same position
        self.track_end = 0.0
        self.now = None          # what is playing now (for the Discord status)

    def set_now(self, heard, title, artists, album, image, duration_ms):
        start = time.time() - (self.clock() - heard.start)
        old = self.now
        if old and old["title"] == title and abs(old["start"] - start) < 3:
            return
        self.now = {"title": title, "artist": ", ".join(artists), "album": album,
                    "image": image, "start": start,
                    "end": start + duration_ms / 1000 if duration_ms else None}
        if not old or old["title"] != title:
            pos = self.position(heard) // 1000
            log(f"Playing: {self.now['artist']} - {title} ({pos // 60}:{pos % 60:02d})")

    def next_check(self):
        """Seconds until it is worth asking Shazam again."""
        if not (self.playing and self.settled):
            return self.cfg["interval"]
        # Right after the track ends, once the sample covers only the next one.
        after_end = self.track_end + self.cfg["sample_seconds"] + 2 - self.clock()
        if after_end <= 0:
            return self.cfg["interval"]
        return min(self.cfg["settled_interval"], after_end)

    def is_silence(self, rms):
        return self.music_rms is not None and rms < self.music_rms * self.cfg["silence_ratio"]

    async def update(self, heard, rms):
        now = self.clock()
        if heard:
            self.quiet = 0
            self.last_heard = now
            self.music_rms = rms if self.music_rms is None else 0.8 * self.music_rms + 0.2 * rms
            prev, self.prev = self.prev, heard
            await self.follow(heard, prev)
        elif self.playing or self.now:
            self.quiet = self.quiet + 1 if self.is_silence(rms) else 0
            if self.quiet >= 3:
                await self.stop("silence")
            elif now - self.last_heard > self.cfg["lost_seconds"]:
                await self.stop("nothing recognized for a while")

    async def follow(self, heard, prev):
        self.settled = False
        state = await self.sp.state()
        item = (state or {}).get("item")
        active = bool(self.playing and state and state.get("is_playing") and item)
        confirmed = bool(prev and same_title(prev.title, heard.title)
                         and abs(prev.start - heard.start) < 1.5)

        if active and same_title(item["name"], heard.title):
            drift = state["start"] - heard.start
            self.track_end = heard.start + item["duration_ms"] / 1000
            self.settled = abs(drift) <= self.cfg["max_drift"]
            if self.settled or confirmed:
                self.set_now(heard, item["name"], [a["name"] for a in item["artists"]],
                             self.album["name"], self.album["image"], item["duration_ms"])
            # A chorus can match in several places, so seek after two that agree.
            if abs(drift) > self.cfg["max_drift"] and confirmed:
                pos = self.position(heard)
                if pos < item["duration_ms"] - 1000:
                    log(f"Correcting position by {drift:+.1f} s")
                    await self.sp.seek(pos)
            return

        on_album = next((t for t in (self.album or {}).get("tracks", [])
                         if same_title(t["name"], heard.title)), None)
        if on_album:
            await self.play(heard, self.album["uri"], on_album)
            return
        # Not on this album: a single Shazam mistake must not switch the music.
        if active and not confirmed:
            return
        if not heard.sure and not (prev and same_title(prev.title, heard.title)):
            log(f"Probably {heard.artist} - {heard.title}, checking again")
            return
        key = (heard.title, heard.artist)
        if key == self.unknown:
            return
        track = await self.sp.find(heard)
        if not track:
            self.unknown = key
            self.set_now(heard, heard.title, [heard.artist], heard.album, None, None)
            if active:
                await self.sp.pause()  # don't keep showing the previous track
            self.playing = False
            log(f"Not on Spotify: {heard.artist} - {heard.title}")
            return
        self.unknown = None
        images = track["album"].get("images") or []
        self.album = {"uri": track["album"]["uri"], "name": track["album"]["name"],
                      "image": images[0]["url"] if images else None,
                      "tracks": await self.sp.album_tracks(track["album"]["id"])}
        log(f"Album: {track['artists'][0]['name']} - {track['album']['name']}")
        await self.play(heard, self.album["uri"], track)

    def position(self, heard):
        return max(0, int((self.clock() - heard.start) * 1000))

    async def play(self, heard, album_uri, track):
        device = await self.sp.device()
        pos = self.position(heard)
        if pos >= track["duration_ms"] - 1000:
            return  # the track has just ended; the next sample will catch the next one
        if self.mute_task:
            self.mute_task.cancel()
        self.mute_task = asyncio.create_task(self.mute())
        await self.sp.play(device, album_uri, track["uri"], pos)
        first, self.playing = not self.playing, True
        self.track_end = heard.start + track["duration_ms"] / 1000
        self.set_now(heard, track["name"], [a["name"] for a in track["artists"]],
                     self.album["name"], self.album["image"], track["duration_ms"])
        if first:
            await self.sp.shuffle_off(device)

    async def stop(self, why):
        ours, self.playing = self.playing, False
        self.prev, self.quiet, self.now = None, 0, None
        self.music_rms = None  # the stereo may be quieter next time
        log(f"Paused ({why})")
        if ours:
            state = await self.sp.state()
            if state and state.get("is_playing"):
                await self.sp.pause()


# ---------- commands ----------

async def cmd_login(cfg, client_id):
    client_id = client_id or cfg["client_id"] or input("Client ID: ").strip()
    if not re.fullmatch(r"[0-9a-f]{32}", client_id):
        raise Fatal("The Client ID should be 32 characters (digits and letters a-f).")
    verifier, state = secrets.token_urlsafe(64), secrets.token_urlsafe(16)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    done = asyncio.get_running_loop().create_future()

    async def handle(reader, writer):
        line = (await reader.readline()).decode(errors="replace").split()
        url = urllib.parse.urlsplit(line[1] if len(line) > 1 else "")
        q = dict(urllib.parse.parse_qsl(url.query))
        ok = url.path == "/callback" and q.get("state") == state
        text = "Done, you can close this tab." if ok and "code" in q else "Login failed."
        body = f"<meta charset=utf-8><h2>{text}</h2>".encode()
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\n"
                     b"Content-Length: %d\r\n\r\n" % len(body) + body)
        await writer.drain()
        writer.close()
        if ok and not done.done():
            done.set_result(q)

    server = await asyncio.start_server(handle, "127.0.0.1", 8898)
    url = "https://accounts.spotify.com/authorize?" + urllib.parse.urlencode({
        "client_id": client_id, "response_type": "code", "redirect_uri": REDIRECT_URI,
        "scope": SCOPES, "state": state, "code_challenge_method": "S256",
        "code_challenge": challenge})
    print("Opening your browser. If it doesn't open, go to:\n" + url)
    webbrowser.open(url)
    try:
        q = await asyncio.wait_for(done, 300)
    except TimeoutError:
        raise Fatal("Timed out after 5 minutes without a login.")
    finally:
        server.close()
    if "code" not in q:
        raise Fatal(f"Spotify refused: {q.get('error')}")
    sp = Spotify(client_id)
    await sp.open()
    try:
        await sp.token_request(grant_type="authorization_code", code=q["code"],
                               redirect_uri=REDIRECT_URI, code_verifier=verifier)
    finally:
        await sp.close()
    save_private(CONFIG_FILE, {**cfg, "client_id": client_id})
    print("Logged in.")


async def cmd_test(cfg):
    mic, rec = Mic(cfg), Recognizer()
    try:
        await mic.start()
        print("Play a CD. Ctrl+C to quit.")
        await asyncio.sleep(cfg["sample_seconds"])
        while True:
            while not rec.ready():
                await asyncio.sleep(1)
            pcm, start = await mic.sample()
            rms, clipped = levels(pcm)
            heard = await rec(pcm, start)
            note = "  CLIPPING: lower mic_volume" if clipped > 0.001 else ""
            log(f"level {rms:5.0f}{note}  ->  " + (
                f"{heard.artist} - {heard.title} [{heard.album}] "
                f"{time.monotonic() - heard.start:.0f} s" if heard else "not recognized"))
            await asyncio.sleep(cfg["interval"])
    finally:
        await mic.stop()
        await rec.close()


def single_instance(name="lock"):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    f = open(CONFIG_DIR / name, "w")
    try:
        lock_file(f)
    except OSError:
        f.close()
        raise Fatal("CD tracker is already running.") from None
    return f  # held for as long as the file stays open


async def cmd_run(cfg):
    if not cfg["client_id"] or not TOKEN_FILE.exists():
        raise Fatal("Log in to Spotify first (cdtracker login)")
    lock = single_instance()
    discord = Discord(cfg["discord_client_id"], log)
    sp, mic, rec = Spotify(cfg["client_id"]), Mic(cfg), Recognizer()
    sync = Sync(sp, cfg)
    await sp.open()
    try:
        await mic.start()
        log("Listening. Ctrl+C to quit.")
        await asyncio.sleep(cfg["sample_seconds"])
        next_check, warned, trouble = 0.0, False, False
        while True:
            pcm, start = await mic.sample()
            rms, clipped = levels(pcm)
            if clipped > 0.01 and not warned:
                warned = True
                log("Microphone is too loud and clipping, lower its volume")
            try:
                heard = None
                check = (time.monotonic() >= next_check and rec.ready()
                         and not sync.is_silence(rms))
                if check:
                    heard = await rec(pcm, start)
                    if not heard:
                        sync.settled = False
                await sync.update(heard, rms)
                if sync.playing:
                    await set_spotify_mute(True)
                if rec.failed:
                    trouble = True
                elif trouble and check:
                    trouble = False
                    log("Working again")
            except (SpotifyError, aiohttp.ClientError, TimeoutError) as e:
                trouble = True
                log(f"Spotify: {e or type(e).__name__}")
            await discord.show(sync.now)
            if check:
                next_check = time.monotonic() + sync.next_check()
            await asyncio.sleep(TICK)
    finally:
        if sync.mute_task:
            sync.mute_task.cancel()
        await mic.stop()
        await rec.close()
        try:
            if sync.playing:
                await sync.stop("exiting")
                await asyncio.sleep(0.5)
        except Exception as e:
            log(f"Could not pause Spotify: {e}")
        await set_spotify_mute(False)
        await discord.close()
        await sp.close()
        lock.close()


async def main():
    ap = argparse.ArgumentParser(prog="cdtracker", description=__doc__)
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("run", help="listen and sync (default)")
    sub.add_parser("test", help="check only the microphone and recognition, without Spotify")
    sub.add_parser("login", help="connect your Spotify account").add_argument("client_id", nargs="?")
    sub.add_parser("unmute", help="unmute Spotify if it was left muted (something must be playing)")
    args = ap.parse_args()
    task = asyncio.current_task()
    if sys.platform != "win32":
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    cfg = load_config()
    if args.cmd == "login":
        await cmd_login(cfg, args.client_id)
    elif args.cmd == "test":
        await cmd_test(cfg)
    elif args.cmd == "unmute":
        print("Unmuted." if await set_spotify_mute(False) else "Spotify isn't playing anything right now.")
    else:
        await cmd_run(cfg)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")  # titles a Windows console can't show
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    except Fatal as e:
        sys.exit(str(e))
