docker compose stop backend
docker compose run --rm backend python migrate_db.py --dry-run
docker compose run --rm backend python migrate_db.py
docker compose up -d backend

# 🎧 Persona — Telegram Mini App Music Chart

A Telegram Mini App (TMA) for the **Persona** group, powered by **PersonaBot**.

* Drop an **MP3** in the group → the bot grabs its metadata and puts it on the chart
  (a **duplicate** — same title & artist — is skipped)
* Enriched automatically from **last.fm**: cover art and global listeners
* Vote with **5 stars** — each new vote earns the voter **1 point** (re-rating earns none)
* Chart tabs: **🔥 Trending · ✨ New · 🏆 Top**
* **Playlists** — everyone's lists are public, press **Play** and the bot sends
  every track (in order) to your **private chat with the bot**
* **Podium** of the top-3 voters; they can **📌 pin** a song for everyone —
  clicking a pinned card deep-links to that song's message in Telegram
* User profiles = circle avatar with the person's initials
* UI: React + Vite + Tailwind + **daisyUI** (dark, glassmorphism, mobile-first)
* API: FastAPI + **aiogram 3** + SQLAlchemy + **SQLite** (WAL)

```
persona/
├── docker-compose.yml  ← one-command production run
├── backend/            FastAPI + aiogram
│   ├── .env.example    ← copy to .env and edit (token, proxy, …)
│   ├── config.py       every setting in one place
│   ├── main.py         app entry (also serves frontend/dist if built)
│   ├── models.py       User / Song / Vote / Playlist / PlaylistSong / Pin
│   ├── bot/            aiogram handlers + playlist playback engine
│   └── api/            REST endpoints (auth, songs, playlists, pins, users)
└── frontend/           React (vite) + daisyUI — runs on :3000
```

## Ports

| Service  | Port | Notes                                        |
|----------|------|----------------------------------------------|
| Frontend | 3000 | point **cloudflared** here                    |
| Backend  | 8080 | `/api` — proxied by vite, not publicly needed |

The frontend always calls the **relative** path `/api`, so one single tunnel on
port 3000 serves everything, both in the browser and inside Telegram.

## 1 · Install (on the server)

Backend (venv created by you, config lives entirely in `backend/.env`):

```bash
cd backend
cp .env.example .env        # then edit it
python3 -m venv venv
venv/bin/pip install -U pip
venv/bin/pip install -r requirements.txt
```

Frontend:

```bash
cd frontend
npm install
```

Required in `backend/.env`:

* `BOT_TOKEN` — from @BotFather
* `WEBAPP_URL` — `https://t.me/PersonaBot/<app>` after creating the Mini App
* `USE_PROXY=true` + `PROXY_URL=http://user:pass@host:port` (or `socks5://…`) to
  reach Telegram through an HTTP/SOCKS proxy
* optional `PERSONA_CHAT_ID=-100…` to only ingest songs from the Persona group
* optional group assistant: `GROUP_COMMANDS_ENABLED=true`,
  `GROUP_COMMANDS_CHAT_IDS=<group ids>`, `GROUP_COMMANDS_LLM_API_KEY=…`
  (and `BOT_USERNAME` without `@` for Telegram mention recognition). Messages
  whose first word is `persona`/`پرسونا` invoke the assistant; `Persona?` or
  `Persona, what is your opinion?` / `پرسونا، نظرت چیه؟` run the contextual
  opinion flow over Persona's archived messages (`get_discussion_context`).
* web research uses the DuckDuckGo MCP server
  (`uvx duckduckgo-mcp-server`, included via `uv` in `requirements.txt`).
  Configure `DUCKDUCKGO_MCP_COMMAND`, `DDG_SAFE_SEARCH` and `DDG_REGION` in
  `backend/.env` as needed. Webpage fetching uses its `fetch_content` tool
  (SSRF-protected, main-content extraction).
* optional daily topic generation: `TOPIC_GENERATION_ENABLED=true`,
  `TOPIC_GENERATION_TIME=08:00`, `TOPIC_GENERATION_TIMEZONE=Asia/Tehran`,
  `TOPIC_GENERATION_CHAT_ID=<group id>` (or `PERSONA_CHAT_ID`), and
  `TOPIC_GENERATION_MAX_HISTORY=200`. The prompt template lives in
  `backend/prompts/topic_generation.txt` and supports `{{NUMBER}}`,
  `{{REQUESTED_TOPIC}}`, `{{PREVIOUS_TOPICS}}` and
  `{{ADDITIONAL_INSTRUCTIONS}}`. Group members can also request topics with
  `پرسونا یه موضوع بده` / `موضوعو عوض کن` / `پرسونا یه موضوع در مورد mbti بده`
  or `Persona, give us a topic about psychology`.
