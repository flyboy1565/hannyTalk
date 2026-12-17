from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Awaitable

from .config import ConfigStore, Settings

log = logging.getLogger(__name__)

# Message handler signature: (username, text, meta) -> Awaitable[None]
MessageHandler = Callable[[str, str, dict[str, Any]], Awaitable[None]]


def _sanitize_for_tts(text: str, max_len: int) -> str:
    """Normalize chat text before sending to TTS."""
    # Collapse whitespace and strip control chars.
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    # Drop URLs (common TTS annoyance / abuse vector).
    text = re.sub(r"https?://\S+", "", text).strip()
    text = re.sub(r"\s+", " ", text).strip()
    if max_len > 0 and len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def _normalize_for_match(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def _is_blocked_message(text: str, blocked_words: list[str]) -> bool:
    if not blocked_words:
        return False
    norm = _normalize_for_match(text)
    # strip common punctuation for matching
    stripped = re.sub(r"[^a-z0-9\s]+", "", norm).strip()
    compact = stripped.replace(" ", "")
    blocked = {w.lower().strip() for w in blocked_words if w.strip()}
    if norm in blocked or stripped in blocked or compact in blocked:
        return True
    # also catch repeated laugh like "lololol" / "hahaha" when base word blocked
    for w in blocked:
        if not w:
            continue
        if compact == w:
            return True
        if len(w) >= 2 and compact and (compact.startswith(w) or compact.endswith(w)):
            # e.g. lolololol, hahaha
            if re.fullmatch(rf"(?:{re.escape(w)})+", compact):
                return True
    return False


def _has_repeated_char_spam(text: str, max_run: int) -> bool:
    if max_run <= 0:
        return False
    # e.g. "iiiiiiiiiii" or "loooooool"
    return re.search(rf"(.)\1{{{max_run},}}", text, flags=re.IGNORECASE) is not None


@dataclass
class TwitchStatus:
    configured: bool = False
    connected: bool = False
    channel: str = ""
    bot_user: str = ""
    last_error: str | None = None
    last_message_at: float | None = None
    messages_seen: int = 0
    messages_forwarded: int = 0
    messages_filtered: int = 0
    started_at: float | None = None


class TwitchListener:
    """Monitors Twitch chat and forwards allowlisted messages to a handler.

    Design notes:
    - Uses twitchAPI's Chat (EventSub WebSocket based) when available/configured.
    - Keeps running even when Twitch is not configured; status is exposed to the UI.
    - All filtering is centralized here so the behavior is easy to audit.
    """

    def __init__(self, settings: Settings, config: ConfigStore, on_message: MessageHandler) -> None:
        self.settings = settings
        self.config = config
        self.on_message = on_message
        self.status = TwitchStatus(channel=settings.twitch_channel)
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._cooldowns: dict[str, float] = {}
        self._recent: deque[dict[str, Any]] = deque(maxlen=100)
        self._twitch = None
        self._chat = None

    def recent_events(self) -> list[dict[str, Any]]:
        return list(self._recent)

    def status_dict(self) -> dict[str, Any]:
        return {
            "configured": self.status.configured,
            "connected": self.status.connected,
            "channel": self.status.channel,
            "bot_user": self.status.bot_user,
            "last_error": self.status.last_error,
            "last_message_at": self.status.last_message_at,
            "messages_seen": self.status.messages_seen,
            "messages_forwarded": self.status.messages_forwarded,
            "messages_filtered": self.status.messages_filtered,
            "started_at": self.status.started_at,
        }

    def _record(self, kind: str, **data: Any) -> None:
        evt = {"ts": time.time(), "kind": kind, **data}
        self._recent.appendleft(evt)

    def _effective_twitch_config(self) -> dict[str, str]:
        cfg = self.config.snapshot()
        return {
            "client_id": str(cfg.get("twitch_client_id") or self.settings.twitch_client_id).strip(),
            "client_secret": str(cfg.get("twitch_client_secret") or self.settings.twitch_client_secret).strip(),
            "channel": str(cfg.get("twitch_channel") or self.settings.twitch_channel).strip().lstrip("#").lower(),
            "redirect_uri": str(cfg.get("twitch_redirect_uri") or self.settings.twitch_redirect_uri).strip(),
        }

    async def start(self) -> None:
        self._stop.clear()
        self.status.started_at = time.time()
        eff = self._effective_twitch_config()
        self.status.channel = eff["channel"]
        self.status.configured = bool(eff["client_id"] and eff["client_secret"] and eff["channel"])
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="twitch-listener")

    async def stop(self) -> None:
        self._stop.set()
        await self._shutdown_chat()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        self.status.connected = False

    async def _shutdown_chat(self) -> None:
        chat = self._chat
        twitch = self._twitch
        self._chat = None
        self._twitch = None
        # Best-effort cleanup; twitchAPI versions differ slightly in stop/close names.
        try:
            if chat is not None:
                stop_fn = getattr(chat, "stop", None)
                if callable(stop_fn):
                    res = stop_fn()
                    if asyncio.iscoroutine(res):
                        await res
        except Exception as e:
            log.debug("Error stopping chat: %s", e)
        try:
            if twitch is not None:
                close_fn = getattr(twitch, "close", None)
                if callable(close_fn):
                    res = close_fn()
                    if asyncio.iscoroutine(res):
                        await res
        except Exception as e:
            log.debug("Error closing twitch client: %s", e)

    async def _run(self) -> None:
        """Main supervisor loop. Reconnects on failure."""
        backoff = 2.0
        while not self._stop.is_set():
            # Refresh config each loop so UI changes apply without restart.
            eff = self._effective_twitch_config()
            self.status.channel = eff["channel"]
            self.status.configured = bool(eff["client_id"] and eff["client_secret"] and eff["channel"])
            if not self.status.configured:
                self.status.last_error = (
                    "Twitch not configured (set client id/secret/channel in the UI or .env)."
                )
                await asyncio.sleep(5)
                continue
            try:
                await self._connect_and_listen(eff)
                # If we returned cleanly, reset backoff but pause a moment before reconnecting.
                backoff = 2.0
                if not self._stop.is_set():
                    await asyncio.sleep(2)
            except asyncio.CancelledError:
                break
            except Exception as e:
                self.status.connected = False
                self.status.last_error = str(e)
                self._record("error", message=str(e))
                log.exception("Twitch listener error: %s", e)
                await self._shutdown_chat()
                if not self._stop.is_set():
                    log.info("Reconnecting to Twitch in %.1fs", backoff)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 60.0)

    async def _connect_and_listen(self, eff: dict[str, str]) -> None:
        """Connect using twitchAPI Chat. Blocks until stopped or disconnected."""
        # Import lazily so the rest of the app (UI, config, speakerbot) works even if
        # twitchAPI is missing/misconfigured in a dev environment.
        from twitchAPI.twitch import Twitch
        from twitchAPI.type import AuthScope
        from twitchAPI.chat import Chat, EventData, ChatMessage, ChatEvent

        target_channel = (eff.get("channel") or "").strip().lstrip("#").lower()
        client_id = (eff.get("client_id") or "").strip()
        client_secret = (eff.get("client_secret") or "").strip()
        if not target_channel:
            raise RuntimeError("Twitch channel is empty")
        if not client_id or not client_secret:
            raise RuntimeError("Twitch client id/secret not configured")

        twitch = await Twitch(client_id, client_secret)

        # Token handling: prefer saved user token.
        # For Chat we need a user token with chat read scope.
        token, refresh = self._load_tokens()
        scopes = [AuthScope.CHAT_READ, AuthScope.CHAT_EDIT]

        if not token:
            await twitch.close()
            raise RuntimeError(
                "No Twitch user token found. Open the web UI and use 'Connect Twitch' to authorize."
            )

        # Set/refresh the user authentication.
        # If we only have an imported access token (no refresh token), disable auto-refresh.
        if not refresh:
            try:
                twitch.auto_refresh_auth = False
            except Exception:
                pass
        try:
            await twitch.set_user_authentication(token, scopes, refresh, validate=True)
        except TypeError:
            # Older/newer signature compatibility fallback.
            await twitch.set_user_authentication(token, scopes, refresh)

        # Resolve channel/bot user for status display.
        bot_user = ""
        try:
            users = []
            async for u in twitch.get_users():
                users.append(u)
                break
            if users:
                bot_user = users[0].login
        except Exception:
            bot_user = ""

        chat = await Chat(twitch)

        async def on_ready(ready_event: EventData) -> None:
            self.status.connected = True
            self.status.last_error = None
            self.status.bot_user = bot_user
            self._record("status", message=f"Joined #{target_channel}")
            log.info("Twitch chat connected; joining #%s", target_channel)
            try:
                await ready_event.chat.join_room(target_channel)
            except Exception as e:
                log.exception("Failed to join room #%s: %s", target_channel, e)
                self.status.last_error = f"Failed to join #{target_channel}: {e}"

        async def on_message(msg: ChatMessage) -> None:
            await self._handle_chat_message(msg)

        ready_event = getattr(ChatEvent, "READY", None) or getattr(Chat, "EVENT_READY", None)
        message_event = getattr(ChatEvent, "MESSAGE", None) or getattr(Chat, "EVENT_MESSAGE", None)
        if ready_event is None or message_event is None:
            raise RuntimeError("twitchAPI Chat event constants not found (incompatible version)")
        chat.register_event(ready_event, on_ready)
        chat.register_event(message_event, on_message)

        self._twitch = twitch
        self._chat = chat

        chat.start()
        log.info("Twitch chat listener started for #%s", target_channel)

        # Keep this coroutine alive until stop is requested or the chat dies.
        while not self._stop.is_set():
            # If config changed, break so supervisor reconnects with new settings.
            cur = self._effective_twitch_config()
            if cur != eff:
                log.info("Twitch config changed; reconnecting")
                break
            if not chat.is_connected():
                if self.status.connected:
                    self.status.connected = False
                    raise RuntimeError("Twitch chat disconnected")
            await asyncio.sleep(1)

        # Graceful stop
        try:
            chat.stop()
        except Exception:
            pass
        try:
            await twitch.close()
        except Exception:
            pass

    def _load_tokens(self) -> tuple[str | None, str | None]:
        path = self.settings.token_file
        if not path.exists():
            return None, None
        try:
            import json

            data = json.loads(path.read_text(encoding="utf-8"))
            token = data.get("access_token") or data.get("token")
            refresh = data.get("refresh_token")
            if token:
                return str(token), (str(refresh) if refresh else None)
        except Exception as e:
            log.warning("Failed to read Twitch token file: %s", e)
        return None, None

    def save_tokens(self, token: str, refresh: str | None) -> None:
        import json

        path = self.settings.token_file
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"access_token": token, "refresh_token": refresh}, indent=2) + "\n",
            encoding="utf-8",
        )
        tmp.replace(path)

    def _is_allowed(self, username: str, badges: set[str], text: str = "") -> tuple[bool, str]:
        cfg = self.config.snapshot()
        uname = username.lower()
        allow_users = {str(u).lower() for u in cfg.get("allowed_users", [])}
        if uname in allow_users:
            return True, "allowlist"
        if cfg.get("allow_mods") and ("moderator" in badges or "broadcaster" in badges):
            return True, "mod/broadcaster"
        if cfg.get("allow_vips") and "vip" in badges:
            return True, "vip"
        # Trusted bot announcements (e.g. StreamElements redeems)
        trusted = {str(u).lower() for u in cfg.get("trusted_bots", [])}
        if cfg.get("allow_trusted_bots") and uname in trusted:
            keywords = [str(k).lower() for k in cfg.get("bot_redeem_keywords", []) if str(k).strip()]
            if not keywords:
                return True, "trusted-bot"
            norm = _normalize_for_match(text)
            if any(k in norm for k in keywords):
                return True, "trusted-bot"
            return False, "trusted-bot-no-keyword"
        return False, "not-allowlisted"

    def _cooldown_ok(self, username: str) -> bool:
        cfg = self.config.snapshot()
        cd = int(cfg.get("per_user_cooldown_seconds") or 0)
        if cd <= 0:
            return True
        now = time.time()
        last = self._cooldowns.get(username.lower(), 0.0)
        if now - last < cd:
            return False
        self._cooldowns[username.lower()] = now
        return True

    async def _handle_chat_message(self, msg: Any) -> None:
        # `msg` is twitchAPI.chat.ChatMessage; keep access defensive.
        try:
            username = str(getattr(msg.user, "name", "") or getattr(msg.user, "display_name", "")).lower()
            text = str(getattr(msg, "text", "") or "")
            badges_raw = getattr(msg.user, "badges", None) or {}
            # badges may be dict-like or other structure depending on twitchAPI version
            if isinstance(badges_raw, dict):
                badges = {str(k).lower() for k in badges_raw.keys()}
            else:
                badges = set()
            # broadcaster flag isn't always a badge in the same way; be permissive
            if getattr(msg.user, "mod", False):
                badges.add("moderator")
            if getattr(msg.user, "vip", False):
                badges.add("vip")
        except Exception as e:
            log.warning("Could not parse chat message: %s", e)
            return

        if not username:
            return

        self.status.messages_seen += 1
        self.status.last_message_at = time.time()

        cfg = self.config.snapshot()
        if not cfg.get("enabled", True):
            self.status.messages_filtered += 1
            self._record("filtered", user=username, reason="disabled", text=text)
            return

        if cfg.get("ignore_commands", True) and text.startswith("!"):
            self.status.messages_filtered += 1
            self._record("filtered", user=username, reason="command", text=text)
            return

        # Anti-abuse / noise filters (apply before cooldown so spam doesn't burn state as much)
        blocked_words = [str(w) for w in cfg.get("blocked_words", []) if str(w).strip()]
        if _is_blocked_message(text, blocked_words):
            self.status.messages_filtered += 1
            self._record("filtered", user=username, reason="blocked-word", text=text)
            return

        max_run = int(cfg.get("max_repeated_char_run") or 0)
        if cfg.get("ignore_repeated_chars", True) and _has_repeated_char_spam(text, max_run):
            self.status.messages_filtered += 1
            self._record("filtered", user=username, reason="repeated-chars", text=text)
            return

        min_len = int(cfg.get("min_message_length") or 0)
        if min_len > 0 and len(_normalize_for_match(text)) < min_len:
            self.status.messages_filtered += 1
            self._record("filtered", user=username, reason="too-short", text=text)
            return

        allowed, why = self._is_allowed(username, badges, text)
        if not allowed:
            self.status.messages_filtered += 1
            self._record("filtered", user=username, reason=why, text=text)
            return

        if not self._cooldown_ok(username):
            self.status.messages_filtered += 1
            self._record("filtered", user=username, reason="cooldown", text=text)
            return

        clean = _sanitize_for_tts(text, int(cfg.get("max_message_length") or 300))
        if not clean:
            self.status.messages_filtered += 1
            self._record("filtered", user=username, reason="empty-after-sanitize", text=text)
            return

        if cfg.get("monitor_only", False):
            self.status.messages_filtered += 1
            self._record("monitor", user=username, reason=why, text=clean)
            return

        self._record("forwarded", user=username, reason=why, text=clean)
        try:
            await self.on_message(username, clean, {"badges": sorted(badges), "reason": why})
            self.status.messages_forwarded += 1
        except Exception as e:
            self.status.last_error = str(e)
            self._record("error", user=username, message=f"handler failed: {e}")
            log.exception("Message handler failed: %s", e)
