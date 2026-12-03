# -*- coding: utf-8 -*-
"""微信读取 MCP Server（stdio，读取为主）

底层：wechat_reader_mcp.wx_client（基于 wechatauto-replica + 增量解密快照）
  - 读消息：本地 SQLCipher 数据库解密快照直读（只按需解密新增 WAL 帧，不整库重建）
  - 监听：按需轮询——有人调用 wechat_listen_poll 时才读新增行，后台不常驻轮询
  - 发送：默认不注册（config.json allow_send=true 才提供 wechat_send）
  - 本地存储：<out_dir>/<会话>/chat.db（SQLite，按主键 (ts, local_id) 索引）+
    每天可读版 <out_dir>/<会话>/<日期>/chat.md；按需更新单人会话（游标增量 + 尾部复核），
    有变化的日期同步渲染，不再开后台自动更新循环（微信库永远是唯一真源，落盘均可重建）

运行（由 AI 客户端按 MCP stdio 拉起，或手动）：
  python wechat_reader_mcp/server.py            # stdio
  python wechat_reader_mcp/server.py --sse      # SSE 模式 http://127.0.0.1:8790/sse

常驻服务模式（推荐，见 service.py）：同端口提供 MCP(/mcp) + REST(/api/*)。
stdio 拉起的进程启动时探测服务：服务在跑则退居 standby（不恢复监听、不落盘，读工具照常），
避免与常驻服务双写存储。

注意：stdio 模式下严禁向 stdout 打印任何内容（会破坏 JSON-RPC 协议），日志一律走 stderr。
"""
import json
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path

# 项目目录只放代码：不在这里生成 __pycache__（.pyc 会内嵌本机绝对路径）；
# 配置与运行数据默认落在用户目录（见 _user_home / default_data_dir）。
sys.dont_write_bytecode = True

_DIR = Path(__file__).resolve().parent


def _user_home():
    """用户级目录（项目之外）。Windows: %LOCALAPPDATA%\\wechat-reader；其他系统: ~/.wechat-reader。"""
    base = os.environ.get("LOCALAPPDATA") or (Path.home() / ".local" / "share")
    return Path(base) / "wechat-reader"


def _config_path():
    """配置文件位置（按优先级）：
    1) 环境变量 WECHAT_READER_CONFIG 指定的文件
    2) 项目目录内的旧版 wechat_reader_mcp/config.json（仅当已存在，兼容老安装）
    3) 用户目录 <用户级目录>/config.json（默认；首次保存时自动创建）
    """
    env = os.environ.get("WECHAT_READER_CONFIG")
    if env:
        return Path(env)
    legacy = _DIR / "config.json"
    if legacy.exists():
        return legacy
    return _user_home() / "config.json"


def default_data_dir():
    """默认运行数据目录（config 的 data_dir 为空时使用）：用户目录下的 data/。"""
    return _user_home() / "data"


# 兼容两种启动方式：python -m wechat_reader_mcp.server（包内相对导入）/
# python wechat_reader_mcp/server.py（脚本方式，MCP 客户端默认写法）
try:
    from .wx_client import WxClient, detect_client
    from .store import META_FILE, DayStore, fmt_ts, key_of, safe_filename
    from .render_md import md_is_stale, render_days, write_index
except ImportError:
    _ROOT = _DIR.parent
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    from wechat_reader_mcp.wx_client import WxClient, detect_client
    from wechat_reader_mcp.store import META_FILE, DayStore, fmt_ts, key_of, safe_filename
    from wechat_reader_mcp.render_md import md_is_stale, render_days, write_index

_DEFAULT_CONFIG = {
    "allow_send": False,        # 为 true 时才注册 wechat_send 工具
    "listen_chats": [],         # 启动时登记按需监听的会话名
    "poll_wait_max": 25,        # wechat_listen_poll 最大阻塞等待秒数
    "auto_sync": {              # 本地存储配置（按需更新，无后台定时循环）
        "enabled": False,       # 总开关：开启时监听 poll 到的新消息同步落盘
        "chats": [],            # 纳入同步列表的会话名；空则跟随 listen_chats
        "out_dir": "",          # 本地数据根目录（<会话>/chat.db）；空则 <用户目录>/data/exports
        "render_md": True,      # 更新有变化时是否同步渲染当天的 chat.md
        "interval": 30,         # 保留键（已不再后台防抖，改为同步渲染）
        "media_backfill": 100,  # 补拉最近多少条内的媒体本体（0=不补）
        "store_backfill": 50000,  # 首次全量建库或指定重拉时的条数上限（0=只记新消息）
        "reconcile": 0,         # 保留键（已去掉后台定时对账，改为按需单人更新）
    },
    "media_dir": "",            # wechat_media_fetch 解密落盘目录；空则 <data_dir>/media
    "data_dir": "",             # 运行数据根目录（服务锁/日志/解密快照）；空则 <用户目录>/data
    "service": {                # 常驻服务模式（service.py）：API/MCP 同端口
        "host": "127.0.0.1",
        "port": 8790,
    },
}

