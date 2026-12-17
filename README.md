# hannyTalk

A small, local **Twitch chat → Speaker.bot TTS bridge**.

It watches a Twitch channel for chat messages, filters them by an allowlist (and optional mod/VIP rules), and forwards approved messages to **Speaker.bot** over its WebSocket API so they can be spoken out loud.

This project is designed for a **Windows + Docker Desktop** setup where:

- **hannyTalk** runs in a Docker container
- **Speaker.bot** runs natively on Windows
- the web dashboard is opened on the Windows machine at `http://localhost:8000`

---

## What it does

- Connects to a Twitch channel's chat (via `twitchAPI`)
- Applies simple safety/quality filters:
  - allowlist of Twitch usernames
  - optional allow mods/broadcaster
  - optional allow VIPs
  - optional ignore `!commands`
  - per-user cooldown
  - max message length + basic sanitization (whitespace/URL cleanup)
- Sends approved messages to Speaker.bot's WebSocket server (`Speak` request)
- Provides a local web dashboard to:
  - see Twitch/Speaker.bot connection status
  - connect Twitch (OAuth)
  - manage the allowlist
  - toggle filtering behavior
  - send a test TTS message
  - view recent chat/filter events

Runtime state (allowlist, toggles, Twitch tokens) is persisted to `./data/`.

---

## Architecture

```text
Twitch Chat  -->  hannyTalk (FastAPI + twitchAPI)  -->  Speaker.bot (WebSocket)  -->  TTS / Audio
                         |
                         +--> Web UI / REST API (localhost:8000)
                         +--> ./data/config.json + ./data/tokens.json
```

### Key files

```text
.
├── Dockerfile
├── docker-compose.yml
├── .env.example
├── requirements.txt
├── data/                     # persisted runtime config/tokens (gitignored)
└── app/
    ├── main.py               # FastAPI app, API routes, OAuth callback, UI serving
    ├── config.py             # env settings + JSON-backed runtime config store
    ├── twitch_listener.py    # Twitch chat listener + filtering rules
    ├── speakerbot.py         # Speaker.bot WebSocket client with reconnect
    └── static/
        └── index.html        # self-contained dashboard (vanilla HTML/CSS/JS)
```

---

## Prerequisites

### On Windows

1. **Docker Desktop** (with Linux containers / WSL2 backend)
2. **Speaker.bot** running natively on Windows
3. A **Twitch account** and a Twitch application (for OAuth client credentials)

### Speaker.bot setup

In Speaker.bot:

1. Open **Settings / WebSocket Server** (naming may vary by version)
2. Enable the WebSocket server
3. Note the port (default is commonly `7580`)
4. Make sure Speaker.bot is running while you use hannyTalk

When hannyTalk runs inside Docker Desktop, it reaches the Windows host via `host.docker.internal`.  
The default URL used by this project is:

```text
ws://host.docker.internal:7580/
```

If your Speaker.bot WebSocket uses a different port, update it in `.env` or in the web UI.

---

## Twitch setup (required for chat listening)

You need a Twitch application so hannyTalk can obtain a user token to read chat.

1. Go to the Twitch Developer Console: <https://dev.twitch.tv/console/apps>
2. Create an application
3. Set an OAuth redirect URL. For local use with this project, use:
   ```text
   http://localhost:8000/api/twitch/auth/callback
   ```
4. Copy the **Client ID** and generate a **Client Secret**
5. Put them in your `.env` file (see below)

> The app requests the `chat:read` and `chat:edit` scopes. `chat:read` is needed to receive chat messages; `chat:edit` is included for compatibility/future extension.

---

## Quick start (Docker Desktop on Windows)

### 1. Clone / copy the project

Place the project in a folder on your machine, e.g.:

```text
C:\Users\<you>\projects\hannyTalk
```

### 2. Create your `.env`

Copy the example file:

```powershell
Copy-Item .env.example .env
```

