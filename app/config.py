from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Environment-driven settings (static at process start)."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_host: str = "0.0.0.0"
    app_port: int = 8000
    log_level: str = "INFO"
    data_dir: str = "/app/data"

    twitch_client_id: str = ""
    twitch_client_secret: str = ""
    twitch_channel: str = ""
    twitch_redirect_uri: str = "http://localhost:8000/api/twitch/auth/callback"

    speakerbot_ws_url: str = "ws://host.docker.internal:7680/"
    speakerbot_voice: str = ""

    # Defaults for the mutable runtime config
    allowed_users: str = ""
    allow_mods: bool = False
    allow_vips: bool = False
    ignore_commands: bool = True
    max_message_length: int = 300
    per_user_cooldown_seconds: int = 5

    @property
    def data_path(self) -> Path:
        return Path(self.data_dir)

    @property
    def config_file(self) -> Path:
        return self.data_path / "config.json"

    @property
    def token_file(self) -> Path:
        return self.data_path / "tokens.json"


DEFAULT_RUNTIME_CONFIG: dict[str, Any] = {
    "enabled": True,
    "allowed_users": [],  # list[str], lowercase
    "allow_mods": False,
    "allow_vips": False,
    "ignore_commands": True,
    "max_message_length": 300,
    "per_user_cooldown_seconds": 5,
    # TTS backend: "speakerbot" (WebSocket) or "local" (Linux/WSLg via espeak-ng)
    "tts_backend": "speakerbot",
    # Speaker.bot settings
    "speakerbot_ws_url": "",  # empty means "use env default"
    "speakerbot_voice": "",  # empty means default voice
    # Local TTS settings (used when tts_backend == "local")
    "local_tts_voice": "en-us",
    "local_tts_rate": 170,   # words per minute (espeak-ng -s)
    "local_tts_pitch": 50,   # 0-99 (espeak-ng -p)
    "local_tts_volume": 100, # 0-200 (espeak-ng -a)
    # Per-user overrides: {"username": {"voice": "...", "rate": 170, "pitch": 50}}
    "user_voices": {},
    # Twitch settings (UI-configurable; env vars are defaults/fallbacks)
    "twitch_client_id": "",
    "twitch_client_secret": "",
    "twitch_channel": "",
    "twitch_redirect_uri": "",
    # Anti-abuse / filtering
    "blocked_words": ["lol", "lmao", "lmfao", "haha", "kek"],  # ignored when whole message matches (case-insensitive)
    "ignore_repeated_chars": True,
    "max_repeated_char_run": 4,  # e.g. "iiiiii" blocked when > 4
    "min_message_length": 0,
    # Trusted bots / redeem announcements (e.g. StreamElements posts "X redeemed Y")
    "allow_trusted_bots": True,
    "trusted_bots": ["streamelements", "streamlabs", "nightbot", "moobot"],
    "bot_redeem_keywords": ["redeemed", "reward", "bought"],  # bot msg must contain one of these (empty = allow any)
    "monitor_only": False,  # log events but do not send to TTS
}


def _parse_csv_users(value: str) -> list[str]:
    return sorted({u.strip().lower() for u in value.split(",") if u.strip()})


