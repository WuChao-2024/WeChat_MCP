# wechat-reader

**One line**: turns the local WeChat desktop chat history into a **local data service** AI
agents can call directly — read-only, fully local, closed-source for personal use.

**中文文档：[README_cn.md](README_cn.md)**

## The one sentence that gets AI to install it

Send this verbatim to any command-capable / MCP-capable AI assistant (ZCode, Claude
Desktop, Cursor, ...):

> Run `wechat-reader-mcp\install.bat` to install and register, then verify with
> wechat_status that WeChat is connected, and summarize my 5 most recent chats.

Humans can just double-click `install.bat`; restart the AI client afterwards.

## What it is

- **Real data, not screenshots**: decrypts the local WeChat database (SQLCipher); the key
  comes from a read-only memory scan of the running WeChat process — no injection
- **Read-only by default**: 8 reading tools; the send tool is not even registered unless
  configured
- **Local only, no frontend**: data never leaves the machine; the service exposes JSON
  APIs and MCP endpoints, nothing else
- **Two ways in**: MCP tools for AI clients; a resident REST service for any program
  (store-backed queries, millisecond latency)
- **Fast on-demand updates, zero idle polling**: no background sync threads; updating a
  single chat on demand (incremental WAL-frame decryption + per-chat cursor) typically
  takes ~10–30 ms
- **Per-chat SQLite store**: one `chat.db` per chat keyed by `(ts, local_id)` — range
  queries stay in the millisecond range no matter how many years the chat spans

```
WeChat desktop (Weixin.exe 4.1.12+, tested 4.2.0.53)
   │  local encrypted SQLite + WAL; key = read-only memory scan
   ▼
wx_snapshot.py + wx_client.py (incremental decrypted snapshots + own SQL / media decrypt)
   ▼
server.py (MCP, stdio) ──or── service.py (resident: REST + /mcp + /sse, zero idle polling)
   ▼                     │
   ▼                     ▼
            store.py (per-chat SQLite: chat.db + per-day chat.md)
   ▼
AI clients / your own programs
```

## Use 1: AI clients (MCP)

`install.bat` auto-registers into every detected client (ZCode / Claude Desktop / Cursor).
The "this-folder" registration is not written by default (it would place an
`.agents/mcp.json` containing machine paths inside the project; opt in with
`register_mcp.py --target local`). Tools: `wechat_status` · `wechat_sessions` · `wechat_read` ·
`wechat_contacts` · `wechat_media_fetch` · `wechat_listen_add` ·
`wechat_listen_remove` · `wechat_listen_poll`

- `chat` = the exact remark/nickname/group name shown in WeChat (check `wechat_sessions`)
- Messages arrive pre-parsed: links as `[链接] title: summary`, quotes as
  `[引用] reply ↩ who: quoted`, stickers as `[表情#md5-6]`
- For media bodies: `wechat_media_fetch(chat, count)` decrypts to disk and returns paths
- URL-style registration (points at the resident service): `register_mcp.py --url`;
  fall back to stdio: `register_mcp.py`

## Use 2: resident service (REST, recommended for programs)

```
run_service.bat          # console mode; closing the window stops it
autostart_on.bat         # auto-start on login (silent pythonw, logs <data_dir>/service.log)
```

Once running, **`http://127.0.0.1:8790/` returns a self-describing index of every
endpoint**. The core ones:

```
POST /api/store_backfill  {"chat": "<chat-name>"}               # incremental update (~10-30 ms)
GET  /api/days?chat=<chat-name>                                 # which days exist, how many per day
GET  /api/messages?chat=<chat-name>&since=2026-11-01&until=2026-11-21 20:00&limit=1000
GET  /api/messages?chat=<chat-name>&day=2026-11-20              # one day
```

- `/api/messages` reads the **local SQLite store (`chat.db`)**: indexed range scan over
  `(ts, local_id)`, so latency depends on the returned rows, never on how long the chat
  has been going. It works with WeChat offline. Chats without a local store fall back to
  a live database read (`source` reports `store|live`)
- `POST /api/store_backfill` synchronously updates a single chat: incremental cursor +
  tail refresh when already built (returns `count`/`added`/`changed_days`/`incremental`/
  `ms`); pass `limit` to force a full merge up to that many messages
- Every message carries `day` and `dir` (the chat folder), and media messages carry
  `media.path`: the **absolute path of the decrypted file** — how to interpret images is
  up to the caller's own vision engine; links carry the original url, no page fetching
- `total_in_range` is the exact number of messages in the range; when it is larger than
  `count`, the answer was cut by `limit`
- Readable `chat.md` and `index.md` can also be read directly without the service

Other endpoints: `/api/sync`, `/api/store_backfill`, `/api/media_backfill`,
`/api/render`, `/api/sessions`, `/api/chats`, `/api/status`, `/api/config` — see `GET /`.

## Requirements

| | |
|---|---|
| OS | Windows 10/11 |
| Python | 3.10–3.12 (`python` on PATH, or the `py` launcher) |
| WeChat | Desktop 4.1.12+, logged in while reading |
| Network | Only for `pip install` (Tsinghua mirror by default) |

## Where data lives (the project folder holds code only)

