# -*- coding: utf-8 -*-
"""微信接入层（基于 wechatauto-replica，适配微信 4.1.12+ 硬渲染客户端）。

- 读消息：本地 SQLCipher 数据库直读（真实数据，非截图/OCR；只读内存扫描取密钥，无注入）
- 监听：按需轮询——有人来取（wechat_listen_poll）时才去库里读这个会话新增的行，平时不占资源
- 发送：wechatauto.guia.quick_send（UIA 热激活 + 坐标/OCR 兜底驱动真实客户端）

对外消息统一归一化为: {chat, type(in/out/system), sender, content, ts, username,
                      mtype, local_id, shard?, media?}。链接/引用/表情等 XML 消息解析为可读文本（如
"[链接] 标题：摘要"），图片/表情的 md5 等元数据放进 media 字段。
"""
import ctypes
import hashlib
import logging
import os
import re
import sqlite3
import struct
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from .wx_snapshot import ShardSnapshot, SnapshotError
except ImportError:                                   # 脚本方式运行
    from wechat_reader_mcp.wx_snapshot import ShardSnapshot, SnapshotError

# 常见安装路径（按优先级）；4.x 客户端叫 Weixin.exe，3.9.x 叫 WeChat.exe
_CLIENT_CANDIDATES = [
    (r"C:\Program Files\Tencent\Weixin\Weixin.exe", "4.x"),
    (r"C:\Program Files (x86)\Tencent\Weixin\Weixin.exe", "4.x"),
    (r"C:\Program Files\Tencent\WeChat\WeChat.exe", "3.9.x"),
    (r"C:\Program Files (x86)\Tencent\WeChat\WeChat.exe", "3.9.x"),
]

# wechatauto 的友好类型 → 展示占位（解析不出更多内容时兜底）
# appmsg<type> → 卡片种类（微信协议固定值；未列出的按"卡片"兜底）
_APPMSG_KINDS = {"3": "音乐", "4": "视频", "5": "链接", "6": "文件", "8": "表情",
                 "19": "聊天记录", "33": "小程序", "36": "小程序", "38": "小程序",
                 "51": "视频号", "57": "引用", "74": "文件"}

# 群消息正文里的发送者前缀（"wxid_xxx:\n正文"），单聊没有
_GROUP_PREFIX_RE = re.compile(
    r"^(wxid_[A-Za-z0-9_]+|gh_[A-Za-z0-9]+|\d+@chatroom|[A-Za-z0-9_-]{8,40}):[ \t]*\n?")

_NAME_RETRY = 60.0     # 秒：没查到显示名的 username，隔这么久再查一次

log = logging.getLogger("wechat-reader")

_ROW_SQL = ("SELECT local_id, local_type, real_sender_id, create_time, message_content, "
            "compress_content, server_id, sort_seq, ? AS shard FROM %s %s")


def _xml_root(text):
    """尽力解析 XML；失败返回 None（消息里的 XML 偶有截断/脏字符）。"""
    try:
        return ET.fromstring(re.sub(r"^\s*<\?xml[^>]*\?>\s*", "", text.strip()))
    except Exception:
        return None


def _findtext(root, path, max_len=0):
    v = (root.findtext(path) or "").strip()
    if max_len and len(v) > max_len:
        v = v[:max_len] + "…"
    return v