MAX_LIMIT = 200      # wechat_read 单次最多返回条数
_UPDATE_TAIL = 200   # 增量更新时额外复核最近多少条（刷新后来才补齐的媒体元数据等）
_MAX_ERRORS = 20     # 状态里最多保留多少条落盘失败记录


def _load_cfg():
    cfg = dict(_DEFAULT_CONFIG)
    try:
        cfg.update(json.loads(_config_path().read_text("utf-8")))
    except Exception:
        pass
    return cfg


def _save_cfg(cfg):
    try:
        path = _config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), "utf-8")
    except Exception:
        pass


def _j(obj) -> str:
    """统一返回 pretty JSON 字符串（所有 MCP 客户端都能读）。"""
    return json.dumps(obj, ensure_ascii=False, indent=2)


def _log(msg):
    """诊断信息走 stderr（stdio 模式严禁写 stdout）；没有 stderr 的静默服务交给 logging。"""
    if sys.stderr:
        print(msg, file=sys.stderr)
    else:
        logging.getLogger("wechat-service").warning(msg)


class _App:
    """MCP 工具与 REST API 共享的单例状态。"""

    def __init__(self):
        self.cfg = _load_cfg()
        base = Path(self.cfg.get("data_dir") or default_data_dir())
        sync = self.cfg.get("auto_sync") or {}
        self.wxc = WxClient(snapshot_dir=base / "wx_snapshot")
        self._pending = []              # 监听缓冲的待取新消息
        self._buf_lock = threading.Lock()
        self._started = False
        # 本地数据根目录：每个会话一个文件夹，消息存 chat.db（结构见 store.py）
        self.store = DayStore(Path(sync.get("out_dir") or (base / "exports")))
        self.media_dir = Path(self.cfg.get("media_dir") or (base / "media"))
        self._legacy_store_dir = Path(sync.get("store_dir") or (base / "store"))
        self._dirty = {}                # 保留兼容字段（已改为同步渲染，恒为空）
        self._dir_of = {}               # username -> 会话文件夹（进程内缓存）
        self._store_errors = []         # 最近的落盘失败 {at, op, where, error}
        self._err_lock = threading.Lock()
        self.reconcile_at = 0.0         # 最近一次按需更新时刻
        self.migration = None           # 旧版存储的迁移报告
        self._downloader = None         # MediaDownloader 懒加载（首次取媒体才 import）
        self.last_drain_at = 0.0        # 最近一次按需 poll 时刻
        self._standby = None            # None=未探测；True=常驻服务在跑，本进程退居 standby
        self._jobs = {}                 # chat -> {"running", "done", "at"} 一次性后台任务状态

    def close(self):
        """释放存储与快照连接（退出/测试收尾用）。"""
        try:
            self.store.close()
        except Exception:
            pass
        try:
            self.wxc.reset()
        except Exception:
            pass

    # ---------------- 常驻服务共存 ----------------

    def service_url(self):
        svc = self.cfg.get("service") or {}
        return f"http://{svc.get('host', '127.0.0.1')}:{int(svc.get('port', 8790))}"

    def probe_service(self):
        """探测常驻服务是否在跑（GET /api/ping，1s 超时，结果进程内缓存）。

        stdio 子进程据此退居 standby（不恢复监听、auto_sync 让位），避免双写。
        service.py 在启动时把自己钉为 _standby=False，因此服务自身不受探测影响。
        """
        if self._standby is None:
            try:
                import urllib.request
                with urllib.request.urlopen(self.service_url() + "/api/ping",
                                            timeout=1.0) as r:
                    self._standby = (r.status == 200)
            except Exception:
                self._standby = False
        return self._standby

    # ---------------- 同步与落盘 ----------------

    def auto_sync_enabled(self):
        if self.probe_service():
            return False    # 常驻服务在跑，落盘由它统一负责（防双写）
        return bool((self.cfg.get("auto_sync") or {}).get("enabled"))

    def _render_enabled(self):
        if self.probe_service():
            return False
        return bool((self.cfg.get("auto_sync") or {}).get("render_md", True))

    def _sync_names(self):
        """配置里的同步会话名（config chats 优先，空则跟随监听列表）。"""
        sync = self.cfg.get("auto_sync") or {}
        names = list(sync.get("chats") or [])
        return [n for n in names if n] or list(self.cfg.get("listen_chats", []))

    def _sync_usernames(self):
        """同步会话的 username：监听中的 + 配置里已解析出 username 的。"""
        out = set(self.wxc._listened)
        for n in self._sync_names():
            u = self.wxc._by_name.get(n)
            if u:
                out.add(u)
        return out

    def _chat_dir_for(self, username, display):
        """username → 会话文件夹。身份以 chat.json 为准：显示名只是给人看的。"""
        d = self._dir_of.get(username)
        if d is not None and (d / META_FILE).is_file():
            # 文件夹还是按 username 建的、而现在查到了显示名：不走缓存，交给 ensure 归位
            if display == username or self.store.name_of(d) != username:
                return d
        d = self.store.ensure(username, display)
        self._dir_of[username] = d
        return d

    def _store_error(self, op, where, e):
        """落盘失败不再无声：进状态（/api/status、wechat_status）并记日志。"""
        err = {"at": fmt_ts(time.time()), "op": op,
               "where": str(where)[-80:], "error": f"{e}"[:200]}
        with self._err_lock:
            self._store_errors.append(err)
            del self._store_errors[:-_MAX_ERRORS]
        _log(f"[store] {op} 失败 {where}: {e}")

    def _render_changed(self, chat_dir, days):
        """把有改动的日期同步渲染成 chat.md + 重写 index.md（单日仅需几毫秒）。"""
        if not days or not self._render_enabled():
            return 0
        try:
            written = render_days(self.store, chat_dir, days)
            write_index(self.store, chat_dir)
            return len(written)
        except Exception as e:
            self._store_error("render", chat_dir, e)
            return 0

    def _append_store(self, msgs):
        """新消息追加进本地库；有改动的日期同步重渲染。"""
        users, names = self._sync_usernames(), self._sync_names()
        by_chat = {}
        for m in msgs:
            if m.get("username") in users or m.get("chat") in names:
                by_chat.setdefault(m.get("username", ""), []).append(m)
        for username, ms in by_chat.items():
            try:
                d = self._chat_dir_for(username, ms[0].get("chat", ""))
                touched = self.store.append(d, ms)
                if touched:
                    self._render_changed(d, touched)
            except Exception as e:
                self._store_error("append", username, e)

    def render_chat(self, chat, days=None):
        """从本地存储重渲染 md（不读微信库，微信离线同样可用）。返回写入的文件数。"""
        d = self.store.find(chat)
        if d is None:
            username = self.wxc._resolve(chat)
            d = self._chat_dir_for(username, self.wxc._display_of(username))
        written = render_days(self.store, d, days)
        write_index(self.store, d)
        return len(written)

    # ---------------- 媒体落盘 / 补拉 ----------------

    def _download_media(self, chat_dir, m):
        """把一条媒体消息的本体落到它那天的 media/（已落过就不再下）。返回是否新落盘。"""
        tz = self.store.tz_of(chat_dir)
        day = self.store.day_of(chat_dir, m.get("ts", 0))
        if self.store.match_media(self.store.media_index(chat_dir, [day]),
                                  m.get("local_id"), m.get("ts", 0), tz):
            return False
        dest = self.store.media_dir(chat_dir, day)
        dest.mkdir(parents=True, exist_ok=True)
        path = self.wxc.download_media_to(
            m.get("username", ""), m.get("local_id"), str(dest), m.get("ts", 0),
            shard=m.get("shard"), kind=m.get("mtype"), tz=tz)
        if not path:
            return False
        try:
            rel = Path(path).relative_to(chat_dir)
            self.store.note_media(chat_dir, m.get("local_id"), m.get("ts", 0), rel)
        except Exception:
            pass
        return True

    def _auto_media(self, msgs):
        """同步会话的新媒体消息（图片/语音/视频/文件）本体落位，有落位同步更新当天 md。"""
        users, names = self._sync_usernames(), self._sync_names()
        touched = {}
        for m in msgs:
            if not (m.get("username") in users or m.get("chat") in names):
                continue
            if m.get("local_id") is None or not self.wxc.is_downloadable(m):
                continue
            try:
                d = self._chat_dir_for(m.get("username", ""), m.get("chat", ""))
                if self._download_media(d, m):
                    touched.setdefault(d, set()).add(self.store.day_of(d, m.get("ts", 0)))
            except Exception as e:
                self._store_error("media", m.get("username", ""), e)
        for d, days in touched.items():
            self._render_changed(d, days)

    def _job(self, chat, fn):
        """跑一个一次性后台任务（如开启同步时的首次媒体补拉），防同会话并发重复。"""
        job = self._jobs.get(chat)
        if job and job.get("running"):
            return False
        self._jobs[chat] = {"running": True, "done": 0, "error": "", "at": time.time()}
        box = self._jobs[chat]

        def run():
            try:
                box["done"] = fn()
                box["ok"] = True
            except Exception as e:
                box["ok"] = False
                box["error"] = str(e)[:200]
            finally:
                box["running"] = False
                box["at"] = time.time()
        threading.Thread(target=run, daemon=True).start()
        return True

    def backfill_media(self, chat_name, count=None):
        """补拉该会话最近的历史媒体本体（只解本机有缓存的；返回新落盘条数）。"""
        sync = self.cfg.get("auto_sync") or {}
        count = int(count if count is not None else sync.get("media_backfill", 100))
        username = self.wxc._resolve(chat_name)
        d = self._chat_dir_for(username, self.wxc._display_of(username))
        rows = self.wxc.read_history_username(username, limit=max(count * 8, 800))
        picked, saved, touched = 0, 0, set()
        for m in reversed(rows):                  # 新 → 旧
            if picked >= max(0, count):
                break
            if not self.wxc.is_downloadable(m) or m.get("local_id") is None:
                continue
            picked += 1
            if self._download_media(d, m):         # 已落位的不重复下载
                saved += 1
                touched.add(self.store.day_of(d, m.get("ts", 0)))
        if touched:
            self._render_changed(d, touched)
        return saved

    def update_chat(self, chat_name, limit=None):
        """按需更新单个会话（核心热路径）。

        - 已有本地库且有游标、且未显式指定 limit：走增量（游标之后 + 最新 200 条复核），
          通常十几毫秒完成；有新增的媒体消息顺手落位
        - 首次建库 / 还没记录过游标 / 显式传了 limit：全量合并最近 limit 条并记下新游标
        - 有变化的日期同步重渲染 md
        """
        t0 = time.perf_counter()
        sync = self.cfg.get("auto_sync") or {}
        username = self.wxc._resolve(chat_name)
        d = self._chat_dir_for(username, self.wxc._display_of(username))
        if limit is not None and int(limit) <= 0:
            return {"count": self.store.count(d), "added": 0, "changed_days": [],
                    "incremental": True, "ms": round((time.perf_counter() - t0) * 1000, 1)}

        has_data = self.store.count(d) > 0
        cursor = self.store.get_meta(d, "cursor") if (limit is None and has_data) else None
        full_limit = int(limit if limit is not None else (sync.get("store_backfill", 50000) or 50000))
        rows, new_cursor = self.wxc.read_since(username, cursor, limit=full_limit, tail=_UPDATE_TAIL)
        changed, added = self.store.merge(d, rows)
        if new_cursor:
            self.store.set_meta(d, "cursor", new_cursor)

        # 增量更新收到的新媒体消息顺手落位（首次全量不在此处阻塞下载历史媒体）
        if cursor is not None and added and int(sync.get("media_backfill", 100) or 0) > 0:
            for m in rows:
                if key_of(m) in added and m.get("local_id") is not None and self.wxc.is_downloadable(m):
                    try:
                        if self._download_media(d, m):
                            changed.add(self.store.day_of(d, m.get("ts", 0)))
                    except Exception as e:
                        self._store_error("media", username, e)

        if changed:
            self._render_changed(d, changed)
        self.reconcile_at = time.time()
        return {"count": self.store.count(d), "added": len(added),
                "changed_days": sorted(changed), "incremental": cursor is not None,
                "ms": round((time.perf_counter() - t0) * 1000, 1)}

    def backfill_store(self, chat_name, limit=None):
        """把该会话并入本地存储（已建库则增量更新；指定 limit 则按条数全量合并）。返回最终条数。"""
        return self.update_chat(chat_name, limit=limit)["count"]

    def _store_count(self, chat_dir):
        return self.store.count(chat_dir)

    # ---------------- 启动一次性迁移与自检 ----------------

    def _migrate_and_verify(self):
        """一次性迁移旧版单文件与旧版按天 JSONL 到 chat.db，再做一次 md 自检。"""
        legacy = self._legacy_store_dir
        summary = {"legacy_files": 0, "day_files": 0, "records": 0, "chats": 0, "skipped": []}
        try:
            rep = self.store.migrate_legacy(legacy)
            summary["legacy_files"] = rep["files"]
            summary["records"] += rep["records"]
            summary["chats"] += len(rep["chats"])
            summary["skipped"].extend(rep["skipped"])
            for c in rep["chats"]:
                self._render_changed(Path(c["dir"]), c["days"])
            if rep["files"] or rep["skipped"]:
                _log(f"[store] 旧版单文件存储已迁移：{rep}")
        except Exception as e:
            self._store_error("migrate-legacy", legacy, e)
        try:
            rep2 = self.store.migrate_day_files()
            summary["day_files"] = rep2["files"]
            summary["records"] += rep2["records"]
            summary["chats"] += rep2["chats"]
            summary["skipped"].extend(rep2["skipped"])
            if rep2["files"] or rep2["skipped"]:
                _log(f"[store] 旧版按天文件已迁入 chat.db：{rep2}")
        except Exception as e:
            self._store_error("migrate-days", self.store.root, e)
        self.migration = summary
        try:
            self._verify_md()
        except Exception as e:
            self._store_error("verify-md", "", e)

    def _verify_md(self):
        """md 自检：对不上数据指纹或缺失的日期立即重渲染。"""
        if not self._render_enabled():
            return
        for d, _meta in self.store.chats():
            stale = []
            for day in self.store.days(d):
                try:
                    if md_is_stale(self.store, d, day):
                        stale.append(day)
                except OSError:
                    pass
            if stale:
                self._render_changed(d, stale)

    def ensure_started(self):
        """首次调用时做一次迁移与监听列表登记（只跑一次，不启后台循环线程）。

        常驻服务在跑时本进程退居 standby：不恢复监听、不落盘，读工具照常可用。
        """
        if self._started:
            return
        self._started = True
        if self.probe_service():
            return
        threading.Thread(target=self._boot_once, daemon=True).start()

    def _boot_once(self):
        self._migrate_and_verify()
        self._restore_listeners()

    def listen_set(self, chat, on):
        """开/关某会话监听与同步名单（持久化到 config）。返回列表。"""
        if on:
            self.wxc.add_listen(chat)
        else:
            try:
                self.wxc.remove_listen(chat)
            except Exception:
                pass    # 未连接/未解析也允许：仅从持久列表移除
        chats = list(self.cfg.get("listen_chats", []))
        if on and chat not in chats:
            chats.append(chat)
        if not on and chat in chats:
            chats.remove(chat)
        self.cfg["listen_chats"] = chats
        _save_cfg(self.cfg)
        if on and self.auto_sync_enabled():
            try:
                sync = self.cfg.get("auto_sync") or {}
                # 首次开启时补齐一次本地存储与媒体；之后不再后台自动轮询
                if int(sync.get("store_backfill", 50000) or 0) > 0:
                    self._job(f"{chat}:store", lambda: self.backfill_store(chat))
                if int(sync.get("media_backfill", 100) or 0) > 0:
                    self._job(f"{chat}:media", lambda: self.backfill_media(chat))
            except Exception:
                pass
        return chats

    def reload_dirs(self):
        """配置热更新后重算数据目录（本地存储根目录 / 媒体目录 / 快照目录）。"""
        sync = self.cfg.get("auto_sync") or {}
        base = Path(self.cfg.get("data_dir") or default_data_dir())
        try:
            self.store.close()
        except Exception:
            pass
        self.store = DayStore(Path(sync.get("out_dir") or (base / "exports")))
        self.media_dir = Path(self.cfg.get("media_dir") or (base / "media"))
        self.wxc.snapshot_dir = base / "wx_snapshot"
        self._dir_of.clear()

    def _restore_listeners(self):
        """按配置登记监听游标（不启后台轮询线程，仅记录起点）。"""
        for name in list(self.cfg.get("listen_chats", [])):
            try:
                self.wxc.add_listen(name)
            except Exception:
                pass  # 微信可能尚未登录，等首次工具调用再连

    def drain(self):
        """按需拉一次监听会话的新消息并收进缓冲（auto_sync 开启时顺手落盘）。"""
        try:
            msgs = self.wxc.poll_listen()
        except Exception:
            msgs = []
        self.last_drain_at = time.time()
        if msgs:
            with self._buf_lock:
                self._pending.extend(msgs)
                if len(self._pending) > 2000:   # 防止长期不 poll 导致无限增长
                    del self._pending[:len(self._pending) - 2000]
            if self.auto_sync_enabled():
                try:
                    self._append_store(msgs)
                except Exception:
                    pass
                try:
                    self._auto_media(msgs)     # 媒体本体落位
                except Exception:
                    pass

    def take_pending(self, chat=None):
        """取走缓冲消息（chat 为空取全部；指定则只取该会话，其余保留）。"""
        self.drain()
        with self._buf_lock:
            if not chat:
                out, self._pending = list(self._pending), []
                return out
            hit = [m for m in self._pending if m.get("chat") == chat or m.get("username") == chat]
            if hit:
                self._pending = [m for m in self._pending
                                 if not (m.get("chat") == chat or m.get("username") == chat)]
            return hit

    def connect_or_error(self):
        """确保已连接微信。失败会丢弃半截状态并返回中文错误信息（不抛异常）。"""
        if self.wxc.connected():
            return None
        try:
            self.wxc.connect()
            return None
        except Exception as e:
            self.wxc.reset()
            return f"{e}"


