"""The "Listening to ..." Discord status, set through the Discord app's local socket."""
import asyncio
import json
import os
import struct
import time
import uuid

from system import discord_endpoints, open_discord

HANDSHAKE, FRAME, CLOSE, PING, PONG = range(5)

def text(s):
    s = s[:128]
    return s if len(s) >= 2 else s + "\u2800"  # Discord requires at least 2 characters


def activity(now):
    a = {"type": 2, "details": text(now["title"]), "state": text(now["artist"] or "?"),
         "timestamps": {"start": int(now["start"] * 1000)}, "assets": {}}
    if now["end"]:
        a["timestamps"]["end"] = int(now["end"] * 1000)
    if now["image"]:
        a["assets"]["large_image"] = now["image"]
        a["assets"]["large_text"] = text(f"{now['album']} (on CD)")
    return a


class Discord:
    def __init__(self, client_id, log):
        self.client_id, self.log = client_id, log
        self.writer, self.reader_task = None, None
        self.sent = None
        self.retry_at = 0.0

    def connected(self):
        return self.reader_task is not None and not self.reader_task.done()

    async def show(self, now):
        """Sets the status (None = clear). Discord doesn't have to be running."""
        if not self.client_id:
            return
        if not self.connected():
            self.sent = None
            if now is None or time.monotonic() < self.retry_at:
                return
            self.retry_at = time.monotonic() + 15
            if not await self._connect():
                return
        if now == self.sent:
            return
        try:
            await self._send(FRAME, {
                "cmd": "SET_ACTIVITY", "nonce": str(uuid.uuid4()),
                "args": {"pid": os.getpid(), "activity": activity(now) if now else None}})
            self.sent = now
        except OSError:
            await self.close()

    async def _connect(self):
        await self.close()
        for endpoint in discord_endpoints():
            try:
                reader, self.writer = await open_discord(endpoint)
                await self._send(HANDSHAKE, {"v": 1, "client_id": self.client_id})
                op, data = await asyncio.wait_for(self._recv(reader), 5)
            except (OSError, EOFError, TimeoutError, ValueError):
                await self.close()
                continue
            if op == FRAME and data.get("evt") == "READY":
                self.reader_task = asyncio.create_task(self._read(reader))
                self.log("Discord: connected")
                return True
            self.log(f"Discord refused: {data.get('message', data)}")
            self.retry_at = time.monotonic() + 300
            await self.close()
            return False
        return False

    async def _send(self, op, data):
        raw = json.dumps(data).encode()
        self.writer.write(struct.pack("<II", op, len(raw)) + raw)
        await self.writer.drain()

    @staticmethod
    async def _recv(reader):
        op, size = struct.unpack("<II", await reader.readexactly(8))
        return op, json.loads(await reader.readexactly(size))

    async def _read(self, reader):
        try:
            while True:
                op, data = await self._recv(reader)
                if op == PING:
                    await self._send(PONG, data)
                elif op == CLOSE:
                    return
                elif data.get("evt") == "ERROR":
                    self.log(f"Discord: {data.get('data', {}).get('message', data)}")
        except (OSError, EOFError, ValueError):
            pass

    async def close(self):
        """Closing the connection clears the status by itself."""
        if self.reader_task:
            self.reader_task.cancel()
        if self.writer:
            self.writer.close()
        self.reader_task = self.writer = None
