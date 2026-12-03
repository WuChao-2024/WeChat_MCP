# -*- coding: utf-8 -*-
"""纯后端 REST API（与 MCP /mcp 同端口，由 service.py 组装）。无前端、无状态。

设计要点：
- /api/messages 默认读**本地 SQLite 存储**（<out_dir>/<会话>/chat.db）：
  走主键 (ts, local_id) 范围扫描，毫秒级响应、微信不在线也能查；没有本地存储时自动回退
  实时读微信库（响应 source 标明 store|live）
- POST /api/store_backfill 同步按需更新单个会话（增量游标 + 尾部复核，通常十几毫秒完成）
- 媒体返回**绝对路径**（media.path），图片内容如何理解由调用方的 Agent 自行决定
- 链接等外部资源原样返回结构化字段（media.url），不抓正文
- 所有 /api 入口带 Host 校验（挡 DNS-rebinding）；阻塞操作走 run_in_threadpool
- GET / 返回自描述接口索引
"""
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

_DIR = Path(__file__).resolve().parent

try:
    from .store import DB_FILE, fmt_ts, tz_minutes_default
except ImportError:
    _ROOT = _DIR.parent
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    from wechat_reader_mcp.store import DB_FILE, fmt_ts, tz_minutes_default

_BOOT_AT = time.time()
_EPOCH = datetime(1970, 1, 1)
_DB_FILES = {DB_FILE, DB_FILE + "-wal", DB_FILE + "-shm"}
_cache_lock = threading.Lock()
_scan_cache = {"at": 0.0, "data": None}
_sess_cache = {"at": 0.0, "data": None}
_SCAN_TTL = 5.0
_SESS_TTL = 10.0

_ALLOWED_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1", ""}


def _host_ok(request) -> bool:
    host = (request.headers.get("host") or "").strip().lower()
    if host.startswith("["):
        host = host.split("]")[0] + "]"
    else:
        host = host.split(":")[0]
    return host in _ALLOWED_HOSTS


def _api(handler):
    async def wrapped(request):
        if not _host_ok(request):
            return JSONResponse({"ok": False, "error": "forbidden host"}, status_code=403)
        try:
            return await handler(request)
        except Exception as e:
            return JSONResponse({"ok": False, "error": f"{e}"}, status_code=500)
    wrapped.__name__ = getattr(handler, "__name__", "api")
    return wrapped


def _parse_time(v, end=False, off=None):
    """时间参数 → unix 秒。支持 unix 秒 / 'YYYY-MM-DD[ HH:MM[:SS]]' / ISO-T；
    end=True 且只给日期时取当天 23:59:59。off 为时区偏移（分钟），不给用本机时区。
    空返回 None。"""
    if not v:
        return None
    v = str(v).strip()
    if v.isdigit():
        return float(v)
    zone = timezone(timedelta(minutes=int(off))) if off is not None else None
    fmts = ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%dT%H:%M", "%Y-%m-%d"]
    for i, fmt in enumerate(fmts):
        try:
            naive = datetime.strptime(v, fmt)
        except ValueError:
            continue
        ts = (naive.replace(tzinfo=zone) if zone else naive).timestamp()
        if i == len(fmts) - 1 and end:      # 只给日期的 until → 当天末尾
            ts += 86399
        return ts
    raise ValueError(f"无法解析时间「{v}」（支持 unix 秒 或 YYYY-MM-DD[ HH:MM[:SS]]）")


# ---------------- 消息查询 ----------------

def _fmt_batch(recs, tz):
    """批量算每条记录的 (日期, YYYY-MM-DD HH:MM:SS, 媒体时间戳 YYYYMMDD_HHMMSS)。
    用整除 + 按天缓存替代逐条 datetime.fromtimestamp，几千条时省掉大部分 CPU。"""
    off_sec = int(tz) * 60
    day_cache = {}
    out = []
    for r in recs:
        ts_val = r.get("ts") or 0
        try:
            lt = int(ts_val) + off_sec
            dn, s = divmod(lt, 86400)
            pair = day_cache.get(dn)
            if pair is None:
                dt = _EPOCH + timedelta(days=dn)
                pair = day_cache[dn] = (dt.strftime("%Y-%m-%d"), dt.strftime("%Y%m%d"))
            ds, compact = pair
            h, rem = divmod(s, 3600)
            mi, sec = divmod(rem, 60)
            tstr = r.get("time") or f"{ds} {h:02d}:{mi:02d}:{sec:02d}"
            stamp = f"{compact}_{h:02d}{mi:02d}{sec:02d}"
        except (OverflowError, OSError, ValueError, TypeError):
            ds, tstr, stamp = "1970-01-01", fmt_ts(ts_val, tz), "19700101_000000"
        out.append((ds, tstr, stamp))
    return out


