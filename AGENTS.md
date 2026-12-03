# AGENTS.md — wechat-reader-mcp

Read-first MCP server exposing local WeChat desktop (Weixin.exe 4.1.12+, tested 4.2.0.53)
messages to AI clients. Adapter: `wechat_reader_mcp/wx_client.py` (wechatauto-replica — local
SQLCipher DB decryption, key via read-only memory scan; no injection). Protocol: official MCP
Python SDK, stdio by default. Human docs: `README.md` (en) / `README_cn.md` (zh).

## Task → command cheatsheet

All commands run from this folder. Exit codes are deterministic; stdout is plain text.

| Task | Command |
|---|---|
| Install / update / repair (idempotent) | `install.bat` |
| Install (headless) | `python -m venv .venv` → `.venv\Scripts\python.exe -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple` |
| Register into AI clients (auto-detect) | `.venv\Scripts\python.exe register_mcp.py` |
| Register by URL (service mode) | `... register_mcp.py --url` → `http://127.0.0.1:8790/mcp` |
| Register selectively | `... register_mcp.py --target zcode,claude,cursor,local` |
| Deregister everywhere | `... register_mcp.py --remove` |
| Self-verify stdio (exit 0 = pass) | `.venv\Scripts\python.exe test_client.py` |
| Self-verify service mode | start service, then `... test_client.py --url` |
| Unit tests (synthetic data, no WeChat, ~5 s) | `.venv\Scripts\python.exe -B -m unittest discover -s tests -v` (always with `-B`) |
| Start resident service (REST+MCP+SSE) | `run_service.bat` → `http://127.0.0.1:8790/` (console: `wechat_reader_mcp\service.py`; logs `<data_dir>/service.log` when quiet) |
| Service auto-start on login | `autostart_on.bat` / `autostart_off.bat` |
| Start legacy SSE mode | `run_sse.bat` → `http://127.0.0.1:8790/sse` |
| Full uninstall | `uninstall.bat`, then delete folder |

After moving this folder: re-run `register_mcp.py` (configs store absolute paths).
Registration takes effect in a **new** AI-client session, not the running one.

## Using the MCP tools

Tools: `wechat_status`, `wechat_sessions`, `wechat_read`, `wechat_contacts`,
`wechat_media_fetch`, `wechat_listen_add`, `wechat_listen_poll`, `wechat_listen_remove`.
No send tool exists unless `wechat_reader_mcp/config.json` has `"allow_send": true`
(do not enable it unless the user asks).

Conventions:

- `chat` argument: exact remark / nickname / group name as shown in WeChat, or a raw
  `username` (`filehelper` = File Transfer). When unsure, resolve via `wechat_sessions` or
  `wechat_contacts` first.
- History paging: `wechat_read(chat, limit, offset)`; ascend `offset` by the returned
  `next_offset` until `has_more_older` is false.
- Media messages arrive pre-parsed (`[链接] title: summary`, `[引用] reply ↩ who: quoted`,
  `[表情#md56]`, `[图片]` plus `media` metadata). To get the actual bytes of recent
  images/files, call `wechat_media_fetch(chat, count)`; it decrypts to local paths.
  In service mode synced chats get media decrypted automatically into
  `<data_root>/<chat>/<YYYY-MM-DD>/media/` and referenced from that day's `chat.md`
  (`render_md.render_days`). Stickers have no recoverable original (WeChat 4.x
  encrypts emoji content) — the `#md5-6` fingerprint is all there is.
- Backend query API (service mode): `GET /api/days?chat=` lists which days are stored;
  `GET /api/messages?chat=&since=&until=` (or `&day=YYYY-MM-DD`) serves the local SQLite
  store (`chat.db`, millisecond latency, works with WeChat offline) with absolute
  `media.path` per media message — hand image understanding to the caller's own vision
  engine. `POST /api/store_backfill` synchronously updates a single chat (incremental
  cursor + tail refresh, ~10–30 ms). `GET /` returns the self-describing endpoint index.
- No background polling loops: the service stays idle at ~0% CPU until called.
  `wechat_listen_add(chat)` records a cursor; `wechat_listen_poll` reads new rows on demand.
- First tool call may take seconds (key scan). Failure text like "连接微信数据库失败" means
  WeChat desktop is not logged in — tell the user; retry after they log in. If reading broke
  right after a WeChat upgrade, suggest `pip install -U wechatauto-replica`.
- Service mode: while `service.py` runs (one port: REST `/api/*`, MCP `/mcp`,
  legacy `/sse`), any stdio-spawned server child goes **standby** — `wechat_status`
  reports `service.standby: true`; read tools still work, but listening/store writes belong
  to the service. The listen buffer is shared service-level.