def _parse_appmsg(xml_text):
    """type 49 卡片 XML → (展示文本, 媒体元数据)。解析失败返回 (None, None)。"""
    root = _xml_root(xml_text)
    if root is None:
        return None, None
    appmsg = root.find(".//appmsg")
    if appmsg is None:
        return None, None
    kind = _APPMSG_KINDS.get(_findtext(appmsg, "type"), "卡片")
    title = _findtext(appmsg, "title", 80)
    des = _findtext(appmsg, "des", 80)
    url = _findtext(appmsg, "url")
    meta = {"kind": "appmsg", "appmsg_type": kind}
    if url:
        meta["url"] = url
    if des:
        meta["des"] = des
    if kind == "链接":
        text = f"[链接] {title}" + (f"：{des}" if des and des != title else "")
    elif kind == "引用":
        refer = appmsg.find(".//refermsg")
        src = ""
        if refer is not None:
            who = _findtext(refer, "displayname", 30)
            body = (refer.findtext("content") or "").strip()
            body = _GROUP_PREFIX_RE.sub("", body, count=1)
            if body.startswith("<"):            # 引用的是图片/视频等媒体，正文是嵌套 XML
                body = "[媒体消息]"
            elif len(body) > 40:
                body = body[:40] + "…"
            src = f" ↩ {who}：{body}" if who or body else ""
        text = f"[引用] {title}{src}"
    elif kind == "聊天记录":
        text = f"[聊天记录] {title}" + (f"（{des}…）" if des else "")
    else:
        text = f"[{kind}] {title}" if title else f"[{kind}]"
    return text, meta


def _parse_emoji(xml_text):
    """type 47 动画表情 XML → [表情#md5前6位]（同一表情同 id，可统计复用）。"""
    m = re.search(r'md5\s*=\s*"([0-9a-fA-F]{32})"', xml_text)
    if not m:
        return None, None
    short = m.group(1)[:6].lower()
    meta = {"kind": "emoji", "md5": m.group(1).lower()}
    return f"[表情#{short}]", meta


def _parse_image(xml_text):
    """type 3 图片 XML → 媒体元数据（md5/尺寸；正文仍用占位保持 md 干净）。"""
    m = re.search(r'md5\s*=\s*"([0-9a-fA-F]{32})"', xml_text)
    if not m:
        return None, None
    meta = {"kind": "image", "md5": m.group(1).lower()}
    for attr, key in (("cdnthumbheight", "h"), ("cdnthumbwidth", "w"), ("length", "bytes")):
        mm = re.search(r'%s\s*=\s*"(\d+)"' % attr, xml_text)
        if mm:
            meta[key] = int(mm.group(1))
    return None, meta


def _file_version(path):
    """用 Win32 Version API 读 exe 的 ProductVersion。失败返回空串。"""
    try:
        size = ctypes.windll.version.GetFileVersionInfoSizeW(path, None)
        if not size:
            return ""
        data = ctypes.create_string_buffer(size)
        if not ctypes.windll.version.GetFileVersionInfoW(path, 0, size, data):
            return ""

        def query(key):
            buf = ctypes.c_wchar_p()
            blen = ctypes.c_uint()
            ok = ctypes.windll.version.VerQueryValueW(
                data, key, ctypes.byref(buf), ctypes.byref(blen))
            return buf.value if ok and buf.value else ""

        trans = query("\\VarFileInfo\\Translation")
        if trans:
            raw = trans.encode("utf-16-le", "replace")[:4]
            if len(raw) == 4:
                lang, cp = struct.unpack("<HH", raw)
                for key in (f"\\StringFileInfo\\{lang:04x}{cp:04x}\\ProductVersion",
                            f"\\StringFileInfo\\{lang:04x}{cp:04x}\\FileVersion"):
                    v = query(key)
                    if v:
                        return v
        for cp in ("080404b0", "040904b0"):
            v = query(f"\\StringFileInfo\\{cp}\\ProductVersion")
            if v:
                return v
    except Exception:
        pass
    return ""


def detect_client():
    """检测已安装的微信桌面客户端。返回 {'exe','version','gen'}。"""
    for path, gen in _CLIENT_CANDIDATES:
        if os.path.exists(path):
            return {"exe": path, "version": _file_version(path), "gen": gen}
    return {"exe": "", "version": "", "gen": ""}