def _messages(app, chat, since_raw, until_raw, limit, order, source, day=None):
    if not chat:
        return {"ok": False, "error": "缺少 chat 参数"}
    limit = max(1, min(int(limit), 50000))
    order = "desc" if str(order).lower() == "desc" else "asc"
    sd = app.store.find(chat)                    # 本地存储的会话文件夹（可能没有）
    if sd is not None and not app.store.days(sd):
        sd = None
    # 时间按该会话存储的固定时区解释，since=某天 与 日期目录名才对得上
    off = app.store.tz_of(sd) if sd is not None else None
    try:
        if day:
            since = _parse_time(day, off=off)
            until = since + 86399               # day=某天：整天
        else:
            since = _parse_time(since_raw, off=off)
            until = _parse_time(until_raw, end=True, off=off)
    except (ValueError, TypeError) as e:
        return {"ok": False, "error": f"{e}"}

    use_store = source != "live" and sd is not None
    if not use_store and source == "store":
        return {"ok": False, "error": f"「{chat}」还没有本地存储；"
                f"先 POST /api/store_backfill，或 source=live 实时读"}

    if use_store:
        display = app.store.name_of(sd)
        recs, total = app.store.query(sd, since, until, limit, order)
    else:                                        # 实时读微信库（要求已连接）
        try:
            username = app.wxc._resolve(chat)
        except Exception as e:                    # 没这个会话 / 微信没连上：正常报错，不是 500
            return {"ok": False, "source": "live", "error": f"{e}",
                    "hint": "先用 GET /api/sessions 确认会话名；没建本地库的会话需要微信在线"}
        display = app.wxc._display_of(username)
        recs = [r for r in app.wxc.read_history_username(username, limit=100000)
                if (since is None or (r.get("ts") or 0) >= since)
                and (until is None or (r.get("ts") or 0) <= until)]
        recs.sort(key=lambda r: (r.get("ts") or 0), reverse=(order == "desc"))
        total = len(recs)
        recs = recs[:limit]

    tz = off if off is not None else tz_minutes_default()
    formatted = _fmt_batch(recs, tz)
    days_set = sorted({ds for ds, _t, _st in formatted})
    index = app.store.media_index(sd, days_set) if (sd and recs) else {}
    views = []
    for r, (ds, tstr, stamp) in zip(recs, formatted):
        lid = r.get("local_id")
        v = {"ts": r.get("ts", 0), "time": tstr, "day": ds,
             "direction": r.get("type", ""),      # in=对方发来 / out=我发出 / system=系统
             "sender": r.get("sender", ""),
             "content": r.get("content", ""), "type": r.get("mtype", ""),
             "local_id": lid}
        media = r.get("media")
        p = index.get((int(lid), stamp)) if (index and lid is not None) else None
        if p:
            v["media"] = {**(media or {}), "path": str(p)}
        elif media:
            v["media"] = dict(media)
        views.append(v)

    out = {"ok": True, "chat": display, "source": "store" if use_store else "live",
           "since": since, "until": until, "order": order, "limit": limit,
           "count": len(views), "total_in_range": total,
           "days": days_set}
    if sd is not None:
        cov = app.store.coverage(sd)
        cov["oldest_time"] = fmt_ts(cov["oldest"], off) if cov["oldest"] else None
        cov["newest_time"] = fmt_ts(cov["newest"], off) if cov["newest"] else None
        out["dir"], out["coverage"] = str(sd), cov
    out["messages"] = views
    return out


