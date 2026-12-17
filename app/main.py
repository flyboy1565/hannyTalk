from __future__ import annotations

import asyncio
import logging
import secrets
import socket
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import config_store, settings
from .speakerbot import SpeakerBotClient
from .tts import TTSService
from .twitch_listener import TwitchListener

logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
log = logging.getLogger("hannyTalk")

speakerbot = SpeakerBotClient(settings.speakerbot_ws_url, settings.speakerbot_voice)
tts = TTSService(settings, config_store, speakerbot)

# In-memory OAuth state for the Twitch connect flow (fine for single-user local app).
_oauth_states: dict[str, float] = {}
_OAUTH_STATE_TTL = 600.0


async def _handle_tts_message(username: str, text: str, meta: dict[str, Any]) -> None:
    """Bridge callback: forward an approved chat message to TTS."""
    # Prefix with username for context; keep it short and natural.
    spoken = f"{username} says: {text}"
    user_cfg = config_store.user_voice_config(username)
    backend = (user_cfg.get("backend") or "").strip().lower() or None
    if backend == "default":
        backend = None
    voice = user_cfg.get("voice") or None
    rate = user_cfg.get("rate")
    pitch = user_cfg.get("pitch")
    result = await tts.speak(spoken, voice=voice, rate=rate, pitch=pitch, backend=backend)
    if not result.get("ok"):
        log.warning("TTS failed for %s: %s", username, result.get("error"))


twitch_listener = TwitchListener(settings, config_store, _handle_tts_message)


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("Starting hannyTalk bridge")
    log.info("Data dir: %s", settings.data_path)
    # Apply runtime config overrides to speakerbot.
    speakerbot.configure(url=config_store.speakerbot_ws_url(), voice=config_store.speakerbot_voice())
    await speakerbot.start()
    await tts.start()
    await twitch_listener.start()
    try:
        yield
    finally:
        log.info("Shutting down hannyTalk bridge")
        await twitch_listener.stop()
        await tts.stop()
        await speakerbot.stop()


app = FastAPI(title="hannyTalk", version="0.1.0", lifespan=lifespan)

STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------- UI ----------


@app.get("/", response_class=HTMLResponse)
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


# ---------- Status / config API ----------


@app.get("/api/status")
async def get_status() -> dict[str, Any]:
    cfg = config_store.snapshot()
    tts_status = tts.status_dict()
    return {
        "ok": True,
        "twitch": twitch_listener.status_dict(),
        "speakerbot": tts_status.get("speakerbot") or speakerbot.status_dict(),
        "tts": tts_status,
        "config": {
            "enabled": cfg.get("enabled", True),
            "allowed_users": cfg.get("allowed_users", []),
            "allow_mods": cfg.get("allow_mods", False),
            "allow_vips": cfg.get("allow_vips", False),
            "ignore_commands": cfg.get("ignore_commands", True),
            "max_message_length": cfg.get("max_message_length", 300),
            "per_user_cooldown_seconds": cfg.get("per_user_cooldown_seconds", 5),
            "tts_backend": config_store.tts_backend(),
            "speakerbot_ws_url": config_store.speakerbot_ws_url(),
            "speakerbot_voice": config_store.speakerbot_voice(),
            "local_tts_voice": cfg.get("local_tts_voice", "en-us"),
            "local_tts_rate": cfg.get("local_tts_rate", 170),
            "local_tts_pitch": cfg.get("local_tts_pitch", 50),
            "local_tts_volume": cfg.get("local_tts_volume", 100),
            "user_voices": cfg.get("user_voices", {}),
            "twitch_client_id": str(cfg.get("twitch_client_id") or settings.twitch_client_id),
            "twitch_client_secret_set": bool(cfg.get("twitch_client_secret") or settings.twitch_client_secret),
            "twitch_channel": str(cfg.get("twitch_channel") or settings.twitch_channel),
            "twitch_redirect_uri": str(cfg.get("twitch_redirect_uri") or settings.twitch_redirect_uri),
            "blocked_words": cfg.get("blocked_words", []),
            "ignore_repeated_chars": cfg.get("ignore_repeated_chars", True),
            "max_repeated_char_run": cfg.get("max_repeated_char_run", 4),
            "min_message_length": cfg.get("min_message_length", 0),
            "allow_trusted_bots": cfg.get("allow_trusted_bots", True),
            "trusted_bots": cfg.get("trusted_bots", []),
            "bot_redeem_keywords": cfg.get("bot_redeem_keywords", []),
            "monitor_only": cfg.get("monitor_only", False),
        },
        "env": {
            "twitch_channel": settings.twitch_channel,
            "twitch_client_id_set": bool(settings.twitch_client_id),
            "twitch_client_secret_set": bool(settings.twitch_client_secret),
            "twitch_redirect_uri": settings.twitch_redirect_uri,
            "data_dir": str(settings.data_path),
        },
    }