class WxReader:
    """读微信消息：在解密快照上跑自己的 SQL（见 wx_snapshot）。

    底层库（wechatauto）在这里只负责两件事：给密钥、把一行转成统一的消息 dict。它的公共
    接口 get_messages 每次都要"打开全部分片 → 逐个探测 → 关闭"，而且 WAL 一动就整库重新
    解密；这里一个会话只碰它所在的分片，只读需要的那几行。
    快照出任何问题（SnapshotError）都退回底层库的读法：慢一点、粗一点，但能用。"""

    def __init__(self, db, snapshot_dir, log=None):
        self.db = db
        self.dir = Path(snapshot_dir)
        self._log = log or (lambda msg: None)
        self._snaps = {}        # 分片 -> ShardSnapshot
        self._where = {}        # username -> 持有它的表的分片
        self._rels = None       # 上次看到的分片列表
        self._maps = {}         # 分片 -> (代数, {发送者编号: username})
        self._lock = threading.RLock()

    def close(self):
        with self._lock:
            for s in self._snaps.values():
                s.close()
            self._snaps, self._where, self._maps = {}, {}, {}

    # ---------------- 分片 / 快照 ----------------

    def _shards(self):
        """当前的消息分片（相对路径）。微信新建了分片时，按会话缓存的位置全部作废。"""
        with self._lock:
            rels = list(self.db._message_dbs())       # 便宜：列一次目录做比较
            if rels != self._rels:
                for rel in [r for r in self._snaps if r not in rels]:
                    self._snaps.pop(rel).close()      # 旧分片被微信清掉了
                self._rels, self._where, self._maps = rels, {}, {}
            return rels

    def _snap(self, rel):
        with self._lock:
            s = self._snaps.get(rel)
            if s is None:
                key = self.db._keys.get(rel)
                if not key:
                    raise SnapshotError(f"数据库无可用密钥: {rel}")
                try:
                    from wechatauto.db import _sqlite_text_factory as tf
                except Exception:
                    tf = lambda b: b.decode("utf-8", "replace")
                s = self._snaps[rel] = ShardSnapshot(self.db._db_path(rel), key, str(self.dir),
                                                     rel.replace(os.sep, "__"), text_factory=tf)
            return s

    @contextmanager
    def _reading(self, rel):
        with self._snap(rel).read() as conn:
            yield conn

    @staticmethod
    def table_of(user):
        return "Msg_" + hashlib.md5(user.encode()).hexdigest()

    @staticmethod
    def _has_table(conn, table):
        return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                            (table,)).fetchone() is not None

    def read_shards(self, user):
        """(表名, 要读的分片)：持有这个会话的表的那些分片，外加最新的分片（新消息都落在那儿）。"""
        rels = self._shards()
        table = self.table_of(user)
        with self._lock:
            hit = self._where.get(user)
        if hit is None:
            hit = []
            for rel in rels:
                with self._reading(rel) as c:
                    if self._has_table(c, table):
                        hit.append(rel)
            with self._lock:
                self._where[user] = list(hit)
        use = list(hit)
        if rels and rels[-1] not in use:              # 这个会话刚刚出现在最新的分片里
            with self._reading(rels[-1]) as c:
                if self._has_table(c, table):
                    use.append(rels[-1])
        return table, use

    def _sender_maps(self, use):
        """各分片的 {发送者编号: username}（分片里的 Name2Id 表）。快照每写一次就重读一次。"""
        maps = {}
        for rel in use:
            snap = self._snap(rel)
            with self._lock:
                cached = self._maps.get(rel)
            if not cached or cached[0] != snap.generation:
                with self._reading(rel) as c:
                    cached = (snap.generation,
                              {int(r): (u or "") for r, u in c.execute("SELECT rowid, user_name FROM Name2Id")})
                with self._lock:
                    self._maps[rel] = cached
            maps[rel.replace(os.sep, "__")] = cached[1]
        return maps

    def _query(self, user, build):
        """在各个分片的快照上执行查询 → (行, 分片列表)。快照出问题抛 SnapshotError。"""
        table, use = self.read_shards(user)
        rows = []
        for rel in use:
            label = rel.replace(os.sep, "__")
            with self._reading(rel) as c:
                old, c.row_factory = c.row_factory, sqlite3.Row
                try:
                    rows += build(c, table, label)
                finally:
                    c.row_factory = old
        return rows, use

    def _dicts(self, rows, use):
        """原始行 → 底层库统一的消息 dict（发送者按各自分片的 Name2Id 解析）。"""
        return [self.db._msg_row_to_dict(r, self._sender_maps(use)) for r in rows]

    def _fallback(self, why):
        self._log(f"解密快照不可用，退回底层库读法：{why}")

    # ---------------- 对外 ----------------

    def max_seq(self, user):
        """{分片: 这个会话在该分片里最大的 sort_seq}——增量读取的游标。"""
        try:
            rows, use = self._query(user, lambda c, t, _l: c.execute(
                "SELECT COALESCE(MAX(sort_seq), 0) FROM [%s]" % t).fetchall())
            return {rel.replace(os.sep, "__"): (r[0] or 0) for rel, r in zip(use, rows)}
        except SnapshotError as e:
            self._fallback(e)
            top = self.db.get_messages(user, limit=1) or []
            return {m.get("shard", ""): m.get("sort_seq") or 0 for m in top}

    def latest(self, user, limit):
        """最新 limit 行（时间倒序）。与底层库 get_messages(user, limit) 逐条一致。"""
        try:
            rows, use = self._query(user, lambda c, t, l: c.execute(
                _ROW_SQL % ("[%s]" % t, "ORDER BY sort_seq DESC, local_id ASC LIMIT ?"),
                (l, limit)).fetchall())
            rows.sort(key=lambda r: r["sort_seq"], reverse=True)
            return self._dicts(rows[:limit], use)
        except SnapshotError as e:
            self._fallback(e)
            return self.db.get_messages(user, limit=int(limit)) or []

    def after(self, user, cursor):
        """游标之后的全部行（时间正序）。cursor：{分片: 已读到的 sort_seq}。"""
        try:
            rows, use = self._query(user, lambda c, t, l: c.execute(
                _ROW_SQL % ("[%s]" % t, "WHERE sort_seq > ? ORDER BY sort_seq ASC, local_id ASC"),
                (l, cursor.get(l, 0))).fetchall())
            rows.sort(key=lambda r: r["sort_seq"])
            return self._dicts(rows, use)
        except SnapshotError as e:
            self._fallback(e)
            return self.db.get_new_messages(user, since_seq=min(list(cursor.values()) or [0]),
                                            limit=5000) or []

    def since(self, user, cursor, tail):
        """更新一个会话要读的行（时间正序）：游标之后的全部行 ∪ 最新的 tail 行。
        后者用来刷新"内容后来变了"的近期消息（比如图片下载完才有 md5）。"""
        try:
            picked, use = self._raw_since(user, cursor, tail)
            return self._dicts([r for _l, r in picked], use)
        except SnapshotError as e:
            self._fallback(e)
            uniq = {}
            for r in (self.db.get_new_messages(user, since_seq=min(list(cursor.values()) or [0]), limit=5000) or []) \
                    + (self.db.get_messages(user, limit=int(tail)) or []):
                uniq[(r.get("shard") or "", r.get("local_id"))] = r
            return sorted(uniq.values(), key=lambda r: (r.get("sort_seq") or 0, r.get("shard") or ""))

    def _raw_since(self, user, cursor, tail):
        table, use = self.read_shards(user)
        fresh, top = [], []
        for rel in use:
            label = rel.replace(os.sep, "__")
            with self._reading(rel) as c:
                old, c.row_factory = c.row_factory, sqlite3.Row
                try:
                    fresh += [(label, r) for r in c.execute(
                        _ROW_SQL % ("[%s]" % table, "WHERE sort_seq > ? ORDER BY sort_seq ASC, local_id ASC"),
                        (label, cursor.get(label, 0))).fetchall()]
                    top += [(label, r) for r in c.execute(
                        _ROW_SQL % ("[%s]" % table, "ORDER BY sort_seq DESC, local_id ASC LIMIT ?"),
                        (label, tail)).fetchall()] if tail else []
                finally:
                    c.row_factory = old
        # 各分片各取了 tail 条最新的：合并后只要最新的 tail 条（同一秒内保持先来后到）
        top.sort(key=lambda x: x[1]["sort_seq"])
        top = top[-tail:] if tail else []
        picked, seen = [], set()
        for label, r in top + fresh:
            if (label, r["local_id"]) in seen:
                continue
            seen.add((label, r["local_id"]))
            picked.append((label, r))
        picked.sort(key=lambda x: (x[1]["sort_seq"], x[0], x[1]["local_id"]))
        return picked, use