def _days(app, chat):
    """某会话本地存储里有哪些天（导航用：先看有哪几天，再按天取）。"""
    if not chat:
        return {"ok": False, "error": "缺少 chat 参数"}
    d = app.store.find(chat)
    if d is None:
        return {"ok": False, "error": f"「{chat}」没有本地存储；先 POST /api/store_backfill"}
    off, st = app.store.tz_of(d), app.store.stats(d)
    db_path = str(app.store.db_file(d))
    return {"ok": True, "chat": app.store.name_of(d), "dir": str(d), "db": db_path,
            "count": len(st), "total": sum(v["n"] for v in st.values()),
            "days": [{"day": day, "count": v["n"],
                      "first": fmt_ts(v["first"], off, "%H:%M:%S"),
                      "last": fmt_ts(v["last"], off, "%H:%M:%S"),
                      "db": db_path,
                      "md": str(app.store.day_md(d, day))}
                     for day, v in sorted(st.items(), reverse=True)]}


# ---------------- 状态 / 会话 / 存储 ----------------

def _lib_version() -> str:
    try:
        import importlib.metadata as im
        return im.version("wechatauto-replica")
    except Exception:
        return ""


def _dir_stats(p: Path):
    n, total = 0, 0
    if p.exists():
        for f in p.rglob("*"):
            try:
                if f.is_file() and not f.name.startswith("."):
                    n += 1
                    total += f.stat().st_size
            except OSError:
                pass
    return {"files": n, "bytes": total}


def _usage(chat_dir: Path):
    """一个会话文件夹的占用：db / md / 媒体 / 其他（旧迁移备份等）。一次遍历。"""
    out = {"days": 0, "db": {"files": 0, "bytes": 0}, "md": {"files": 0, "bytes": 0},
           "media": {"files": 0, "bytes": 0}, "other": {"files": 0, "bytes": 0}}
    for root, _dirs, files in os.walk(chat_dir):
        base = Path(root)
        parts = base.relative_to(chat_dir).parts
        if not parts:
            out["days"] = sum(1 for d in _dirs if len(d) == 10 and d[4] == "-" and d[7] == "-")
        for name in files:
            if name.startswith(".") or name.endswith(".tmp"):
                continue                           # 锁文件、写了一半的临时文件
            try:
                size = (base / name).stat().st_size
            except OSError:
                continue
            if not parts and name in _DB_FILES:
                key = "db"
            elif name.endswith(".md"):
                key = "md"
            elif parts and parts[-1] == "media":
                key = "media"
            else:
                key = "other"
            out[key]["files"] += 1
            out[key]["bytes"] += size
    return out


def _scan_storage(app):
    with _cache_lock:
        if _scan_cache["data"] and time.time() - _scan_cache["at"] < _SCAN_TTL:
            return _scan_cache["data"]
    chats = []
    for d, meta in app.store.chats():
        st = app.store.stats(d)
        days = sorted(st)
        chats.append({
            "chat": meta.get("name") or d.name, "username": meta.get("username", ""),
            "dir": str(d), "days": len(days),
            "messages": sum(v["n"] for v in st.values()),
            "bad_lines": app.store.health(d)["bad_lines"],
            "first_day": days[0] if days else None, "last_day": days[-1] if days else None,
            "last_ts": st[days[-1]]["last"] if days else 0, **_usage(d)})
    manual = _dir_stats(app.media_dir)
    totals = {"chats": len(chats), "days": sum(c["days"] for c in chats),
              "messages": sum(c["messages"] for c in chats)}
    for key in ("db", "md", "media", "other"):
        totals[key] = {"files": sum(c[key]["files"] for c in chats),
                       "bytes": sum(c[key]["bytes"] for c in chats)}
    totals["media"]["files"] += manual["files"]
    totals["media"]["bytes"] += manual["bytes"]
    data = {"root": str(app.store.root), "chats": chats, "totals": totals}
    with _cache_lock:
        _scan_cache["at"], _scan_cache["data"] = time.time(), data
    return data


