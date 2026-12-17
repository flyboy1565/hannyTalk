from __future__ import annotations

import asyncio
import logging
import shutil
import time
import uuid
from dataclasses import dataclass
from typing import Any

from .config import ConfigStore, Settings
from .speakerbot import SpeakerBotClient

log = logging.getLogger(__name__)


@dataclass
class TTSStatus:
    backend: str = "speakerbot"
    local_available: bool = False
    local_engine: str = ""
    last_error: str | None = None
    last_spoken_at: float | None = None
    messages_spoken: int = 0


class TTSService:
    """Unified TTS facade.

    Backends:
      - speakerbot: sends Speak requests over WebSocket to Speaker.bot
      - local: uses a local Linux TTS engine (espeak-ng) so audio plays via WSLg/PulseAudio
    """

    def __init__(self, settings: Settings, config: ConfigStore, speakerbot: SpeakerBotClient) -> None:
        self.settings = settings
        self.config = config
        self.speakerbot = speakerbot
        self.status = TTSStatus()
        self._lock = asyncio.Lock()

    def _detect_local_engine(self) -> str:
        for cmd in ("espeak-ng", "espeak"):
            if shutil.which(cmd):
                return cmd
        return ""

    def refresh_status(self) -> None:
        self.status.backend = self.config.tts_backend()
        self.status.local_engine = self._detect_local_engine()
        self.status.local_available = bool(self.status.local_engine)

    async def start(self) -> None:
        self.refresh_status()
        # Speaker.bot client is managed separately (it may be used as a backend).
        # Nothing else to start for local mode.

    async def stop(self) -> None:
        return None

    def status_dict(self) -> dict[str, Any]:
        self.refresh_status()
        sb = self.speakerbot.status_dict()
        return {
            "backend": self.status.backend,
            "local_available": self.status.local_available,
            "local_engine": self.status.local_engine or None,
            "last_error": self.status.last_error,
            "last_spoken_at": self.status.last_spoken_at,
            "messages_spoken": self.status.messages_spoken,
            "speakerbot": sb,
            # Convenience top-level fields for the existing UI
            "connected": (sb.get("connected") if self.status.backend == "speakerbot" else self.status.local_available),
            "url": sb.get("url"),
            "voice": sb.get("voice"),
        }

    async def speak(
        self,
        message: str,
        *,
        voice: str | None = None,
        rate: int | None = None,
        pitch: int | None = None,
        volume: int | None = None,
        backend: str | None = None,
    ) -> dict[str, Any]:
        text = (message or "").strip()
        if not text:
            return {"ok": False, "error": "empty message"}

        use_backend = (backend or self.config.tts_backend()).strip().lower()
        if use_backend not in {"speakerbot", "local"}:
            use_backend = "speakerbot"

        if use_backend == "speakerbot":
            res = await self.speakerbot.speak(text, voice=voice)
            if res.get("ok"):
                self.status.last_error = None
                self.status.last_spoken_at = time.time()
                self.status.messages_spoken += 1
            else:
                self.status.last_error = str(res.get("error") or "speak failed")
            return {**res, "backend": "speakerbot"}

        return await self._speak_local(text, voice=voice, rate=rate, pitch=pitch, volume=volume)

    async def _speak_local(
        self,
        text: str,
        *,
        voice: str | None = None,
        rate: int | None = None,
        pitch: int | None = None,
        volume: int | None = None,
    ) -> dict[str, Any]:
        engine = self._detect_local_engine()
        if not engine:
            msg = "No local TTS engine found (install espeak-ng)."
            self.status.last_error = msg
            return {"ok": False, "error": msg, "backend": "local"}

        defaults = self.config.local_tts_settings()
        use_voice = (voice or defaults.get("voice") or "en-us").strip() or "en-us"
        use_rate = int(rate if rate is not None else defaults.get("rate") or 170)
        use_pitch = int(pitch if pitch is not None else defaults.get("pitch") or 50)
        use_volume = int(volume if volume is not None else defaults.get("volume") or 100)

        # Clamp to espeak-ng ranges.
        use_rate = max(80, min(450, use_rate))
        use_pitch = max(0, min(99, use_pitch))
        use_volume = max(0, min(200, use_volume))

        req_id = str(uuid.uuid4())
        paplay = shutil.which("paplay")
        aplay = shutil.which("aplay")

        async with self._lock:
            try:
                # Prefer a WAV pipeline to paplay/aplay for reliable WSLg audio.
                if paplay or aplay:
                    wav_cmd = [engine, "-v", use_voice, "-s", str(use_rate), "-p", str(use_pitch), "-a", str(use_volume), "--stdout", "--", text]
                    wav_proc = await asyncio.create_subprocess_exec(
                        *wav_cmd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    try:
                        wav_bytes, wav_err = await asyncio.wait_for(wav_proc.communicate(), timeout=20)
                    except asyncio.TimeoutError:
                        wav_proc.kill()
                        await wav_proc.communicate()
                        msg = "Local TTS timed out (wav render)"
                        self.status.last_error = msg
                        return {"ok": False, "error": msg, "backend": "local", "id": req_id}
                    if wav_proc.returncode != 0 or not wav_bytes:
                        err = (wav_err or b"").decode("utf-8", errors="ignore").strip() or f"{engine} --stdout failed"
                        self.status.last_error = err
                        return {"ok": False, "error": err, "backend": "local", "id": req_id}

                    play_cmd = [paplay] if paplay else [aplay, "-q"]
                    play_proc = await asyncio.create_subprocess_exec(
                        *play_cmd,
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    try:
                        _, play_err = await asyncio.wait_for(play_proc.communicate(input=wav_bytes), timeout=30)
                    except asyncio.TimeoutError:
                        play_proc.kill()
                        await play_proc.communicate()
                        msg = "Local TTS timed out (playback)"
                        self.status.last_error = msg
                        return {"ok": False, "error": msg, "backend": "local", "id": req_id}
                    if play_proc.returncode != 0:
                        err = (play_err or b"").decode("utf-8", errors="ignore").strip() or f"audio playback failed ({'paplay' if paplay else 'aplay'})"
                        self.status.last_error = err
                        return {"ok": False, "error": err, "backend": "local", "id": req_id}
                else:
                    # Fallback: direct espeak playback (may fail on containers without ALSA config)
                    cmd = [engine, "-v", use_voice, "-s", str(use_rate), "-p", str(use_pitch), "-a", str(use_volume), "--", text]
                    proc = await asyncio.create_subprocess_exec(
                        *cmd,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    try:
                        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
                    except asyncio.TimeoutError:
                        proc.kill()
                        await proc.communicate()
                        msg = "Local TTS timed out"
                        self.status.last_error = msg
                        return {"ok": False, "error": msg, "backend": "local", "id": req_id}
                    if proc.returncode != 0:
                        err = (stderr or b"").decode("utf-8", errors="ignore").strip() or f"{engine} exited {proc.returncode}"
                        self.status.last_error = err
                        return {"ok": False, "error": err, "backend": "local", "id": req_id}

                self.status.last_error = None
                self.status.last_spoken_at = time.time()
                self.status.messages_spoken += 1
                return {"ok": True, "id": req_id, "backend": "local", "engine": engine, "voice": use_voice}
            except Exception as e:
                self.status.last_error = str(e)
                return {"ok": False, "error": str(e), "backend": "local", "id": req_id}

    async def list_local_voices(self) -> list[dict[str, str]]:
        engine = self._detect_local_engine()
        if not engine:
            return []
        try:
            proc = await asyncio.create_subprocess_exec(
                engine, "--voices",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
        except Exception:
            return []
        lines = (stdout or b"").decode("utf-8", errors="ignore").splitlines()
        voices: list[dict[str, str]] = []
        # espeak-ng --voices format: Pty Language Age/Gender VoiceName File Other Languages
        for line in lines[1:]:
            parts = line.split()
            if len(parts) < 4:
                continue
            lang = parts[1]
            name = parts[3]
            voices.append({"id": name, "name": name, "language": lang})
        # Deduplicate by name
        seen: set[str] = set()
        out: list[dict[str, str]] = []
        for v in voices:
            if v["name"] in seen:
                continue
            seen.add(v["name"])
            out.append(v)
        return out[:400]