class WxClient:
    """统一微信操作入口。线程安全（服务线程共用）。"""

    def __init__(self, snapshot_dir=None):
        self._db = None
        self._lock = threading.RLock()
        self._send_lock = threading.Lock()
        self._by_name = {}             # 显示名 -> username
        self._by_user = {}             # username -> 显示名
        self._name_miss = {}           # username -> 最近一次没查到显示名的时刻（稍后重查）
        self._listened = []            # 已监听的 username
        self._cursor = {}              # username -> {分片: 已读到的 sort_seq}
        self._self_username = ""
        self._media_dl = None          # MediaDownloader 懒加载（首次取媒体才建）
        self._reader = None            # WxReader：连上微信后才有
        # 解密快照目录：常驻服务传自己的数据目录；单独跑脚本时放临时目录
        self.snapshot_dir = Path(snapshot_dir or (Path(tempfile.gettempdir()) / "wechat-reader-snapshots"))
        self.client_info = detect_client()

    # ---------------- 连接 ----------------

    def connected(self):
        return self._db is not None

    def connect(self):
        """连接微信（要求桌面端已登录：密钥在进程内存中）。失败抛 RuntimeError。"""
        with self._lock:
            if self._db is not None:
                return True
            try:
                from wechatauto import WeChatDB
            except ImportError as e:
                raise RuntimeError(f"未安装 wechatauto-replica（{e}）: pip install wechatauto-replica")
            try:
                db = WeChatDB()
                self_username = (db.get_self_info() or {}).get("username", "")
            except Exception as e:
                raise RuntimeError(f"连接微信数据库失败：{e}。请确认微信桌面端已登录后重试。")
            self._db, self._self_username = db, self_username
            self._reader = WxReader(db, self.snapshot_dir, log.warning)
            return True

    def self_display_name(self):
        """自己的显示名（连接后可用）。"""
        if self._self_username:
            return self._display_of(self._self_username)
        return ""

    def reset(self):
        """丢弃当前连接（出错后可自动重连重建）。"""
        with self._lock:
            if self._reader is not None:
                try:
                    self._reader.close()
                except Exception:
                    pass
            self._reader = None
            self._db = None

    # ---------------- 名称解析 ----------------

    def _display_of(self, username):
        """username -> 显示名（备注优先于昵称，尽力而为）。

        查不到时先返回 username 本身，但**不缓存**，隔 _NAME_RETRY 秒再查：
        否则一次瞬时失败（库还没解密好、刚好被占用）会把 wxid 当成名字永久记住，
        落盘的会话文件夹就跟着变成一堆 wxid。"""
        if username in self._by_user:
            return self._by_user[username]
        if time.time() - self._name_miss.get(username, 0.0) < _NAME_RETRY:
            return username
        try:
            nick = (self._db.get_nickname(username) or "").strip()
        except Exception:
            nick = ""
        if nick and nick != username:
            self._by_user[username] = nick
            self._by_name.setdefault(nick, username)
            return nick
        self._name_miss[username] = time.time()
        return username

    def _resolve(self, name):
        """显示名 -> username。找不到抛 RuntimeError。"""
        name = name.strip()
        if not name:
            raise RuntimeError("会话名为空")
        if name in self._by_name:
            return self._by_name[name]
        # 1) 会话列表精确匹配（备注或昵称）
        try:
            for s in self._db.get_sessions(limit=500):
                if s.get("username") == name:
                    # 拿 username 来查：不把 username 写进 _by_user，以免挡住后续查询真实备注/昵称
                    self._by_name[name] = name
                    return name
                disp = self._display_of(s.get("username", ""))
                if disp == name:
                    self._bind(name, s["username"])
                    return s["username"]
        except Exception:
            pass
        # 2) 联系人搜索精确匹配
        try:
            for c in self._db.search_contact(name):
                if (c.get("nick_name") == name or c.get("remark") == name) \
                        and c.get("username"):
                    self._bind(name, c["username"])
                    return c["username"]
        except Exception:
            pass
        # 3) 群名解析
        try:
            gid = self._db.group_name_to_id(name)
            if gid:
                self._bind(name, gid)
                return gid
        except Exception:
            pass
        raise RuntimeError(
            f"未找到会话「{name}」。请确认名称（备注/昵称）与微信一致；"
            f"特殊帐号可用 filehelper（文件传输助手）。")

    def _bind(self, name, username):
        self._by_name[name] = username
        self._by_user[username] = name

    # ---------------- 会话列表 ----------------

    def get_sessions(self, limit=100):
        """当前会话列表 [{name(显示名), username, unread, summary, last_time}]（尽力而为）。"""
        with self._lock:
            if self._db is None:
                return []
            try:
                sessions = self._db.get_sessions(limit=int(limit))
            except Exception:
                return []
        out = []
        for s in sessions:
            username = s.get("username", "")
            if not username or username.startswith("@placeholder"):
                continue
            out.append({"name": self._display_of(username),
                        "username": username,
                        "unread": s.get("unread", 0),
                        "summary": s.get("summary", ""),
                        "last_time": s.get("last_time", 0)})
        return out

    def search_contacts(self, keyword):
        """联系人搜索（显示名 + username + 备注），返回原始 dict 列表。"""
        with self._lock:
            if self._db is None:
                return []
            try:
                return self._db.search_contact(keyword) or []
            except Exception:
                return []

    # ---------------- 监听（按需轮询） ----------------

    def add_listen(self, name):
        """开始监听一个会话：记下它现在读到了哪儿，之后的新消息归 poll_listen 取。"""
        with self._lock:
            self.connect()
            username = self._resolve(name)
            if username not in self._listened:
                self._listened.append(username)
                try:
                    self._cursor[username] = self._reader.max_seq(username)   # 从现在起，不补历史
                except Exception:
                    pass                 # 这一下没读成：第一次 poll 时再定起点
            self._bind(name, username)

    def remove_listen(self, name):
        """停止监听一个会话（显示名或 username）。尽力而为：未连接时只清持久列表。"""
        with self._lock:
            username = self._by_name.get(name, name)
            if self._db is not None:
                try:
                    username = self._resolve(name)
                except Exception:
                    pass
            if username in self._listened:
                self._listened.remove(username)
            self._cursor.pop(username, None)

    def poll_listen(self):
        """取走各监听会话自上次取之后新增的消息。现在才去库里读：没人取就不读。"""
        out = []
        with self._lock:
            usernames, reader = list(self._listened), self._reader
        if reader is None:
            return out
        for username in usernames:
            cur = self._cursor.get(username)
            try:
                if cur is None:                       # 加监听时还没连上微信：现在才定起点
                    self._cursor[username] = reader.max_seq(username)
                    continue
                rows = reader.after(username, cur)
            except Exception as e:
                log.warning("读取会话新增消息失败：%s", e)
                continue
            for r in rows:
                shard = r.get("shard") or ""
                cur[shard] = max(cur.get(shard, 0), r.get("sort_seq") or 0)
                try:
                    m = self._normalize(username, r)
                except Exception:
                    m = None
                if m:
                    out.append(m)
            self._cursor[username] = cur
        return out

    # ---------------- 媒体 ----------------

    # 归一化 mtype → MediaDownloader 的按类型下载方法（都收 shard=）
    _MEDIA_FN = {"图片": "download_image", "语音": "download_voice",
                 "视频": "download_video", "文件": "download_file"}

    def download_media_to(self, username, local_id, dest_dir, ts=0.0,
                          shard=None, kind=None, tz=None):
        """下载一条消息的媒体本体并改名落位到 dest_dir。

        落位名 {YYYYMMDD_HHMMSS}_{local_id}{后缀}.{ext}：时间前缀自然排序，
        (时间前缀, local_id) 是渲染时反查文件的关联键（local_id 跨分片会重复，不能单用它）；
        后缀 _h 为原图、_thumb 为缩略图、文件消息为 "_原文件名"。
        kind + shard 都给了就按分片精确锁定这一行，不会下成同号的另一条消息。
        tz 为时间前缀用的时区偏移（分钟）；不给用本机时区。
        仅解本机已缓存的媒体；不支持/无缓存返回 None。
        """
        with self._lock:
            if self._db is None:
                return None
            if self._media_dl is None:
                from wechatauto import MediaDownloader
                self._media_dl = MediaDownloader(self._db)
            fn = self._MEDIA_FN.get(kind) if (kind and shard) else None
            if fn:
                src = getattr(self._media_dl, fn)(username, local_id, save_dir=str(dest_dir),
                                                  shard=shard)
            else:
                src = self._media_dl.download_media(username, local_id, save_dir=str(dest_dir))
        if not src:
            return None
        try:
            import os
            fname = os.path.basename(src)
            rest = fname[len(str(username)) + 1:] if fname.startswith(str(username) + "_") else fname
            stem, _, ext = rest.rpartition(".")
            if not stem:                       # 没有扩展名的怪文件，原样改名
                stem, ext = rest, "bin"
            lid = str(local_id)
            if not stem.startswith(lid):       # 保证 local_id 在文件名里（渲染反查用）
                stem = lid + "_" + stem
            try:
                zone = timezone(timedelta(minutes=int(tz))) if tz is not None else None
                stamp = datetime.fromtimestamp(
                    float(ts or 0) or time.time(), zone).strftime("%Y%m%d_%H%M%S")
            except Exception:
                stamp = time.strftime("%Y%m%d_%H%M%S")
            final = os.path.join(str(dest_dir), f"{stamp}_{stem}.{ext}")
            os.replace(src, final)
            return final
        except Exception:
            return src                         # 改名失败就用原名路径，本体已在

    @staticmethod
    def is_downloadable(m):
        """归一化消息是否可下载媒体本体（本地缓存）。表情(47) 微信加密，取不到。"""
        mtype = m.get("mtype") or ""
        if mtype in ("图片", "语音", "视频"):
            return True
        if mtype == "文件/链接/卡片":
            return (m.get("media") or {}).get("appmsg_type") == "文件"
        return False

    # ---------------- 历史消息 ----------------

    def read_history(self, name, limit=50):
        """读取指定会话最近 limit 条消息（时间升序返回）。"""
        with self._lock:
            self.connect()
            username = self._resolve(name)
        return self.read_history_username(username, limit=limit)

    def read_history_username(self, username, limit=50):
        """按 username 直读最近 limit 条（时间升序）。供更新、渲染线程和自动同步用。"""
        with self._lock:
            self.connect()
        rows = self._reader.latest(username, int(limit))
        return [m for m in (self._normalize(username, r) for r in reversed(rows)) if m]

    def latest_rows(self, username, limit=500):
        """最新若干条原始行（时间倒序），给手动取媒体挑行用。"""
        with self._lock:
            self.connect()
        return self._reader.latest(username, int(limit))

    def max_seq(self, username):
        """这个会话现在的读取位置（增量更新的游标）。"""
        with self._lock:
            self.connect()
        return self._reader.max_seq(username)

    def read_since(self, username, cursor, limit=50000, tail=200):
        """按需更新一个会话 → (归一化消息[升序], 新游标)。
        cursor 为 None 时全量读最近 limit 条；否则只读游标之后 + 最新 tail 条。"""
        with self._lock:
            self.connect()
        if cursor is None:
            raw = list(reversed(self._reader.latest(username, int(limit))))
        else:
            raw = self._reader.since(username, cursor, int(tail))
        msgs = [m for m in (self._normalize(username, r) for r in raw) if m]
        return msgs, self.advance(cursor, raw)

    @staticmethod
    def advance(cursor, rows):
        """把游标推进到这些行读到的位置（每个分片各自的最大 sort_seq）。"""
        cur = dict(cursor or {})
        for r in rows:
            shard = r.get("shard") or ""
            seq = r.get("sort_seq") or 0
            if seq > cur.get(shard, 0):
                cur[shard] = seq
        return cur

    # ---------------- 发送 ----------------

    def send(self, name, text):
        """通过真实客户端发送文本。成功返回 True，失败抛 RuntimeError。"""
        with self._lock:
            self.connect()
            username = self._resolve(name)
        from wechatauto.guia import quick_send
        with self._send_lock:                # GUI 操作串行化
            resp = quick_send(text, who=username, verify=True)
        if not getattr(resp, "is_success", False):
            raise RuntimeError(f"发送失败: {resp}")
        return True

    # ---------------- 归一化 ----------------

    def _normalize(self, username, m):
        """DB 消息行 → {chat, type(in/out/system), sender, content, ts, username, media?}"""
        mtype = str(m.get("type", "") or "")
        content = str(m.get("content", "") or "").strip()
        sender_username = m.get("sender_username", "") or ""
        chat = self._display_of(username)

        if mtype == "系统消息":
            nt, content = "system", (content or "系统消息")
            if content.startswith("<?xml") or content.startswith("<sysmsg"):
                # 撤回等系统事件：抠出 <content> 里的可读文本（如 ""XX" 撤回了一条消息"）
                mm = re.search(r"<content>([^<]{2,80})</content>", content)
                content = f"[系统] {mm.group(1).strip()}" if mm else "[系统消息]"
        elif sender_username and sender_username == self._self_username:
            nt = "out"
        else:
            nt = "in"

        # 群消息正文带 "wxid_xxx:\n" 前缀，sender 已单独解析，这里剥掉避免重复
        if username.endswith("@chatroom") and content:
            content = _GROUP_PREFIX_RE.sub("", content, count=1)

        media = None
        if mtype == "文件/链接/卡片" and content.startswith("<"):
            text, media = _parse_appmsg(content)
            if text:
                content = text
        elif mtype == "动画表情" and content.startswith("<"):
            text, media = _parse_emoji(content)
            if text:
                content = text
        elif mtype == "图片" and content.startswith("<"):
            _, media = _parse_image(content)
            content = "[图片]"
        elif mtype == "位置" and content.startswith("<"):
            loc = re.search(r'label\s*=\s*"([^"]{2,40})"', content)
            content = f"[位置] {loc.group(1)}" if loc else "[位置]"
        elif mtype in ("视频", "语音", "音视频通话") and content.startswith("<"):
            content = f"[{mtype}]"           # videomsg/voicemsg 等裸 XML，只留占位

        if not content:
            content = f"[{mtype}]" if mtype else "[未知消息]"

        # 发送者显示名：群聊取成员昵称；单聊对方即会话名
        sender = ""
        if nt == "in":
            if sender_username and username.endswith("@chatroom"):
                sender = self._display_of(sender_username)
            elif not username.endswith("@chatroom"):
                sender = chat
        out = {"chat": chat, "type": nt, "sender": sender, "username": username,
               "content": content, "ts": float(m.get("create_time", 0) or time.time()),
               # mtype=原始类型名（图片/语音/…），local_id=媒体下载键；渲染与自动落媒体用
               "mtype": mtype, "local_id": m.get("local_id")}
        # local_id 只在分片内唯一：下载媒体时带上 shard 才能锁定这一行
        if m.get("shard"):
            out["shard"] = m["shard"]
        if media:
            out["media"] = media
        return out