def _status(app):
    out = {"ok": True, "pid": os.getpid(), "boot_at": _BOOT_AT,
           "uptime": round(time.time() - _BOOT_AT, 1), "now": fmt_ts(time.time())}
    try:
        from .wx_client import detect_client
    except ImportError:
        from wechat_reader_mcp.wx_client import detect_client
    info = detect_client()
    out["client"] = {"exe": info.get("exe", ""), "version": info.get("version", "")}
    out["lib_version"] = _lib_version()
    try:
        app.wxc.connect()
        out["connected"] = True
        out["error"] = ""
    except Exception as e:
        out["connected"] = False
        out["error"] = f"{e}"
    try:
        out["me"] = {"nickname": app.wxc.self_display_name(),
                     "username": app.wxc._self_username}
        out["syncing"] = [app.wxc._display_of(u) for u in app.wxc._listened]
    except Exception:
        out["me"] = {"nickname": "", "username": ""}
        out["syncing"] = []
    with app._buf_lock:
        out["pending_new_messages"] = len(app._pending)
    out["last_drain_at"] = app.last_drain_at
    out["last_drain_ago"] = round(time.time() - app.last_drain_at, 1) if app.last_drain_at else None
    sync = app.cfg.get("auto_sync") or {}
    out["auto_sync"] = {"enabled": sync.get("enabled", False),
                        "chats": app._sync_names(),
                        "interval": sync.get("interval", 30),
                        "media_backfill": sync.get("media_backfill", 100),
                        "store_backfill": sync.get("store_backfill", 50000),
                        "reconcile": sync.get("reconcile", 0),
                        "data_root": str(app.store.root)}
    out["jobs"] = app._jobs
    with app._err_lock:
        errors = list(app._store_errors)
    out["store"] = {"root": str(app.store.root), "errors": errors,
                    "error_count": len(errors),
                    "reconcile_at": fmt_ts(app.reconcile_at) if app.reconcile_at else None,
                    "pending_renders": len(app._dirty),
                    "migration": app.migration}
    out["storage"] = _scan_storage(app)["totals"]
    return out


def _sessions(app):
    with _cache_lock:
        if _sess_cache["data"] and time.time() - _sess_cache["at"] < _SESS_TTL:
            return _sess_cache["data"]
    try:
        app.wxc.connect()
        rows = app.wxc.get_sessions(limit=500)
    except Exception:
        rows = []
    syncing = set(app._sync_names())
    data = {"ok": True, "count": len(rows),
            "sessions": [{"name": s.get("name", ""), "username": s.get("username", ""),
                          "summary": (s.get("summary") or "")[:80],
                          "last_time": fmt_ts(float(s.get("last_time") or 0)),
                          "unread": s.get("unread", 0),
                          "syncing": s.get("name", "") in syncing} for s in rows]}
    with _cache_lock:
        _sess_cache["at"], _sess_cache["data"] = time.time(), data
    return data


def _chats(app):
    """已登记会话的存储盘点 + 同步名单里还没有数据的会话。"""
    names = set(app._sync_names())
    users = app._sync_usernames()
    rows = []
    for c in _scan_storage(app)["chats"]:
        c = dict(c)
        c["syncing"] = c["username"] in users or c["chat"] in names
        rows.append(c)
    known = {c["chat"] for c in rows} | {c["username"] for c in rows}
    for n in names:                              # 在名单里、但一条都还没落盘的
        u = app.wxc._by_name.get(n, "")
        if n not in known and u not in known:
            rows.append({"chat": n, "username": u, "dir": None, "syncing": True, "days": 0,
                         "messages": 0, "bad_lines": 0, "first_day": None, "last_day": None,
                         "last_ts": 0,
                         **{k: {"files": 0, "bytes": 0} for k in ("db", "md", "media", "other")}})
    rows.sort(key=lambda r: (r.get("last_ts") or 0), reverse=True)
    return {"ok": True, "count": len(rows), "chats": rows}


# ---------------- 动作 ----------------

def _sync(app, chat, on):
    if not chat:
        return {"ok": False, "error": "缺少 chat 参数"}
    chats = app.listen_set(chat, bool(on))
    return {"ok": True, "chat": chat, "on": bool(on), "syncing": chats}


def _render(app, chat, days=None):
    if not chat:
        return {"ok": False, "error": "缺少 chat 参数"}
    n = app.render_chat(chat, days)
    return {"ok": True, "chat": chat, "rendered": n, "days": days}


def _store_backfill(app, chat, limit=None):
    if not chat:
        return {"ok": False, "error": "缺少 chat 参数"}
    res = app.update_chat(chat, int(limit) if limit is not None else None)
    with _cache_lock:
        _scan_cache["at"] = 0.0
    return {"ok": True, "chat": chat, **res}


