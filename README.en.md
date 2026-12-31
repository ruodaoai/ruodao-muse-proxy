# Muse Proxy — Ruodao Desktop Plugin

> English docs | [中文文档](./README.md)

A **Ruodao Agent desktop plugin** that wraps [ruodaomuse2api](https://github.com/ruodaoai/ruodaomuse2api) (MIT, vendored under `muse2api/`) into a one-click local service. It turns your muse.ai web quotas for **chat, image generation and video generation** into a local OpenAI-compatible API and connects it to Ruodao Agent in one click.

## Highlights

- **One-click dependency install**: finds Python 3, creates an isolated venv and installs FastAPI / uvicorn / requests / websocket-client (falls back through pip mirrors).
- **Local OpenAI-compatible API**: default `http://127.0.0.1:18610/v1`; models `muse-spark` (chat), `muse-image` / `muse-image-2.0` (image), `muse-video` / `muse-video-2.0` (video).
- **Account pool with auto scheduling**: log in through an embedded browser or import cookies; multiple accounts can be enabled at once and are rotated least-recently-used, one in-flight request per account.
- **Studio workbench**: account usage, weekly reset date and video stats; chat, image and video generation; network proxy per account; group chat with four modes (parallel discussion / review flow / A2A relay / commander dispatch).
- **Local-first privacy**: accounts, sessions, tasks, media and API keys stay in the local data directory (`%APPDATA%\Ruodao Agent\muse-proxy` by default).
- **Auto-start with Ruodao**: an optional resident service starts the proxy when Ruodao Agent launches; toggle it off in the plugin page if you prefer manual start.

## Install

### From the Ruodao plugin market (recommended)

1. Open Ruodao Desktop → **Plugin Market** → search for **Muse Proxy** (Muse 反代).
2. Click **Install**; the plugin workbench opens automatically.
3. Click **Install dependencies** (about 30–90 s the first time).
4. Click **Start service**; the status card shows the API Base, API key and account count.
5. Click **Open console**, then sign in or import a muse.ai account.
6. Click **Connect to Agent**; `muse-spark` / `muse-image` / `muse-video` appear in model management.

### From source (developers)

- Clone this repository and import the directory as a local plugin in Ruodao Desktop (the directory contains `ruodao-plugin.json`).
- Command-line checks (Node.js 18+ and Python 3 required):

```powershell
'{}' | node bin/muse.mjs status
'{}' | node bin/muse.mjs install
'{}' | node bin/muse.mjs start
'{}' | node bin/muse.mjs doctor
```

## Local API

- **Base URL**: `http://127.0.0.1:18610/v1` (the port automatically increments if occupied; use the value shown in the workbench/console)
- **Auth**: `Authorization: Bearer <local API key>` (an `m2a_` key is generated on first start)
- **Endpoints**:
  - `GET /v1/models`
  - `POST /v1/chat/completions`, `POST /v1/responses`, `POST /v1/messages`
  - `POST /v1/images/generations`, `POST /v1/images/edits`, `POST /v1/images/tasks`
  - `POST /v1/videos`, `POST /v1/videos/generations`, `GET /v1/videos/{id}`, `GET /v1/videos/{id}/content`
  - Health: `GET /healthz`, `GET /readyz`
- **Admin console**: `http://127.0.0.1:<port>/admin`

> The local API is intended for local programs only. Do not expose the port or API key to the public internet, and follow muse.ai's terms of service.

## Directory layout

```text
muse-proxy/
├─ ruodao-plugin.json       # Ruodao plugin manifest (commands / resident service / permissions)
├─ plugin.json              # Plugin metadata
├─ ui.json                  # Workbench entry configuration
├─ bin/
│  ├─ muse.mjs              # Plugin commands: status / install / start / stop / restart / register / doctor / log / uninstall
│  ├─ service.mjs           # Resident service entry started with Ruodao
│  ├─ core.mjs              # Shared helpers
│  └─ muse-session.exe      # Native Muse protocol session helper (Rust)
├─ web/                     # Plugin workbench UI (studio / rooms / workbench)
├─ muse2api/                # Local OpenAI-compatible service (FastAPI, vendored from ruodaomuse2api)
└─ native/                  # Rust source for muse-session
```

## Development

- Plugin commands speak JSON over stdin/stdout: `'{}' | node bin/muse.mjs <cmd>`.
- `test_*.py` / `test_*.mjs` are manual/integration test scripts that may need local dependencies and a signed-in account; they are not a unit-test suite.
- After editing plugin files, close and reopen the Muse Proxy tab in Ruodao Desktop to reload the UI. When updating the Python service, restart the plugin service while idle; no desktop update is required.

## License & Credits

- Plugin code: [MIT License](./LICENSE).
- `muse2api/` is vendored from [ruodaoai/ruodaomuse2api](https://github.com/ruodaoai/ruodaomuse2api) (MIT, see `muse2api/LICENSE`); parts of the UI design were inspired by `ldjx7/multi-agent-account-manager`.
- `native/` keeps the upstream LICENSE-APACHE / NOTICE notices.

## Changelog

See the Chinese [README.md](./README.md) for the full version-by-version changelog (latest: 1.14.0 — usage, reset dates and the group chat workbench).