app = _App()

from mcp.server.mcpserver import MCPServer  # noqa: E402

mcp = MCPServer(
    "wechat-reader",
    instructions=(
        "微信聊天数据读取工具（只读，数据来自本机微信数据库解密，全部本地运行）。"
        "典型用法：wechat_status 确认连接 → wechat_sessions 找会话名 → "
        "wechat_read 读最近消息（offset 翻更早）→ 需要等新消息时 wechat_listen_add 后循环 "
        "wechat_listen_poll。链接/引用/表情消息已解析为可读文本；要看图片/文件本体用 "
        "wechat_media_fetch 解密落盘。chat 参数用备注名/昵称/群名，特殊帐号可直接用 "
        "username（如 filehelper）。"
    ),
)


def _fmt_ts(ts: float) -> str:
    return fmt_ts(ts)         # 本机时区；会话存储里的时间一律按 chat.json 的固定时区算


def _msg_view(m: dict) -> dict:
    return {
        "time": _fmt_ts(m.get("ts", 0)),
        "ts": m.get("ts", 0),
        "chat": m.get("chat", ""),
        "direction": m.get("type", ""),      # in=对方发来 / out=我发出 / system=系统
        "sender": m.get("sender", ""),        # 群聊里的成员昵称；out 为空
        "content": m.get("content", ""),
    }