_SYNC_KEYS = {"enabled", "chats", "interval", "out_dir", "render_md",
              "media_backfill", "store_backfill", "reconcile"}


def _config(app, body):
    patch = (body or {}).get("auto_sync")
    if not isinstance(patch, dict):
        return {"ok": False, "error": "body 需为 {\"auto_sync\": {...}}"}
    bad = [k for k in patch if k not in _SYNC_KEYS]
    if bad:
        return {"ok": False, "error": f"不支持的键: {bad}"}
    sync = dict(app.cfg.get("auto_sync") or {})
    sync.update(patch)
    app.cfg["auto_sync"] = sync
    try:
        from .server import _save_cfg
    except ImportError:
        from wechat_reader_mcp.server import _save_cfg
    _save_cfg(app.cfg)
    app.reload_dirs()
    return {"ok": True, "auto_sync": sync}


# ---------------- 接口索引（GET /） ----------------

def _index():
    return {
        "service": "wechat-reader 本地聊天数据服务",
        "transport": {"mcp": "/mcp (streamable HTTP)", "sse": "/sse (legacy)",
                      "api": "本索引所列 REST 端点，均返回 JSON"},
        "storage": {
            "layout": "<data_root>/<会话>/{chat.json, chat.db, index.md, <YYYY-MM-DD>/{chat.md, media/}}",
            "note": "chat.db 是每会话独立的 SQLite 数据库（主键 ts, local_id），chat.md 是每天的可读版；"
                    "按需更新单个会话（无后台定时轮询）",
            "chat_param": "会话的备注/昵称/群名，或 username"},
        "endpoints": [
            {"method": "GET", "path": "/api/messages",
             "desc": "按时间区间查聊天记录。默认读本地 SQLite（毫秒级、微信离线可用）；"
                     "没有本地存储时回退实时读微信库（source 标明 store|live）",
             "params": {"chat": "会话名（必填）",
                        "since": "起始时间：unix 秒 或 YYYY-MM-DD[ HH:MM[:SS]]",
                        "until": "结束时间（同上；只给日期时含当天全天）",
                        "day": "只查某一天：YYYY-MM-DD（等价于 since=until=该天）",
                        "limit": "最多返回条数，默认 500，上限 50000",
                        "order": "asc（默认，旧→新）| desc（新→旧）",
                        "source": "auto（默认）| store（只用本地存储）| live（强制实时读库）"},
             "returns": "messages[]: {ts,time,day,direction(in|out|system),sender,content,"
                        "type,local_id,media{kind,md5,url,path}} —— media.path 为已解密"
                        "媒体本体的绝对路径（图片/语音/视频/文件），交给调用方的视觉引擎即可；"
                        "链接类带原始 url，不抓正文。total_in_range 是区间内总条数"
                        "（大于 count 说明被 limit 截断）；dir 是该会话的文件夹；"
                        "coverage 是本地存储的覆盖范围",
             "example": "/api/messages?chat=<会话名>&since=2026-11-01&until=2026-11-21%2020:00&limit=1000"},
            {"method": "GET", "path": "/api/days",
             "desc": "某会话的本地存储里有哪几天：每天的条数、首末时间、文件路径。"
                     "先看这个再按天取，不必盲猜日期",
             "params": {"chat": "会话名（必填）"},
             "example": "/api/days?chat=<会话名>"},
            {"method": "POST", "path": "/api/store_backfill", "body": {"chat": "会话名"},
             "desc": "同步更新单个会话的本地库：已建库时走增量游标（通常十几毫秒），"
                     "传 limit 时按条数全量合并。返回 count/added/changed_days/incremental/ms"},
            {"method": "POST", "path": "/api/sync", "body": {"chat": "会话名", "on": True},
             "desc": "开/关某会话监听与同步名单；开启时做一次初始入库与媒体补拉"},
            {"method": "POST", "path": "/api/media_backfill", "body": {"chat": "会话名", "count": 50},
             "desc": "补拉媒体本体到各天的 media/ 目录（只解本机已缓存的）"},
            {"method": "POST", "path": "/api/render", "body": {"chat": "会话名", "days": ["2026-11-21"]},
             "desc": "从本地存储重渲染 md（index.md + 每天的 chat.md）；days 省略则全部"},
            {"method": "GET", "path": "/api/sessions",
             "desc": "全部微信会话（名称/最近消息/未读/是否已同步）"},
            {"method": "GET", "path": "/api/chats",
             "desc": "本地数据的盘点：每个会话的天数 / 条数 / db·md·媒体占用 / 坏行数"},
            {"method": "GET", "path": "/api/status",
             "desc": "连接状态、版本、同步配置、任务状态、存储占用、落盘错误（store.errors）"},
            {"method": "POST", "path": "/api/config", "body": {"auto_sync": {"render_md": True}},
             "desc": f"改 auto_sync 配置，允许键: {sorted(_SYNC_KEYS)}"},
        ],
        "mcp_tools": ["wechat_status", "wechat_sessions", "wechat_read", "wechat_contacts",
                      "wechat_media_fetch", "wechat_listen_add", "wechat_listen_remove",
                      "wechat_listen_poll"],
    }


