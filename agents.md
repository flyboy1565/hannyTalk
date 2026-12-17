# AGENTS.md — Twitch Whitelisted TTS Bridge (FastAPI + twitchAPI + Speaker.bot)

## Project Overview
A lightweight, containerized Python service designed for a **Windows + Docker Desktop** end user who runs **Speaker.bot** natively on Windows.
- **Purpose:** Monitors a Twitch channel's chat using `twitchAPI`, checks senders against a configurable allowlist (and optional badge rules), and forwards approved messages to Speaker.bot's local WebSocket server (`ws://host.docker.internal:7680/`) on the Windows host.
- **Control Plane:** FastAPI serves both a REST API and a single-page HTML/JS admin dashboard on `http://localhost:8000` so the Windows user can manage allowed usernames, toggle command prefixes, test audio, and inspect connection health without editing config files manually.

---

## Target Architecture & Directory Layout

```text
.
├── AGENTS.md
├── Dockerfile
├── docker-compose.yml
├── .env.example
├── README.md
├── requirements.txt
├── data/                     # Gitignored persistent volume mount (config.json, tokens.json)
└── app/
    ├── __init__.py
    ├── main.py               # FastAPI app, lifespan startup/shutdown, HTML UI + REST routes
    ├── config.py             # Pydantic settings + thread/async-safe JSON config persistence
    ├── speakerbot.py         # Persistent WebSocket client with auto-reconnect to Speaker.bot
    ├── twitch_listener.py    # twitchAPI EventSub/Chat monitor + allowlist & sanitization logic
    └── static/
        └── index.html        # Clean, dark-mode self-contained Web UI (vanilla HTML/CSS/JS)