@mcp.tool()
def wechat_status() -> str:
    """检查微信连接状态。返回：是否已连接、微信客户端版本、底层库版本、我的账号(wxid/昵称)、正在监听的会话、待取新消息数、自动同步配置。首次调用会连接微信（提取数据库密钥约需几秒，需微信桌面端已登录）。"""
    app.ensure_started()
    err = app.connect_or_error()
    info = detect_client()
    try:
        import importlib.metadata as _im
        lib_ver = _im.version("wechatauto-replica")
    except Exception:
        lib_ver = ""
    if err:
        return _j({"ok": False, "connected": False, "error": err,
                   "client": info, "lib_version": lib_ver,
                   "hint": "请确认微信桌面端已登录（扫码），然后重试；"
                           "若微信刚升级过导致连接失败，可尝试 pip install -U wechatauto-replica"})
    try:
        me = app.wxc.self_display_name()
    except Exception:
        me = ""
    listened = [app.wxc._display_of(u) for u in app.wxc._listened]
    app.drain()
    with app._buf_lock:
        pending = len(app._pending)
    return _j({"ok": True, "connected": True,
               "client": {"exe": info.get("exe", ""), "version": info.get("version", "")},
               "lib_version": lib_ver,
               "me": {"nickname": me, "username": app.wxc._self_username},
               "listening": listened, "pending_new_messages": pending,
               "service": {"standby": app.probe_service(), "url": app.service_url()},
               "auto_sync": {"enabled": app.auto_sync_enabled(),
                             "chats": app._sync_names(),
                             "data_root": str(app.store.root),
                             "pending_renders": len(app._dirty),
                             "store_errors": len(app._store_errors)}})