# ---------------- 路由组装 ----------------

def build_routes(app):
    async def index(request):
        return JSONResponse(_index())

    async def ping(request):
        return JSONResponse({"ok": True, "pid": os.getpid()})

    async def status(request):
        return JSONResponse(await run_in_threadpool(_status, app))

    async def sessions(request):
        return JSONResponse(await run_in_threadpool(_sessions, app))

    async def chats(request):
        return JSONResponse(await run_in_threadpool(_chats, app))

    async def messages(request):
        q = request.query_params
        try:
            limit = int(q.get("limit", 500) or 500)
        except ValueError:
            limit = 500
        return JSONResponse(await run_in_threadpool(
            _messages, app, q.get("chat", ""), q.get("since"), q.get("until"), limit,
            q.get("order", "asc"), (q.get("source", "auto") or "auto").lower(), q.get("day")))

    async def days(request):
        return JSONResponse(await run_in_threadpool(_days, app, request.query_params.get("chat", "")))

    async def sync(request):
        body = await request.json()
        return JSONResponse(await run_in_threadpool(
            _sync, app, str(body.get("chat", "")), body.get("on", True)))

    async def render(request):
        body = await request.json()
        days = body.get("days")
        days = [str(d) for d in days] if isinstance(days, list) else None
        return JSONResponse(await run_in_threadpool(
            _render, app, str(body.get("chat", "")), days))

    async def media_backfill(request):
        body = await request.json()
        chat = str(body.get("chat", ""))
        count = max(1, min(int(body.get("count", 50) or 50), 500))
        if not chat:
            return JSONResponse({"ok": False, "error": "缺少 chat 参数"})
        started = app._job(f"{chat}:media", lambda: app.backfill_media(chat, count))
        return JSONResponse({"ok": True, "chat": chat, "count": count,
                             "started": started,
                             "hint": "" if started else "该会话已有任务在跑"})

    async def store_backfill(request):
        body = await request.json()
        chat = str(body.get("chat", ""))
        limit = body.get("limit")
        return JSONResponse(await run_in_threadpool(_store_backfill, app, chat, limit))

    async def config(request):
        body = await request.json()
        return JSONResponse(await run_in_threadpool(_config, app, body))

    return [
        Route("/", endpoint=_api(index), methods=["GET"]),
        Route("/api/ping", endpoint=_api(ping), methods=["GET"]),
        Route("/api/status", endpoint=_api(status), methods=["GET"]),
        Route("/api/sessions", endpoint=_api(sessions), methods=["GET"]),
        Route("/api/chats", endpoint=_api(chats), methods=["GET"]),
        Route("/api/messages", endpoint=_api(messages), methods=["GET"]),
        Route("/api/days", endpoint=_api(days), methods=["GET"]),
        Route("/api/sync", endpoint=_api(sync), methods=["POST"]),
        Route("/api/listen", endpoint=_api(sync), methods=["POST"]),   # 兼容别名
        Route("/api/render", endpoint=_api(render), methods=["POST"]),
        Route("/api/media_backfill", endpoint=_api(media_backfill), methods=["POST"]),
        Route("/api/store_backfill", endpoint=_api(store_backfill), methods=["POST"]),
        Route("/api/config", endpoint=_api(config), methods=["POST"]),
    ]