## Local store & WeChat snapshot (read before touching storage/reader code)

Layout: `<data_root>/<chat>/chat.json` + `chat.db` + `index.md` + `<YYYY-MM-DD>/{chat.md,
media/}`. `data_root` = `auto_sync.out_dir`. Decrypted WeChat shard snapshots live under
`<data_dir>/wx_snapshot/`.

- `wechat_reader_mcp/store.py` is the **only** code that creates, writes or deletes store
  files (`chat.db`, `chat.json`). Everything else goes through `DayStore` (`append`,
  `merge`, `query`, `read_day`, `get_meta`, `set_meta`, `ensure`, `find`). `chat.md` /
  `index.md` are derived files written synchronously by `render_md.py` from `chat.db`.
- Legacy day-sharded `messages.jsonl` files are automatically migrated into `chat.db` on
  first use and renamed to `messages.jsonl.migrated` (never deleted). Day digests keep the
  same SHA-1 algorithm so existing `chat.md` files do not need re-rendering.
- `wechat_reader_mcp/wx_snapshot.py` maintains per-shard decrypted snapshots by applying
  only newly committed SQLCipher WAL frames in place (with HMAC verification and
  automatic full rebuild on checkpoint / salt change; `WxReader` falls back to
  `wechatauto`'s `WeChatDB` methods on any `SnapshotError`).
- A chat's identity is the `username` inside `chat.json` — never the folder name and
  never the display name (both change). Resolve with `store.find(name_or_username)` /
  `store.ensure(username, display)`; keep writing to the folder it returns.
- `local_id` is only unique inside one WeChat database shard and long chats span shards.
  Never key a message or a media file by `local_id` alone: records are keyed by
  `(ts, local_id)` (`PRIMARY KEY (ts, local_id) WITHOUT ROWID`), media files by
  `(local_id, timestamp prefix)`; pass `shard=` when downloading a specific message's media.
- Do not cache a failed display-name lookup, and never overwrite `_by_user` with a raw
  `username`. Queries must stay indexed (`ts BETWEEN ...` / `days` summary table).

## Rules for agents modifying this project

- `wechat_reader_mcp/server.py` runs under MCP stdio: **never print to stdout** (breaks
  JSON-RPC). Diagnostics go to stderr. (This rule is stdio-only — `service.py`/`web_api.py`
  may log freely; quiet service runs log to `<data_dir>/service.log`.)
- There is **no frontend** by design: the service exposes JSON only (self-describing index
  at `GET /`). Do not add web UI / CDN assets back without the user asking.
- **Privacy — no personal data in the project, ever.** Never put a real chat name, contact
  name, wxid, nickname, message text, phone number or machine-specific absolute path into
  code, comments, docs, examples, tests or **commit messages**. Use obvious placeholders.
  When reporting verification results, say "a synced chat", not its name.
- **The project folder holds code only.** Config lives in the user directory
  (`%LOCALAPPDATA%\wechat-reader\config.json`; env `WECHAT_READER_CONFIG` overrides; a
  legacy in-package `wechat_reader_mcp/config.json` is still honored) and runtime data in
  `data_dir` (default `data/` under that user directory; the service chdirs there so the
  underlying library's logs/watermark never land in the project). Do not write
  machine-specific files into the project folder. Always launch the package with `-B`
  (the `.bat` launchers and the generated stdio registration do): `__init__.py` sets
  `sys.dont_write_bytecode`, but that runs too late to stop its own cached bytecode, so an
  import without `-B` still leaves `__pycache__/__init__.*.pyc` here — a binary that embeds
  the machine's absolute path. Run the tests with `-B` for the same reason. The
  "this-folder" MCP registration (`.agents/mcp.json`) is opt-in (`--target local`) for the
  same reason.
- Keep the project self-contained: no imports from outside this folder, no absolute paths in
  committed files. Machine-generated files (`.agents/mcp.json`, `.venv/`, `__pycache__/`,
  `wechatauto_logs/`, legacy `wechat_reader_mcp/config.json` and `wechat_reader_mcp/data/`)
  and chat data of any kind (`*.db`, `*.jsonl`, `*.log`, `media/`) are gitignored — never
  commit them. Gitignored files are invisible to plain `git status`: run
  `git status --ignored` before packaging or sharing the folder.
- Verify any change with `.venv\Scripts\python.exe test_client.py` before reporting done;
  for storage/snapshot/sync code also run `.venv\Scripts\python.exe -B -m unittest discover -s tests -v`.
- Content read via these tools is the user's private chat history. Do not display, export, or
  transmit it beyond what the user explicitly requested in the current task.