@mcp.tool()
def wechat_sessions(query: str = "") -> str:
    """获取微信最近会话列表（含未读数），用于查找要读取的聊天对象名称。返回 [{name(备注/昵称), username, unread}]。query 非空时，额外附带按关键词搜到的联系人（昵称/备注匹配，可能包含不在最近会话里的人）。"""
    app.ensure_started()
    err = app.connect_or_error()
    if err:
        return _j({"ok": False, "error": err})
    sessions = app.wxc.get_sessions()
    if query:
        try:
            contacts = app.wxc.search_contacts(query) or []
        except Exception:
            contacts = []
        extra = [{"name": c.get("remark") or c.get("nick_name", ""),
                  "nickname": c.get("nick_name", ""), "remark": c.get("remark", ""),
                  "username": c.get("username", "")}
                 for c in contacts[:20] if c.get("username")]
        return _j({"ok": True, "count": len(sessions), "sessions": sessions,
                   "contacts_matched": extra})
    return _j({"ok": True, "count": len(sessions), "sessions": sessions})


@mcp.tool()
def wechat_read(chat: str, limit: int = 30, offset: int = 0) -> str:
    """读取指定会话的最近聊天记录（真实消息文本，来自本地微信数据库）。参数：chat=备注名/昵称/群名/username（文件传输助手可用 filehelper）；limit=条数(默认30，上限200)；offset=翻页偏移（0=最新一页，增大看更早历史）。返回按时间升序的消息列表：direction(in=对方/out=我/system=系统)、sender(群成员昵称)、content、time。"""
    app.ensure_started()
    err = app.connect_or_error()
    if err:
        return _j({"ok": False, "error": err})
    limit = max(1, min(int(limit), MAX_LIMIT))
    offset = max(0, int(offset))
    # 多取 1 条用于判断是否还有更早的历史；快照读极快，翻页深度放宽到 5000
    fetch = min(limit + offset + 1, 5000)
    try:
        msgs = app.wxc.read_history(chat, limit=fetch)
    except Exception as e:
        return _j({"ok": False, "error": f"{e}", "hint": "先用 wechat_sessions 查正确的会话名"})
    has_more = len(msgs) >= fetch
    end = len(msgs) - offset                 # 本页结束下标（升序列表）
    start = max(0, end - limit)
    page = msgs[start:end] if end > 0 else []
    views = [_msg_view(m) for m in page]
    return _j({"ok": True, "chat": chat, "count": len(views),
               "has_more_older": has_more,
               "next_offset": offset + len(views),
               "messages": views})