class ConfigPatch(BaseModel):
    enabled: bool | None = None
    allowed_users: list[str] | str | None = None
    allow_mods: bool | None = None
    allow_vips: bool | None = None
    ignore_commands: bool | None = None
    max_message_length: int | None = Field(default=None, ge=0, le=2000)
    per_user_cooldown_seconds: int | None = Field(default=None, ge=0, le=3600)
    tts_backend: str | None = None
    speakerbot_ws_url: str | None = None
    speakerbot_voice: str | None = None
    local_tts_voice: str | None = None
    local_tts_rate: int | None = Field(default=None, ge=80, le=450)
    local_tts_pitch: int | None = Field(default=None, ge=0, le=99)
    local_tts_volume: int | None = Field(default=None, ge=0, le=200)
    user_voices: dict[str, dict[str, Any]] | None = None
    twitch_client_id: str | None = None
    twitch_client_secret: str | None = None
    twitch_channel: str | None = None
    twitch_redirect_uri: str | None = None
    blocked_words: list[str] | str | None = None
    ignore_repeated_chars: bool | None = None
    max_repeated_char_run: int | None = Field(default=None, ge=0, le=50)
    min_message_length: int | None = Field(default=None, ge=0, le=500)
    allow_trusted_bots: bool | None = None
    trusted_bots: list[str] | str | None = None
    bot_redeem_keywords: list[str] | str | None = None
    monitor_only: bool | None = None


@app.patch("/api/config")
async def patch_config(patch: ConfigPatch) -> dict[str, Any]:
    data = patch.model_dump(exclude_none=True)
    updated = config_store.update(data)
    # Apply speakerbot changes live.
    if "speakerbot_ws_url" in data or "speakerbot_voice" in data:
        old_url = speakerbot.url
        speakerbot.configure(
            url=config_store.speakerbot_ws_url(),
            voice=config_store.speakerbot_voice(),
        )
        # If URL changed, restart connection.
        if speakerbot.url != old_url:
            await speakerbot.stop()
            await speakerbot.start()
    # Apply Twitch setting changes live (listener will reconnect using effective config).
    if any(k in data for k in ("twitch_client_id", "twitch_client_secret", "twitch_channel", "twitch_redirect_uri")):
        await twitch_listener.stop()
        await twitch_listener.start()
    tts.refresh_status()
    return {"ok": True, "config": updated}


class UserRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)


@app.post("/api/allowlist/add")
async def allowlist_add(req: UserRequest) -> dict[str, Any]:
    updated = config_store.add_user(req.username)
    return {"ok": True, "allowed_users": updated["allowed_users"]}


@app.post("/api/allowlist/remove")
async def allowlist_remove(req: UserRequest) -> dict[str, Any]:
    updated = config_store.remove_user(req.username)
    return {"ok": True, "allowed_users": updated["allowed_users"]}


@app.get("/api/events")
async def get_events() -> dict[str, Any]:
    return {"ok": True, "events": twitch_listener.recent_events()}


# ---------- TTS / Speaker.bot actions ----------


def _check_ws_reachable(url: str, timeout: float = 1.5) -> dict[str, Any]:
    """Quick TCP reachability check for a ws:// or wss:// URL."""
    parsed = urlparse(url)
    host = parsed.hostname
    if not host:
        return {"ok": False, "error": "Invalid URL (missing host)"}
    port = parsed.port or (443 if parsed.scheme == "wss" else 80)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return {"ok": True, "host": host, "port": port}
    except Exception as e:
        return {"ok": False, "host": host, "port": port, "error": str(e)}