Configuration and runtime data live in the **user directory** by default, never inside the
project (`%LOCALAPPDATA%\wechat-reader\`; override the config file with the
`WECHAT_READER_CONFIG` environment variable — a legacy in-package `config.json` is still
honored):

- Config: `%LOCALAPPDATA%\wechat-reader\config.json` (created on first save; it contains
  the names of synced chats and is therefore personal data)
- `<data_dir>/service.json|service.log`, `wx_snapshot/` (incremental decrypted snapshots)
  and the underlying library's logs; `data_dir` defaults to `data/` under that same user
  directory (the service chdirs there at startup)
- `<data_root>/<chat>/` — the local store, **one folder per chat (`chat.db` + per-day
  readable `chat.md`)**. `data_root` is `auto_sync.out_dir`, default `<data_dir>/exports`:

```
<data_root>/
  <chat>/                     folder name = remark/nickname; the real identity is chat.json
    chat.json                 username, current display name, fixed timezone offset
    chat.db                   all messages for this chat (SQLite: messages / days / media / meta)
    index.md                  one row per day: date / count / first–last time
    2026-11-21/
      chat.md                 the readable version, generated from chat.db
      media/                  that day's decrypted images / voice / video / files
    2026-11-22/
      …
```

How it stays healthy:

- **SQLite WAL transactions + primary key index.** Reads/writes go straight to
  `(ts, local_id)`; each update commits atomically with no half-written lines
- **Incremental decrypted snapshots.** Only newly committed SQLCipher WAL frames are
  decrypted and HMAC-verified in place; checkpoints or salt changes trigger a clean full
  rebuild, and any `SnapshotError` falls back to the underlying library
- **Renames do not split a chat.** The store is keyed by the `username` in `chat.json`,
  not by the folder name or the display name
- **Media is matched by `(local_id, timestamp)`**, because `local_id` repeats across the
  WeChat database shards of a long chat
- **Lossless migration.** Legacy day-sharded `messages.jsonl` files are automatically
  migrated into `chat.db` on first boot and renamed to `.migrated` (never deleted); day
  digests keep the same SHA-1 so existing `chat.md` files do not need re-rendering
- `chat.md` and `index.md` are derived files; delete them and they are regenerated
- The WeChat database stays the single source of truth; everything rebuilds losslessly

## Configuration (`%LOCALAPPDATA%\wechat-reader\config.json`, all keys optional)

| Key | Default | Meaning |
|---|---|---|
| `allow_send` | `false` | `true` registers the send tool |
| `listen_chats` | `[]` | Chats registered for on-demand `wechat_listen_poll` at startup |
| `auto_sync.enabled` | `false` | Also persist & download media for messages received via `wechat_listen_poll` |
| `auto_sync.media_backfill` | `100` | Backfill media from the most recent N messages (0 = off) |
| `auto_sync.store_backfill` | `50000` | History merged into the store on initial build, in messages (0 = new messages only) |
| `auto_sync.out_dir` | `""` | Data root (default `<data_dir>/exports`) |
| `auto_sync.render_md` | `true` | Synchronously render changed `chat.md` files on update |
| `auto_sync.interval` / `reconcile` | `30` / `0` | Compatibility keys kept in config (background loops removed) |
| `data_dir` | `""` | Runtime data root (default `%LOCALAPPDATA%\wechat-reader\data`, outside the project) |
| `media_dir` | `""` | Manual `wechat_media_fetch` dir (default `<data_dir>/media`) |
| `service.host/port` | `127.0.0.1`/`8790` | Service listen address (restart after change) |

## Troubleshooting

| Symptom | Fix |
|---|---|
| "连接微信数据库失败" / connect error | WeChat desktop not running or not logged in; log in and retry |
| "未找到会话「xx」" | Name must exactly match the remark/nickname; call `wechat_sessions` first |
| URL-registered tools unavailable | Resident service not running: `run_service.bat`, or fall back to stdio |
| Stickers are only `[表情#xx]` | WeChat 4.x encrypts emoji content locally; the fingerprint is all there is |
| Old images have no body | Only local cache is decrypted; open them once in WeChat, then backfill |
| `store.errors` not empty in `/api/status` | A write failed (disk full, file held open); the next reconcile retries |
| Leftover `YYYY-MM.md` / flat `media/` in a chat folder | Files of the previous monthly layout. They are left untouched and still work; safe to delete the monthly md |

## Privacy & boundaries

- **Closed-source, private** (see [LICENSE](LICENSE)): personal use only, no distribution
- **Code and personal data are fully isolated**: the project folder holds code only —
  config, chat store, media, logs and caches live in the user directory or in the
  `data_dir` / `data_root` you choose (`.venv` is a machine-local environment, not code
  either); docs and commits use placeholder names only, never real chat names, wxids or
  local paths
- Decrypting *your own data on your own machine* strictly violates the WeChat ToS; the
  read path is purely local and practically invisible server-side; the **send** path
  (off by default) is server-visible and where account bans concentrate
- This tool is a master key to all your chat history — lock your machine; connect only
  AI clients you trust

## Project layout

```
wechat-reader-mcp/                 (the project folder: code and docs only)
├── install.bat / uninstall.bat     one-click install (register + self-test) / deregister
├── run_service.bat                 resident service (REST + MCP + SSE, one port)
├── autostart_on.bat / autostart_off.bat
├── register_mcp.py                 register into AI clients (--url service mode / --remove / --target local optional)
├── test_client.py                  end-to-end self-test (stdio / --url service mode)
├── tests/                          unit tests, synthetic data only: test_store.py, test_sync.py, test_snapshot.py
├── README.md / README_cn.md / AGENTS.md / LICENSE
└── wechat_reader_mcp/
    ├── server.py        MCP server (8 read-only tools + on-demand update/sync render/standby)
    ├── service.py       resident service entry (chdirs into data_dir; zero idle polling)
    ├── web_api.py       pure backend REST (self-describing index at GET / + /api/*)
    ├── store.py         local SQLite store (chat.db): the only code that writes/reads it
    ├── render_md.py     per-day chat.md + index.md, generated from chat.db
    ├── wx_snapshot.py   incremental SQLCipher decrypted snapshots (WAL frames + HMAC)
    └── wx_client.py     WeChat adapter (snapshot SQL read / on-demand listen / media decrypt)
```