@mcp.tool()
def wechat_contacts(keyword: str) -> str:
    """搜索微信联系人/群（按昵称、备注、wxid 匹配）。返回 [{name, nickname, remark, username}]，username 可直接作为 wechat_read 的 chat 参数。"""
    app.ensure_started()
    err = app.connect_or_error()
    if err:
        return _j({"ok": False, "error": err})
    try:
        rows = app.wxc.search_contacts(keyword) or []
    except Exception as e:
        return _j({"ok": False, "error": f"{e}"})
    out = [{"name": c.get("remark") or c.get("nick_name", ""),
            "nickname": c.get("nick_name", ""), "remark": c.get("remark", ""),
            "username": c.get("username", "")}
           for c in rows[:30] if c.get("username")]
    return _j({"ok": True, "keyword": keyword, "count": len(out), "contacts": out})


@mcp.tool()
def wechat_media_fetch(chat: str, count: int = 5) -> str:
    """解密并落盘会话里最近的媒体消息（图片/视频/文件/语音），返回本地文件路径。微信 4.x 图片本地是 .dat 双重加密，本工具用数据库派生密钥解密成 jpg/png 存到 media 目录。参数：chat=会话名；count=取最近几个媒体（默认5，上限20）。注意：只解密微信本地已落地的文件；老图如果本机没有缓存，需先在微信客户端里点开一次再取。"""
    app.ensure_started()
    err = app.connect_or_error()
    if err:
        return _j({"ok": False, "error": err})
    try:
        uid = app.wxc._resolve(chat)
    except Exception as e:
        return _j({"ok": False, "error": f"{e}"})
    # 最近 500 条里挑媒体行（走快照读；链接/引用类卡片不可下载，只有真文件才取）
    rows = app.wxc.latest_rows(uid, limit=500) or []
    picked = []
    for r in rows:
        t = r.get("type", "")
        c = r.get("content", "")
        if t in ("图片", "语音", "视频") or (
                t == "文件/链接/卡片" and isinstance(c, str)
                and re.search(r"<type>\s*(?:6|74)\s*</type>", c)):
            picked.append(r)
            if len(picked) >= max(1, min(int(count), 20)):
                break
    if not picked:
        return _j({"ok": True, "chat": chat, "count": 0, "media": [],
                   "hint": "最近 500 条消息里没有可下载的媒体"})
    if app._downloader is None:
        from wechatauto import MediaDownloader
        app._downloader = MediaDownloader(app.wxc._db)
    save_dir = str(app.media_dir / safe_filename(chat))
    out = []
    for r in picked:
        path = None
        error = ""
        try:
            path = app._downloader.download_media(uid, r.get("local_id"), save_dir=save_dir)
        except Exception as e:
            error = str(e)[:120]
        out.append({"time": _fmt_ts(float(r.get("create_time", 0) or 0)),
                    "type": r.get("type", ""), "path": path or "",
                    "error": error,
                    "hint": "" if path else "本机无缓存；先在微信里点开该消息再取"})
    return _j({"ok": True, "chat": chat, "media_dir": save_dir,
               "count": sum(1 for o in out if o["path"]), "media": out})