class ConfigStore:
    """Thread-safe JSON-backed runtime config.

    This holds the mutable settings the web UI edits (allowlist, toggles, etc.).
    Environment variables provide initial defaults on first run.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {}
        self._load()

    def _load(self) -> None:
        self._settings.data_path.mkdir(parents=True, exist_ok=True)
        if self._settings.config_file.exists():
            try:
                raw = json.loads(self._settings.config_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._data = {**DEFAULT_RUNTIME_CONFIG, **raw}
                else:
                    self._data = dict(DEFAULT_RUNTIME_CONFIG)
            except Exception:
                # Corrupt or partial file: fall back to defaults rather than crashing.
                self._data = dict(DEFAULT_RUNTIME_CONFIG)
        else:
            self._data = dict(DEFAULT_RUNTIME_CONFIG)
            # Seed from env defaults on first boot.
            env_users = _parse_csv_users(self._settings.allowed_users)
            if env_users:
                self._data["allowed_users"] = env_users
            self._data["allow_mods"] = self._settings.allow_mods
            self._data["allow_vips"] = self._settings.allow_vips
            self._data["ignore_commands"] = self._settings.ignore_commands
            self._data["max_message_length"] = self._settings.max_message_length
            self._data["per_user_cooldown_seconds"] = self._settings.per_user_cooldown_seconds
            self._data["speakerbot_voice"] = self._settings.speakerbot_voice
            self._save_unlocked()

    def _save_unlocked(self) -> None:
        tmp = self._settings.config_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(self._settings.config_file)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._data))

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._data.get(key, default)

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            for k, v in patch.items():
                if k not in DEFAULT_RUNTIME_CONFIG:
                    continue
                if k == "allowed_users":
                    if isinstance(v, str):
                        v = _parse_csv_users(v)
                    elif isinstance(v, list):
                        v = sorted({str(u).strip().lower() for u in v if str(u).strip()})
                    else:
                        continue
                elif k in {"blocked_words", "trusted_bots", "bot_redeem_keywords"}:
                    if isinstance(v, str):
                        v = [s.strip().lower() for s in v.split(",") if s.strip()]
                    elif isinstance(v, list):
                        v = [str(s).strip().lower() for s in v if str(s).strip()]
                    else:
                        continue
                    # de-dupe while preserving order
                    seen: set[str] = set()
                    out: list[str] = []
                    for item in v:
                        if item in seen:
                            continue
                        seen.add(item)
                        out.append(item)
                    v = out
                elif k == "user_voices":
                    # Normalize to {lower_username: {voice, rate, pitch}}
                    cleaned: dict[str, dict[str, Any]] = {}
                    if isinstance(v, dict):
                        for raw_name, cfg in v.items():
                            name = str(raw_name).strip().lower().lstrip("@")
                            if not name or not isinstance(cfg, dict):
                                continue
                            entry: dict[str, Any] = {}
                            if "voice" in cfg:
                                entry["voice"] = str(cfg.get("voice") or "").strip()
                            if "rate" in cfg and cfg["rate"] not in (None, ""):
                                entry["rate"] = max(80, min(450, int(cfg["rate"])))
                            if "pitch" in cfg and cfg["pitch"] not in (None, ""):
                                entry["pitch"] = max(0, min(99, int(cfg["pitch"])))
                            if "backend" in cfg:
                                b = str(cfg.get("backend") or "").strip().lower()
                                if b in {"", "default", "speakerbot", "local"}:
                                    entry["backend"] = b
                            if entry:
                                cleaned[name] = entry
                    v = cleaned
                elif k in {"enabled", "allow_mods", "allow_vips", "ignore_commands", "ignore_repeated_chars", "allow_trusted_bots", "monitor_only"}:
                    v = bool(v)
                elif k in {"max_message_length", "per_user_cooldown_seconds", "max_repeated_char_run", "min_message_length"}:
                    v = max(0, int(v))
                elif k == "local_tts_rate":
                    v = max(80, min(450, int(v)))
                elif k == "local_tts_pitch":
                    v = max(0, min(99, int(v)))
                elif k == "local_tts_volume":
                    v = max(0, min(200, int(v)))
                elif k in {"speakerbot_ws_url", "speakerbot_voice", "local_tts_voice", "tts_backend", "twitch_client_id", "twitch_client_secret", "twitch_channel", "twitch_redirect_uri"}:
                    v = str(v).strip()
                    if k == "tts_backend" and v not in {"speakerbot", "local"}:
                        v = "speakerbot"
                    if k == "twitch_channel":
                        v = v.lstrip("#").lower()
                self._data[k] = v
            self._save_unlocked()
            return json.loads(json.dumps(self._data))

    def add_user(self, username: str) -> dict[str, Any]:
        username = username.strip().lower().lstrip("@")
        if not username:
            return self.snapshot()
        with self._lock:
            users = set(self._data.get("allowed_users", []))
            users.add(username)
            self._data["allowed_users"] = sorted(users)
            self._save_unlocked()
            return json.loads(json.dumps(self._data))

    def remove_user(self, username: str) -> dict[str, Any]:
        username = username.strip().lower().lstrip("@")
        with self._lock:
            users = [u for u in self._data.get("allowed_users", []) if u != username]
            self._data["allowed_users"] = users
            self._save_unlocked()
            return json.loads(json.dumps(self._data))

    def speakerbot_ws_url(self) -> str:
        with self._lock:
            override = str(self._data.get("speakerbot_ws_url") or "").strip()
        return override or self._settings.speakerbot_ws_url

    def speakerbot_voice(self) -> str:
        with self._lock:
            override = str(self._data.get("speakerbot_voice") or "").strip()
        return override or self._settings.speakerbot_voice

    def tts_backend(self) -> str:
        with self._lock:
            v = str(self._data.get("tts_backend") or "speakerbot").strip().lower()
        return v if v in {"speakerbot", "local"} else "speakerbot"

    def local_tts_settings(self) -> dict[str, Any]:
        with self._lock:
            return {
                "voice": str(self._data.get("local_tts_voice") or "en-us"),
                "rate": int(self._data.get("local_tts_rate") or 170),
                "pitch": int(self._data.get("local_tts_pitch") or 50),
                "volume": int(self._data.get("local_tts_volume") or 100),
            }

    def user_voice_config(self, username: str) -> dict[str, Any]:
        name = username.strip().lower().lstrip("@")
        with self._lock:
            raw = (self._data.get("user_voices") or {}).get(name) or {}
            return dict(raw) if isinstance(raw, dict) else {}


settings = Settings()
config_store = ConfigStore(settings)
