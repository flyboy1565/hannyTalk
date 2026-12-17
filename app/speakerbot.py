from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import websockets
from websockets.asyncio.client import ClientConnection

log = logging.getLogger(__name__)


@dataclass
class SpeakerBotStatus:
    connected: bool = False
    last_connect_at: float | None = None
    last_error: str | None = None
    last_message_at: float | None = None
    messages_sent: int = 0
    reconnects: int = 0


class SpeakerBotClient:
    """Persistent WebSocket client for Speaker.bot with auto-reconnect.

    Speaker.bot listens on a local WebSocket (default ws://127.0.0.1:7580/ in many setups;
    this project defaults to 7680 per the example config - confirm your Speaker.bot port).
    When this app runs inside Docker Desktop on Windows, the host is reachable as
    `host.docker.internal`, so the default becomes ws://host.docker.internal:7680/.

    The Speak request format follows Speaker.bot's WebSocket API:
        {"request": "Speak", "id": "<uuid>", "message": "...", "voice": "<optional>"}
    """

    def __init__(self, url: str, voice: str = "") -> None:
        self._url = url
        self._voice = voice
        self._ws: ClientConnection | None = None
        self._lock = asyncio.Lock()
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self.status = SpeakerBotStatus()

    def configure(self, *, url: str | None = None, voice: str | None = None) -> None:
        if url is not None and url.strip():
            self._url = url.strip()
        if voice is not None:
            self._voice = voice.strip()

    @property
    def url(self) -> str:
        return self._url

    async def start(self) -> None:
        self._stop.clear()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="speakerbot-connector")

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        async with self._lock:
            if self._ws is not None:
                try:
                    await self._ws.close()
                except Exception:
                    pass
                self._ws = None
        self.status.connected = False

    async def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                log.info("Connecting to Speaker.bot at %s", self._url)
                async with websockets.connect(
                    self._url,
                    ping_interval=20,
                    ping_timeout=20,
                    open_timeout=5,
                    close_timeout=5,
                    max_size=2**20,
                ) as ws:
                    async with self._lock:
                        # Close any previous socket reference.
                        self._ws = ws
                    self.status.connected = True
                    self.status.last_connect_at = time.time()
                    self.status.last_error = None
                    backoff = 1.0
                    log.info("Connected to Speaker.bot")
                    await self._listen(ws)
            except asyncio.CancelledError:
                break
            except Exception as e:
                self.status.connected = False
                self.status.last_error = str(e)
                if not self._stop.is_set():
                    log.warning("Speaker.bot connection unavailable (%s); retrying in %.1fs", e, backoff)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 15.0)
                    self.status.reconnects += 1
            finally:
                async with self._lock:
                    self._ws = None
                self.status.connected = False

    async def _listen(self, ws: ClientConnection) -> None:
        # We don't rely on incoming messages, but draining them keeps the socket healthy.
        try:
            async for msg in ws:
                # Speaker.bot may send JSON responses/echoes; log at debug level.
                log.debug("Speaker.bot -> %s", str(msg)[:500])
        except websockets.ConnectionClosed:
            log.info("Speaker.bot connection closed")

    async def speak(self, message: str, *, voice: str | None = None) -> dict[str, Any]:
        """Send a Speak request to Speaker.bot.

        Returns a dict with ok/error info. Raises no exceptions to callers.
        """
        text = (message or "").strip()
        if not text:
            return {"ok": False, "error": "empty message"}

        payload: dict[str, Any] = {
            "request": "Speak",
            "id": str(uuid.uuid4()),
            "message": text,
        }
        use_voice = (voice if voice is not None else self._voice).strip()
        if use_voice:
            payload["voice"] = use_voice

        async with self._lock:
            ws = self._ws
            if ws is None:
                return {"ok": False, "error": "Speaker.bot is not connected"}
            try:
                await ws.send(json.dumps(payload))
                self.status.last_message_at = time.time()
                self.status.messages_sent += 1
                return {"ok": True, "id": payload["id"]}
            except Exception as e:
                self.status.last_error = str(e)
                self.status.connected = False
                return {"ok": False, "error": str(e)}

    def status_dict(self) -> dict[str, Any]:
        return {
            "connected": self.status.connected,
            "url": self._url,
            "voice": self._voice or None,
            "last_connect_at": self.status.last_connect_at,
            "last_error": self.status.last_error,
            "last_message_at": self.status.last_message_at,
            "messages_sent": self.status.messages_sent,
            "reconnects": self.status.reconnects,
        }