@mcp.tool()
def wechat_listen_add(chat: str) -> str:
    """开始监听某个会话的新消息（记录起点；调用 wechat_listen_poll 时按需拉取新增消息）。监听列表会持久化，重启后自动恢复。"""
    app.ensure_started()
    err = app.connect_or_error()
    if err:
        return _j({"ok": False, "error": err})
    try:
        chats = app.listen_set(chat, True)
    except Exception as e:
        return _j({"ok": False, "error": f"{e}"})
    return _j({"ok": True, "chat": chat, "listening": chats,
               "hint": "新消息会在调用 wechat_listen_poll 时按需拉取"})


@mcp.tool()
def wechat_listen_remove(chat: str) -> str:
    """停止监听某个会话（缓冲区中该会话未取的消息保留，可继续用 wechat_listen_poll 取完）。"""
    try:
        chats = app.listen_set(chat, False)
    except Exception as e:
        return _j({"ok": False, "error": f"{e}"})
    return _j({"ok": True, "chat": chat, "listening": chats})


@mcp.tool()
def wechat_listen_poll(wait_seconds: float = 0, chat: str = "") -> str:
    """取走监听会话自上次 poll 以来新增的消息。参数：wait_seconds=没有新消息时最多等待多少秒（0=立即返回，上限25，适合"等对方回复"场景）；chat=留空取全部会话，或只取指定会话（其余保留）。返回消息列表（direction/sender/content/time），没有则为空列表。"""
    wait_seconds = max(0.0, min(float(wait_seconds), float(app.cfg.get("poll_wait_max", 25))))
    deadline = time.time() + wait_seconds
    while True:
        msgs = app.take_pending(chat or None)
        if msgs or time.time() >= deadline:
            return _j({"ok": True, "chat": chat or "(all)",
                       "count": len(msgs), "messages": [_msg_view(m) for m in msgs]})
        # 等待期间顺带确认连接存活
        try:
            app.wxc.connected() or app.wxc.connect()
        except Exception:
            pass
        time.sleep(0.5)


if app.cfg.get("allow_send"):
    @mcp.tool()
    def wechat_send(chat: str, text: str) -> str:
        """【已按配置开启】通过真实微信客户端发送文本消息。注意：需要桌面解锁且微信窗口可见；请谨慎使用，避免高频发送。"""
        app.ensure_started()
        err = app.connect_or_error()
        if err:
            return _j({"ok": False, "error": err})
        try:
            app.wxc.send(chat, text)
            return _j({"ok": True, "chat": chat, "sent": text})
        except Exception as e:
            return _j({"ok": False, "error": f"{e}",
                       "hint": "GUI 发送需要桌面未锁屏、微信窗口未被遮挡"})


def main():
    if sys.stderr:
        try:
            sys.stderr.reconfigure(encoding="utf-8")
        except Exception:
            pass
    sse = "--sse" in sys.argv
    if sse:
        mcp.run("sse", host="127.0.0.1", port=8790)
    else:
        mcp.run("stdio")


if __name__ == "__main__":
    main()