class SpeakRequest(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    voice: str | None = None
    rate: int | None = Field(default=None, ge=80, le=450)
    pitch: int | None = Field(default=None, ge=0, le=99)
    backend: str | None = None


@app.post("/api/speakerbot/speak")
async def speakerbot_speak(req: SpeakRequest) -> dict[str, Any]:
    result = await tts.speak(req.text, voice=req.voice, rate=req.rate, pitch=req.pitch, backend=req.backend)
    if not result.get("ok"):
        raise HTTPException(status_code=503, detail=result.get("error", "Speak failed"))
    return {"ok": True, **result}


@app.get("/api/speakerbot/check")
async def speakerbot_check() -> dict[str, Any]:
    url = config_store.speakerbot_ws_url()
    reach = await asyncio.to_thread(_check_ws_reachable, url)
    return {"ok": True, "url": url, "reachable": reach}


@app.post("/api/speakerbot/reconnect")
async def speakerbot_reconnect() -> dict[str, Any]:
    url = config_store.speakerbot_ws_url()
    reach = await asyncio.to_thread(_check_ws_reachable, url)
    speakerbot.configure(url=url, voice=config_store.speakerbot_voice())
    await speakerbot.stop()
    await speakerbot.start()
    # Give the connector a moment to establish.
    await asyncio.sleep(0.6)
    status = speakerbot.status_dict()
    return {"ok": True, "reachable": reach, "status": status, "tts": tts.status_dict()}


@app.get("/api/tts/voices")
async def tts_voices() -> dict[str, Any]:
    return {"ok": True, "backend": config_store.tts_backend(), "voices": await tts.list_local_voices()}


@app.post("/api/tts/test")
async def tts_test(req: SpeakRequest) -> dict[str, Any]:
    result = await tts.speak(req.text, voice=req.voice, rate=req.rate, pitch=req.pitch, backend=req.backend)
    if not result.get("ok"):
        raise HTTPException(status_code=503, detail=result.get("error", "Speak failed"))
    return {"ok": True, **result}


# ---------- Twitch OAuth (user token for chat) ----------


def _prune_oauth_states() -> None:
    now = time.time()
    expired = [k for k, ts in _oauth_states.items() if now - ts > _OAUTH_STATE_TTL]
    for k in expired:
        _oauth_states.pop(k, None)


@app.get("/api/twitch/auth/url")
async def twitch_auth_url() -> dict[str, Any]:
    """Return the Twitch authorization URL the user should open in a browser."""
    cfg = config_store.snapshot()
    client_id = str(cfg.get("twitch_client_id") or settings.twitch_client_id).strip()
    redirect_uri = str(cfg.get("twitch_redirect_uri") or settings.twitch_redirect_uri).strip()
    if not client_id:
        raise HTTPException(status_code=400, detail="Twitch client id is not configured")
    if not redirect_uri:
        raise HTTPException(status_code=400, detail="Twitch redirect URI is not configured")

    _prune_oauth_states()
    state = secrets.token_urlsafe(24)
    _oauth_states[state] = time.time()

    from urllib.parse import urlencode

    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "chat:read chat:edit",
        "state": state,
        "force_verify": "false",
    }
    url = "https://id.twitch.tv/oauth2/authorize?" + urlencode(params)
    return {"ok": True, "url": url, "state": state}


@app.get("/api/twitch/auth/callback")
async def twitch_auth_callback(
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    error_description: str | None = None,
) -> HTMLResponse:
    """OAuth callback endpoint. Exchanges code for tokens and stores them."""
    if error:
        msg = f"Twitch auth error: {error} - {error_description or ''}".strip()
        return HTMLResponse(_callback_html(False, msg), status_code=400)

    if not code or not state:
        return HTMLResponse(_callback_html(False, "Missing code or state."), status_code=400)

    _prune_oauth_states()
    if state not in _oauth_states:
        return HTMLResponse(_callback_html(False, "Invalid or expired OAuth state. Try again."), status_code=400)
    _oauth_states.pop(state, None)

    cfg = config_store.snapshot()
    client_id = str(cfg.get("twitch_client_id") or settings.twitch_client_id).strip()
    client_secret = str(cfg.get("twitch_client_secret") or settings.twitch_client_secret).strip()
    redirect_uri = str(cfg.get("twitch_redirect_uri") or settings.twitch_redirect_uri).strip()
    if not client_id or not client_secret:
        return HTMLResponse(_callback_html(False, "Twitch client credentials are not configured on the server."), status_code=500)

    # Exchange code for token.
    try:
        import httpx

        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                "https://id.twitch.tv/oauth2/token",
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code": code,
                    "grant_type": "authorization_code",
                    "redirect_uri": redirect_uri,
                },
            )
        if resp.status_code != 200:
            return HTMLResponse(
                _callback_html(False, f"Token exchange failed ({resp.status_code}): {resp.text[:500]}"),
                status_code=400,
            )
        payload = resp.json()
        access_token = payload.get("access_token")
        refresh_token = payload.get("refresh_token")
        if not access_token:
            return HTMLResponse(_callback_html(False, f"No access_token in response: {payload}"), status_code=400)

        twitch_listener.save_tokens(access_token, refresh_token)

        # Restart the listener so it picks up the new token.
        await twitch_listener.stop()
        await twitch_listener.start()

        return HTMLResponse(_callback_html(True, "Twitch connected. You can close this tab and return to the dashboard."))
    except Exception as e:
        log.exception("Twitch auth callback failed: %s", e)
        return HTMLResponse(_callback_html(False, f"Callback failed: {e}"), status_code=500)


def _callback_html(ok: bool, message: str) -> str:
    color = "#4ade80" if ok else "#f87171"
    title = "Twitch Connected" if ok else "Twitch Connection Failed"
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<style>
  body{{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:#0f1115;color:#e7e7ea;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}}
  .card{{max-width:560px;padding:28px 32px;background:#171923;border:1px solid #2a2f3a;border-radius:14px;box-shadow:0 10px 30px rgba(0,0,0,.35)}}
  h1{{margin:0 0 10px;font-size:22px;color:{color}}}
  p{{margin:0 0 18px;line-height:1.5;color:#cfd3dc;word-break:break-word}}
  a{{color:#93c5fd}}
</style></head>
<body><div class="card">
  <h1>{title}</h1>
  <p>{message}</p>
  <p><a href="/">Back to dashboard</a></p>
</div></body></html>"""


# ---------- Simple health endpoint ----------


@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "ts": time.time()}