* published topics can be edited in place by replying to the topic message with
  an explicit instruction such as `change the second question`,
  `change the topic`, `سوال دوم رو عوض کن` or `موضوع رو عوض کن`. This reuses
  the group allowlist and LLM settings; by default only the topic requester and
  group admins may edit (`TOPIC_EDITING_ALLOW_ALL_MEMBERS=true` permits all
  members, `TOPIC_EDITING_ENABLED=false` disables the feature).
* `ALLOW_DEV_LOGIN=false` — users are signed in **permanently with their
  Telegram account only** (no login screen, no sign-out, no switching).
  Flip it to `true` temporarily if you must test in a plain browser
  (inside Telegram real TMA auth with HMAC verification of `initData` is
  always used)

> ⚠️ For pinned-song deep links (`https://t.me/<group>/<message_id>`) to work,
> the group must be **public** (have a @username). For private groups the bot
> falls back to `tg://` chat links or `CHAT_LINK_TEMPLATE`.

## 2 · Run

### With Docker (easiest)

One command starts both API+bot and the Mini App (nginx serves `dist` and
proxies `/api` → backend, exactly like the vite proxy):

```bash
docker compose up -d --build
docker compose logs -f backend     # watch the bot
```

* `:3000` → frontend (point cloudflared / your reverse proxy here, unchanged)
* `:8080` → backend API (also reachable directly)
* config is read from `backend/.env` (never baked into the image); SQLite +
  avatars live in the mounted `backend/data/` folder
* inside the container the backend must keep `PORT=8080` (nginx proxies there);
  files created by the containers are owned by root on the host

### Manually (two terminals)

Two terminals (backend :8080, frontend :3000):

```bash
# terminal 1 — backend
cd backend && venv/bin/python main.py

# terminal 2 — frontend
cd frontend
npm run build        # first run (and after frontend changes)
npm run preview      # production preview on :3000
# or, during development (hot reload on :3000):
npm run dev
```

Or as one background command with nohup:

```bash
(cd backend && nohup venv/bin/python main.py >/tmp/persona-api.log 2>&1 &)
cd frontend && nohup npm run preview >/tmp/persona-ui.log 2>&1 &
```

Tunnel (already your workflow):

```bash
cloudflared tunnel --url http://localhost:3000
```

> The backend also serves `frontend/dist` directly on :8080 if it exists, so you
> can alternatively tunnel straight to :8080 with zero node processes running.

## 3 · Telegram configuration

1. @BotFather → `/newapp` (or Bot Settings → Menu Button) → choose the Persona
   group → paste your tunnel URL. Suggested: set the **Menu Button** to the app
   URL so the group gets a "🎧 Open Chart" button.
2. Add **PersonaBot** to the **Persona** group.
3. Bot must be allowed to **send messages** (don't leave it as a silent admin).

## 4 · API overview

```
POST /api/auth/telegram        verify WebApp initData → session token
POST /api/auth/dev-login       browser testing (when ALLOW_DEV_LOGIN)
GET  /api/me                   profile, points, rank, is_top3
GET  /api/users/top            podium (top 3 voters)
GET  /api/songs?tab=trending   chart (trending | new | top)
POST /api/songs/{id}/reenrich  re-run last.fm cover/listeners lookup for one song
POST /api/songs/{id}/vote      {"value": 1..5} → +1 point (0 when re-rating)
GET  /api/users/{id}/profile   profile: stats + 3 recent songs + types
PATCH /api/me/profile          bio / MBTI / enneagram / socionics
POST /api/me/avatar            upload profile picture (jpeg/png/webp ≤ 2 MB)
GET  /api/users/{id}/comments  profile comments (public)
POST /api/users/{id}/comments  {"text"} · DELETE /api/comments/{id} (author/owner)
GET  /api/pins                 pinned cards (public)
POST /api/pins                 {"song_id"} (top-3 only) — replaces your pin
GET  /api/playlists            public playlists
POST /api/playlists            create
POST /api/playlists/{id}/songs / DELETE .../songs/{song_id}
POST /api/playlists/{id}/play  sends every track to your DM with the bot, in order
```

## Rating logic

* **Top** = Bayesian average (shrinks songs with few votes toward the global mean)
* **Trending** = star-weighted votes with exponential time decay + fresh-track boost
* **New** = newest first

Every new cast vote gives the voter **1 point** — points drive the podium and the
top-3 "pin power". Editing a vote you already made updates the rating but gives
no extra point.