Then edit `.env` and fill in at least:

```env
TWITCH_CLIENT_ID=your_client_id_here
TWITCH_CLIENT_SECRET=your_client_secret_here
TWITCH_CHANNEL=your_channel_name
TWITCH_REDIRECT_URI=http://localhost:8000/api/twitch/auth/callback
```

Optional (defaults shown):

```env
SPEAKERBOT_WS_URL=ws://host.docker.internal:7580/
ALLOWED_USERS=alice,bob
ALLOW_MODS=false
ALLOW_VIPS=false
IGNORE_COMMANDS=true
MAX_MESSAGE_LENGTH=300
PER_USER_COOLDOWN_SECONDS=5
```

### 3. Start the app

From the project folder:

```powershell
docker compose up --build
```

**WSL2 / Linux (WSLg audio) option:** if you want local TTS without Speaker.bot, use the WSLg override (mounts PulseAudio and uses `espeak-ng` in the container):

```bash
docker compose -f docker-compose.yml -f docker-compose.wslg.yml up --build -d
```

### 4. Open the dashboard

Open:

```text
http://localhost:8000
```

### 5. Connect Twitch

In the dashboard:

1. Click **Connect Twitch**
2. Authorize the app in the browser tab that opens
3. You should be redirected back to a success page
4. Return to the dashboard and confirm Twitch shows as connected

### 6. Add allowed users and test

- Add one or more Twitch usernames to the allowlist
- Click **Speak** in the "Test TTS" box to confirm Speaker.bot playback works
- Send a chat message from an allowlisted account and confirm it is forwarded

---

## Configuration reference

### Environment variables (`.env`)

These are read at process start:

| Variable | Default | Description |
|---|---|---|
| `APP_HOST` | `0.0.0.0` | Host interface FastAPI binds to |
| `APP_PORT` | `8000` | Port FastAPI listens on |
| `LOG_LEVEL` | `INFO` | Logging level (`DEBUG`, `INFO`, `WARNING`, etc.) |
| `DATA_DIR` | `/app/data` | Directory for persisted config/tokens |
| `TWITCH_CLIENT_ID` | *(empty)* | Twitch app client ID |
| `TWITCH_CLIENT_SECRET` | *(empty)* | Twitch app client secret |
| `TWITCH_CHANNEL` | *(empty)* | Twitch channel login to monitor |
| `TWITCH_REDIRECT_URI` | `http://localhost:8000/api/twitch/auth/callback` | OAuth callback URL (must match Twitch app config) |
| `SPEAKERBOT_WS_URL` | `ws://host.docker.internal:7580/` | Speaker.bot WebSocket URL |
| `SPEAKERBOT_VOICE` | *(empty)* | Optional Speaker.bot voice alias |
| `ALLOWED_USERS` | *(empty)* | Comma-separated allowlist seed (used on first run only) |
| `ALLOW_MODS` | `false` | Allow mods/broadcaster by default |
| `ALLOW_VIPS` | `false` | Allow VIPs by default |
| `IGNORE_COMMANDS` | `true` | Ignore messages starting with `!` |
| `MAX_MESSAGE_LENGTH` | `300` | Max chars sent to TTS |
| `PER_USER_COOLDOWN_SECONDS` | `5` | Per-user cooldown (`0` disables) |

### Runtime config (`data/config.json`)

The dashboard edits runtime settings and saves them to `data/config.json`.  
These values take effect immediately (and persist across restarts):

- bridge enabled/disabled
- allowlist
- mod/VIP/command/cooldown/length rules
- Speaker.bot URL/voice overrides

### Tokens (`data/tokens.json`)

Twitch OAuth tokens are stored in `data/tokens.json` after you complete the Connect Twitch flow.  
This file is gitignored and should be treated as sensitive.

---

## Web UI & API

The dashboard is served at:

- `http://localhost:8000/`

Useful API endpoints (for debugging/automation):

- `GET /api/health` — simple health check
- `GET /api/status` — Twitch/Speaker.bot/config status snapshot
- `GET /api/events` — recent chat/filter events
- `PATCH /api/config` — update runtime config
- `POST /api/allowlist/add` — add a username (`{"username":"name"}`)
- `POST /api/allowlist/remove` — remove a username
- `POST /api/speakerbot/speak` — send test TTS (`{"text":"Hello"}`)
- `POST /api/speakerbot/reconnect` — reconnect Speaker.bot websocket
- `GET /api/twitch/auth/url` — get Twitch OAuth URL
- `GET /api/twitch/auth/callback` — OAuth callback (used by Twitch)

---

## How filtering works

For each incoming chat message:

1. Ignore empty/system-unusable messages
2. If bridge is disabled → filter
3. If message starts with `!` and command filtering is enabled → filter
4. Allow if:
   - username is in allowlist, OR
   - user is mod/broadcaster and mod rule is enabled, OR
   - user is VIP and VIP rule is enabled
5. Apply per-user cooldown
6. Sanitize text (collapse whitespace/control chars, remove URLs, trim length)
7. Forward to Speaker.bot as:
   ```text
   <username> says: <message>
   ```

The dashboard "Recent chat events" table shows forwarded/filtered/error events to make tuning easy.

---

## Running locally (without Docker)

This is mainly for development. On Windows, Docker is the recommended path for the intended setup.

```bash
python -m venv .venv
# Linux/macOS:
source .venv/bin/activate
# Windows (PowerShell):
# .venv\Scripts\Activate.ps1

pip install -r requirements.txt
cp .env.example .env  # then edit .env
mkdir -p data
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

If running outside Docker on the same Windows machine as Speaker.bot, you may want:

```env
SPEAKERBOT_WS_URL=ws://127.0.0.1:7580/
```

---

## Troubleshooting

### Speaker.bot shows "Disconnected"

- Confirm Speaker.bot is running on Windows
- Confirm Speaker.bot's WebSocket server is enabled
- Confirm the port matches (default `7580`)
- If running in Docker, use `ws://host.docker.internal:7580/` (not `127.0.0.1`)
- Use the **Reconnect** button after changing the URL

### Twitch shows "Not configured"

Make sure `.env` contains:

- `TWITCH_CLIENT_ID`
- `TWITCH_CLIENT_SECRET`
- `TWITCH_CHANNEL`

Then restart the container:

```powershell
docker compose down
docker compose up --build
```

### "Connect Twitch" fails or callback errors

- Ensure `TWITCH_REDIRECT_URI` in `.env` exactly matches the redirect URL configured in the Twitch Developer Console
- For local use, both should usually be:
  `http://localhost:8000/api/twitch/auth/callback`
- If you changed `.env`, restart the container

### Messages are seen but not spoken

- Check the allowlist (usernames are case-insensitive, no `@` needed)
- Check whether "Ignore commands" is filtering `!` messages
- Check cooldown settings
- Check the **Recent chat events** table for the filter reason
- Use the **Test TTS** button to confirm Speaker.bot itself is reachable

### Token/auth issues after a long time

Delete `data/tokens.json` and use **Connect Twitch** again (this forces a fresh OAuth token).

---

## Security notes

- This app is intended for **local use** on a trusted machine.
- It does **not** include authentication on the dashboard/API.
- Do not expose port `8000` to the public internet.
- Treat `.env` and `data/tokens.json` as secrets (they are gitignored).

---

## Development notes

- The Speaker.bot client auto-reconnects with backoff.
- The Twitch listener supervises its connection and reports status/errors to the UI.
- Runtime config is stored as JSON (`data/config.json`) using atomic writes.
- The UI is a single static HTML file (no frontend build step).

---

## License

No license file is included yet. Add a `LICENSE` file if you plan to distribute this project.
