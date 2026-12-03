# -*- coding: utf-8 -*-
"""本地消息存储——所有落盘的唯一出入口。不依赖微信，可在临时目录里单测。

目录结构（查询存储与可读导出并存）：

    <root>/<会话文件夹>/
        chat.json            身份锚点：username / 当前显示名 / 时区偏移
        chat.db              该会话全部消息（SQLite：messages / days / media / meta 四张表）
        index.md             导航：每天一行（render_md 写）
        YYYY-MM-DD/
            chat.md          当天可读版（render_md 写，由 chat.db 生成）
            media/           当天媒体本体

为什么用 SQLite（标准库，无额外依赖）
- 增删改查走主键 (ts, local_id)：实测比按天 JSONL 读快 4~80 倍、写快 10~20 倍，磁盘省约 1/4
- 一个会话一个文件：新进程第一次查询不必逐个打开几百个日期文件
- 事务：一次更新要么全进来要么全不进，崩溃不会留下半行

设计要点
- 身份靠 chat.json 里的 username 而不是文件夹名：改备注/昵称、手动改文件夹名都不丢数据
- 消息键 (ts, local_id)：local_id 跨分片会重复，再带上秒级时间
- days 表是每天的汇总（条数 / 首末时间 / 内容指纹）：区间总数、导航、md 是否过期都只看它
- media 表记着已落位的媒体文件；目录有变化时按目录重对一遍，给出去的路径一定真实存在
- 旧版按天 JSONL 在首次用到时自动并入 chat.db，文件改名 .migrated 保留（不删）
"""
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

META_FILE = "chat.json"
INDEX_FILE = "index.md"
DAY_FILE = "messages.jsonl"      # 旧版的按天文件：只读（迁移用），不再写
DAY_MD = "chat.md"
DB_FILE = "chat.db"
MEDIA_DIR = "media"
META_VERSION = 3                 # 3：消息进了 chat.db

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    ts       INTEGER NOT NULL,
    local_id INTEGER NOT NULL,
    type     TEXT NOT NULL,
    sender   TEXT NOT NULL DEFAULT '',
    content  TEXT,
    mtype    TEXT,
    media    TEXT,
    PRIMARY KEY (ts, local_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS days (
    day    TEXT PRIMARY KEY,
    n      INTEGER NOT NULL,
    first  INTEGER NOT NULL,
    last   INTEGER NOT NULL,
    digest TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS media (
    local_id INTEGER NOT NULL,
    stamp    TEXT NOT NULL,          -- 媒体文件名里的时间戳 YYYYMMDD_HHMMSS
    rel      TEXT NOT NULL,          -- 相对会话文件夹的路径：YYYY-MM-DD/media/x.jpg 或 media/x.jpg
    PRIMARY KEY (local_id, stamp, rel)
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""
COLS = "ts, local_id, type, sender, content, mtype, media"

_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MEDIA_RE = re.compile(r"^(\d{8}_\d{6})_(\d+)")
_UNSAFE_FS = re.compile(r'[\\/:*?"<>|\r\n]+')
_LOCK_FILE = ".store.lock"
_DAY_SECS = 86400


# ---------------- 时间 / 文件名 ----------------

def safe_filename(name):
    """会话名 → 可作文件名的安全串。"""
    return _UNSAFE_FS.sub("_", (name or "").strip()).strip(" .") or "chat"


def tz_minutes_default():
    """本机当前时区偏移（分钟，东为正）。"""
    off = -time.altzone if (time.daylight and time.localtime().tm_isdst) else -time.timezone
    return int(off // 60)


def fmt_ts(ts, off=None, fmt="%Y-%m-%d %H:%M:%S"):
    """unix 秒 → 本地可读时间；off 给了就按该偏移（会话的固定时区）。"""
    try:
        off = tz_minutes_default() if off is None else int(off)
        return datetime.fromtimestamp(float(ts or 0),
                                      timezone(timedelta(minutes=off))).strftime(fmt)
    except (OverflowError, OSError, ValueError):
        return ""


def day_of(ts, off):
    """unix 秒 → 日期目录名（按 off 偏移切天）。"""
    return fmt_ts(ts, off, "%Y-%m-%d") or "1970-01-01"


def stamp_of(ts, off):
    """unix 秒 → 媒体文件名里的时间戳 YYYYMMDD_HHMMSS（与切天同一时区）。"""
    return fmt_ts(ts, off, "%Y%m%d_%H%M%S") or "19700101_000000"


def _day_bounds(day, off):
    """某日期 00:00:00 ~ 23:59:59 的 unix 秒。"""
    try:
        start = int(datetime.strptime(day, "%Y-%m-%d").replace(
            tzinfo=timezone(timedelta(minutes=int(off)))).timestamp())
    except ValueError:
        return 0, _DAY_SECS - 1
    return start, start + _DAY_SECS - 1


# ---------------- 记录 ----------------

def _ts(r):
    try:
        return float(r.get("ts") or 0)
    except (TypeError, ValueError):
        return 0.0


def _lid(r):
    try:
        return int(r.get("local_id"))
    except (TypeError, ValueError):
        return None


def key_of(r):
    """一条消息在存储里的键：local_id 跨分片会重复，再带上秒级时间。"""
    return (_lid(r), int(_ts(r)))


def rec_of(m):
    """归一化消息 / 旧版存储记录 → 存储记录：只留这条消息自己的字段（会话身份在 chat.json）。"""
    t = _ts(m)
    rec = {"ts": int(t) if t.is_integer() else t, "type": m.get("type"),
           "sender": m.get("sender") or "", "content": m.get("content"),
           "mtype": m.get("mtype"), "local_id": _lid(m)}
    if m.get("media"):
        rec["media"] = m["media"]
    return rec


def _dumps(r):
    return json.dumps(r, ensure_ascii=False, separators=(",", ":"))


def _values(r):
    """存储记录 → 一行参数。ts 统一成整数秒（键的一部分，不能一个是 5 另一个是 5.0）。"""
    return (int(_ts(r)), _lid(r), r.get("type") or "", r.get("sender") or "", r.get("content"),
            r.get("mtype"), _dumps(r["media"]) if r.get("media") else None)


def _record(row):
    r = {"ts": row[0], "local_id": row[1], "type": row[2], "sender": row[3],
         "content": row[4], "mtype": row[5]}
    if row[6]:
        try:
            r["media"] = json.loads(row[6])
        except ValueError:
            pass
    return r


def _parse_jsonl(text):
    """只按 \\n 分行：消息正文里可能含 U+2028、\\x0b 这类"分行符"，
    用 splitlines 会把一条消息劈成两条坏行。坏行跳过并计数。"""
    recs, bad = [], 0
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if isinstance(r, dict):
            recs.append(r)
        else:
            bad += 1
    return recs, bad


# ---------------- 原子写 / 跨进程锁 ----------------

def _replace(tmp, p):
    """原子替换；目标恰被别的线程/杀毒软件占着时稍等重试。"""
    for i in range(50):
        try:
            os.replace(tmp, p)
            return
        except PermissionError:
            if i == 49:
                raise
            time.sleep(0.02)


_tmp_seq = [0]
_tmp_guard = threading.Lock()


def _tmp_name(path):
    """每次写入用不同的临时文件名：两个线程/进程同时创建同一目标时
    （如对账媒体任务与全量回填同时首建一个新会话），不会在 Windows 上
    因抢占同一个 .tmp 句柄而 PermissionError。后缀仍是 .tmp，盘点照旧忽略。"""
    with _tmp_guard:
        _tmp_seq[0] += 1
        seq = _tmp_seq[0]
    return path.with_name("%s.%d-%d-%d.tmp" % (path.name, os.getpid(),
                                               threading.get_ident(), seq))


def atomic_write(path, text):
    """先写临时文件再原子替换：读的一方永远看不到写了一半的文件。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _tmp_name(path)
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        _replace(tmp, path)
    finally:
        # 崩溃/替换失败时清掉自己的临时文件，不留给盘点当垃圾
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def file_digest(path):
    """文件内容的 sha1（十六进制）；文件不存在返回 None。"""
    try:
        return hashlib.sha1(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def _lock_byte(f):
    f.seek(0)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_byte(f):
    f.seek(0)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)


@contextmanager
def _proc_lock(path, timeout=10.0):
    """跨进程 advisory 锁：锁住锁文件的首字节，进程退出时由系统自动释放（不会死锁）。
    常驻服务与外部写入方可能同时改同一个文件，光有进程内锁不够。"""
    try:
        f = open(path, "a+b")
    except OSError:
        yield                       # 连锁文件都建不了（只读盘等）：退化为进程内锁
        return
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                _lock_byte(f)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"被其他进程占用：{path}")
                time.sleep(0.05)
        try:
            yield
        finally:
            try:
                _unlock_byte(f)
            except OSError:
                pass
    finally:
        f.close()


class DayStore:
    """一个数据根目录下的全部会话（<root>/<会话>/）。线程安全；同一会话的 SQL 串行执行。"""

    def __init__(self, root):
        self.root = Path(root)
        self._guard = threading.Lock()
        self._relabel_lock = threading.Lock()   # 会话文件夹改名（归位）一次只做一个
        self._locks = {}            # 会话文件夹 -> 进程内锁（读写都走它）
        self._meta_cache = {}       # chat.json 路径 -> (mtime_ns, size, meta)
        self._conns = {}            # 会话文件夹 -> sqlite3 连接
        self._media_seen = {}       # 媒体目录 -> 上次与 media 表对齐时的 (mtime_ns, size)
        self._bad = {}              # 会话文件夹 -> 迁移时跳过的坏行数
        self._migrating = 0         # 正在迁移：_conn 不再自动触发迁移（防递归）

    def close(self):
        """关掉全部数据库连接（测试收尾、退出前用）。"""
        with self._guard:
            conns, self._conns = list(self._conns.values()), {}
        for c in conns:
            try:
                c.close()
            except sqlite3.Error:
                pass

    # ---------------- 路径 ----------------

    def db_file(self, chat_dir):
        return Path(chat_dir) / DB_FILE

    def day_md(self, chat_dir, day):
        return Path(chat_dir) / day / DAY_MD

    def media_dir(self, chat_dir, day=None):
        """媒体目录：给了日期就是当天的；不给就是旧版平铺的那个（历史文件原地保留）。"""
        p = Path(chat_dir)
        return p / MEDIA_DIR if day is None else p / day / MEDIA_DIR

    @staticmethod
    def _day_dirs(chat_dir):
        try:
            return sorted((Path(chat_dir) / n) for n in os.listdir(chat_dir) if _DAY_RE.match(n))
        except OSError:
            return []

    # ---------------- 身份（chat.json） ----------------

    def _read_meta(self, chat_dir):
        p = Path(chat_dir) / META_FILE
        try:
            st = p.stat()
            c = self._meta_cache.get(str(p))
            if c and c[0] == st.st_mtime_ns and c[1] == st.st_size:
                return c[2]
            meta = json.loads(p.read_text("utf-8"))
            if not isinstance(meta, dict):
                meta = {}
        except (OSError, ValueError):
            return {}
        meta.setdefault("tz", tz_minutes_default())
        with self._guard:
            self._meta_cache[str(p)] = (st.st_mtime_ns, st.st_size, meta)
        return meta

    def _write_meta(self, chat_dir, meta):
        p = Path(chat_dir) / META_FILE
        atomic_write(p, json.dumps(meta, ensure_ascii=False, indent=2))
        st = p.stat()
        with self._guard:
            self._meta_cache[str(p)] = (st.st_mtime_ns, st.st_size, meta)

    def chats(self):
        """已登记的会话 [(chat_dir, meta)]，按文件夹名排序。"""
        out = []
        try:
            names = sorted(e.name for e in os.scandir(self.root) if e.is_dir())
        except OSError:
            return out
        for n in names:
            d = self.root / n
            meta = self._read_meta(d)
            if meta:
                out.append((d, meta))
        return out

    def find(self, key):
        """显示名 / username → 会话文件夹；找不到返回 None。
        以 chat.json 为准（所以改昵称、手动改文件夹名都还能找到）；旧版只有文件夹、
        没有 chat.json 的，按文件夹名认。已登记的会话不再按文件夹名找：否则改完昵称后，
        旧名字会被认成原来那个会话，而它可能已经是另一个人的名字。"""
        key = (key or "").strip()
        if not key:
            return None
        for d, meta in self.chats():
            if key == meta.get("username") or key == meta.get("name"):
                return d
        d = self.root / safe_filename(key)
        if d.is_dir() and not (d / META_FILE).exists():
            return d
        return None

    def ensure(self, username, display, tz=None):
        """取（必要时创建）某个会话的文件夹，保证 chat.json 存在。
        username 已知时以它为准：显示名变了只更新 chat.json 里的 name，文件夹不动。"""
        username = (username or "").strip()
        display = (display or "").strip() or username or "chat"
        d = self.find(username) if username else None
        if d is not None:
            meta = self._read_meta(d)
            if display != username and meta.get("name") != display:
                unnamed = (meta.get("name") == username and d.name == safe_filename(username))
                meta["name"] = display
                if unnamed:
                    return self._relabel(d, meta, display)   # 建文件夹时还不知道显示名
                self._write_meta(d, meta)
            return d
        d = self.root / safe_filename(display)
        owner = self._read_meta(d).get("username") if d.is_dir() else ""
        if owner and owner != d.name and owner != username:
            # 同名的另一个会话：不能混进别人的文件夹
            tag = hashlib.sha1((username or display).encode("utf-8")).hexdigest()[:6]
            d = self.root / f"{d.name}~{tag}"
        d.mkdir(parents=True, exist_ok=True)
        meta = self._read_meta(d)
        meta.setdefault("created", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        meta.setdefault("tz", tz_minutes_default() if tz is None else int(tz))
        if username:
            meta["username"] = username
            meta["name"] = display
        else:
            meta.setdefault("username", "")
            meta.setdefault("name", display)
        meta["version"] = META_VERSION
        self._write_meta(d, meta)
        return d

    def _forget(self, old_dir):
        """文件夹搬家了：旧路径上的连接和缓存全部作废。"""
        with self._guard:
            c = self._conns.pop(str(old_dir), None)
            self._locks.pop(str(old_dir), None)
            for k in [k for k in self._media_seen if k.startswith(str(old_dir))]:
                self._media_seen.pop(k, None)
        if c is not None:
            try:
                c.close()
            except sqlite3.Error:
                pass

    def _relabel(self, d, meta, display):
        """这个会话的文件夹当初是按 username 建的（那时查不到显示名），现在查到了：
        改成可读的名字。同名文件夹已经存在、且是没有 chat.json 的旧版导出文件夹时，
        把数据并进去——旧文件原地不动，重名的只有 index.md（派生物，本来就会重写）。
        同名的是另一个已登记的会话时保持现状，不冒险。"""
        target = self.root / safe_filename(display)
        with self._relabel_lock:                    # 两个线程同时发现"该改名"：只让一个动手
            if not d.exists():                      # 别的线程已经搬完了
                return self.find(meta.get("username")) or target
            if target == d:
                pass
            elif not target.exists():
                self._forget(d)                     # 改名前关连接：开着连接的文件夹改不了名
                d.rename(target)
            elif not (target / META_FILE).exists():
                self._forget(d)
                for item in list(d.iterdir()):      # chat.json 最后搬：它是"归属"的凭据
                    if item.name not in (META_FILE, _LOCK_FILE):
                        os.replace(item, target / item.name)
                os.replace(d / META_FILE, target / META_FILE)
                try:
                    if (d / _LOCK_FILE).exists():
                        (d / _LOCK_FILE).unlink()
                except OSError:
                    pass
                try:
                    d.rmdir()
                except OSError:
                    pass
            else:
                self._write_meta(d, meta)
                return d
            with self._guard:
                self._meta_cache.pop(str(Path(d) / META_FILE), None)
            self._write_meta(target, meta)
            return target

    def name_of(self, chat_dir):
        return self._read_meta(chat_dir).get("name") or Path(chat_dir).name

    def username_of(self, chat_dir):
        return self._read_meta(chat_dir).get("username") or ""

    def tz_of(self, chat_dir):
        """会话的固定时区偏移（分钟）：切天、把时间戳转成可读文本都用它，不受本机时区变动影响。"""
        return int(self._read_meta(chat_dir).get("tz") or tz_minutes_default())

    def day_of(self, chat_dir, ts):
        return day_of(ts, self.tz_of(chat_dir))

    # ---------------- 连接 / 锁 ----------------

    @contextmanager
    def _sql(self, chat_dir, write=False):
        """在该会话的锁里执行 SQL；write=True 时是一个事务（出错回滚）。"""
        with self._guard:
            lock = self._locks.setdefault(str(chat_dir), threading.RLock())
        with lock:
            self._check_owner(chat_dir)
            c = self._conn(chat_dir)
            if not write:
                yield c
                return
            c.execute("BEGIN IMMEDIATE")
            try:
                yield c
            except BaseException:
                c.execute("ROLLBACK")
                raise
            c.execute("COMMIT")

    def _conn(self, chat_dir):
        k = str(chat_dir)
        c = self._conns.get(k)
        if c is None:
            p = self.db_file(chat_dir)
            fresh = not p.exists()
            c = sqlite3.connect(p, timeout=30.0, check_same_thread=False, isolation_level=None)
            c.execute("PRAGMA journal_mode=WAL")        # 追加写日志：提交不必每次 fsync，读写互不挡
            c.execute("PRAGMA synchronous=NORMAL")
            c.executescript(SCHEMA)
            self._conns[k] = c
            if fresh and not self._migrating:          # 还没有库：旧版的按天文件这时候并进来
                self.migrate_day_files(chat_dir)
        return c

    @staticmethod
    def _check_owner(chat_dir):
        """动数据之前确认这个文件夹还归本会话所有（chat.json 在）：
        文件夹刚被归位改名时，拿着旧路径来写的要被拦住，而不是写进一个孤儿文件夹。"""
        if not (Path(chat_dir) / META_FILE).is_file():
            raise LookupError(f"会话文件夹已变动：{chat_dir}")

    # ---------------- 日期 ----------------

    def days(self, chat_dir):
        """有消息的日期（升序）。"""
        with self._sql(chat_dir) as c:
            return [r[0] for r in c.execute("SELECT day FROM days ORDER BY day")]

    def refresh(self, chat_dir):
        """兼容旧接口：统计始终是实时查的，不需要刷新。"""

    def stats(self, chat_dir):
        """{日期: {"n","first","last","bytes"}}。"""
        with self._sql(chat_dir) as c:
            rows = c.execute("SELECT day, n, first, last FROM days").fetchall()
        return {day: {"n": n, "first": f, "last": l, "bytes": 0} for day, n, f, l in rows if n}

    def count(self, chat_dir):
        """会话的消息总数（只看汇总表）。"""
        with self._sql(chat_dir) as c:
            return c.execute("SELECT COALESCE(SUM(n), 0) FROM days").fetchone()[0]

    def coverage(self, chat_dir):
        """存储覆盖范围：首末日期、天数、首末消息时间。只看汇总表。"""
        with self._sql(chat_dir) as c:
            row = c.execute("SELECT MIN(day), MAX(day), COUNT(*), MIN(first), MAX(last) "
                            "FROM days").fetchone()
        return {"first_day": row[0], "last_day": row[1], "days": row[2],
                "oldest": row[3], "newest": row[4]}

    def health(self, chat_dir):
        """坏行情况：只有旧版文件迁移时才可能跳过坏行，这里报的是那个数。"""
        n = self._bad.get(str(chat_dir), 0)
        return {"bad_lines": n, "files": ["(legacy)"] if n else []}

    def _day_rows(self, c, day, off):
        lo, hi = _day_bounds(day, off)
        return c.execute("SELECT %s FROM messages WHERE ts BETWEEN ? AND ? ORDER BY ts, local_id"
                         % COLS, (lo, hi)).fetchall()

    def read_day(self, chat_dir, day):
        """某天的记录（时间升序；同一秒按 local_id）。"""
        with self._sql(chat_dir) as c:
            return [_record(r) for r in self._day_rows(c, day, self.tz_of(chat_dir))]

    def load_day(self, chat_dir, day):
        """某天的记录 + 内容指纹（写进 md 末行，md_is_stale 靠它判断这份 md 是不是旧的）。
        指纹与旧版按天文件的 sha1 同算法：迁移后已有的 md 不必重渲染。"""
        off = self.tz_of(chat_dir)
        with self._sql(chat_dir) as c:
            rows = self._day_rows(c, day, off)
            d = c.execute("SELECT digest FROM days WHERE day=?", (day,)).fetchone()
        if not d:
            return [], ""
        return [_record(r) for r in rows], d[0]

    def day_digest(self, chat_dir, day):
        with self._sql(chat_dir) as c:
            d = c.execute("SELECT digest FROM days WHERE day=?", (day,)).fetchone()
        return d[0] if d else ""

    def _refresh_days(self, c, touched, off):
        """重算这几天的汇总。指纹 = 这一天全部记录（时间升序）逐行序列化后的 sha1。"""
        for day in sorted(touched):
            rows = self._day_rows(c, day, off)
            if rows:
                digest = hashlib.sha1("".join(_dumps(_record(r)) + "\n" for r in rows)
                                      .encode("utf-8")).hexdigest()
                c.execute("INSERT INTO days(day,n,first,last,digest) VALUES(?,?,?,?,?) "
                          "ON CONFLICT(day) DO UPDATE SET n=excluded.n, first=excluded.first, "
                          "last=excluded.last, digest=excluded.digest",
                          (day, len(rows), rows[0][0], rows[-1][0], digest))
            else:
                c.execute("DELETE FROM days WHERE day=?", (day,))

    # ---------------- 写入 ----------------

    def append(self, chat_dir, recs):
        """新消息并入存储（同键已存在就跳过）→ 有改动的日期集合。
        同一条消息被重复投递（重启后游标回退）也不会写重。"""
        off, touched = self.tz_of(chat_dir), set()
        vals = [v for v in (_values(rec_of(m)) for m in recs) if v[1] is not None]
        if not vals:
            return touched
        with self._sql(chat_dir, write=True) as c:
            for r in sorted(vals, key=lambda v: (v[0], v[1])):
                before = c.total_changes
                c.execute("INSERT OR IGNORE INTO messages(%s) VALUES(?,?,?,?,?,?,?)" % COLS, r)
                if c.total_changes != before:
                    touched.add(day_of(r[0], off))
            if touched:
                self._refresh_days(c, touched, off)
        return touched

    def merge(self, chat_dir, recs):
        """把一批记录并入存储（同键以新记录为准：微信库是真源）→ (改动过的日期, 新增的键)。
        内容没变的记录一个字节都不写。"""
        off, changed, added = self.tz_of(chat_dir), set(), set()
        # 批内同键去重（后者胜）
        dedup = {}
        for m in recs:
            v = _values(rec_of(m))
            if v[1] is not None:
                dedup[(v[0], v[1])] = v
        if not dedup:
            return changed, added
        rows = [dedup[k] for k in sorted(dedup)]
        with self._sql(chat_dir, write=True) as c:
            empty = c.execute("SELECT 1 FROM messages LIMIT 1").fetchone() is None
            upsert = []
            for r in rows:
                if empty:                              # 空库整批导入：直接写入
                    added.add((r[1], r[0]))
                    upsert.append(r)
                    continue
                old = c.execute("SELECT type, sender, content, mtype, media FROM messages "
                                "WHERE ts=? AND local_id=?", r[:2]).fetchone()
                if old is None:
                    added.add((r[1], r[0]))
                elif tuple(old) == r[2:]:
                    continue                           # 内容没变
                upsert.append(r)
            if upsert:
                c.executemany("INSERT OR REPLACE INTO messages(%s) VALUES(?,?,?,?,?,?,?)" % COLS, upsert)
                changed = {day_of(r[0], off) for r in upsert}
                self._refresh_days(c, changed, off)
        return changed, added

    # ---------------- 读写状态（同步游标等） ----------------

    def get_meta(self, chat_dir, key, default=None):
        with self._sql(chat_dir) as c:
            row = c.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row[0])
        except ValueError:
            return default

    def set_meta(self, chat_dir, key, value):
        with self._sql(chat_dir, write=True) as c:
            c.execute("INSERT INTO meta(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                      (key, json.dumps(value, ensure_ascii=False)))

    # ---------------- 查询 ----------------

    def query(self, chat_dir, since=None, until=None, limit=None, order="asc"):
        """区间查询 → (记录, 区间内总条数)。按主键范围取行，取够 limit 就停。
        order=desc 时同一秒内仍按先来后到（与升序一致）。"""
        where, params = [], []
        if since is not None:
            where.append("ts >= ?")
            params.append(since)
        if until is not None:
            where.append("ts <= ?")
            params.append(until)
        w = (" WHERE " + " AND ".join(where)) if where else ""
        desc = order == "desc"
        with self._sql(chat_dir) as c:
            order_sql = "DESC" if desc else "ASC"
            if limit is None:
                rows = c.execute("SELECT %s FROM messages%s ORDER BY ts %s, local_id %s" % (
                    COLS, w, order_sql, order_sql), params).fetchall()
                total = len(rows)
            else:
                if where:
                    total = c.execute("SELECT COUNT(*) FROM messages" + w, params).fetchone()[0]
                else:
                    total = c.execute("SELECT COALESCE(SUM(n), 0) FROM days").fetchone()[0]
                rows = c.execute("SELECT %s FROM messages%s ORDER BY ts %s, local_id %s LIMIT ?" % (
                    COLS, w, order_sql, order_sql), params + [limit]).fetchall()
            if desc:                 # 倒序取回来的同一秒内是 local_id 倒序：翻回来，保持先来后到
                out, run = [], []
                for r in rows:
                    if run and run[-1][0] != r[0]:
                        out += sorted(run, key=lambda x: x[1])
                        run = []
                    run.append(r)
                out += sorted(run, key=lambda x: x[1])
                rows = out
        return [_record(r) for r in rows], total

    # ---------------- 媒体匹配 ----------------

    def note_media(self, chat_dir, local_id, ts, rel):
        """一个媒体文件落位了，记进 media 表（rel：相对会话文件夹的路径）。"""
        with self._sql(chat_dir, write=True) as c:
            c.execute("INSERT OR IGNORE INTO media(local_id, stamp, rel) VALUES(?,?,?)",
                      (int(local_id), stamp_of(ts, self.tz_of(chat_dir)),
                       str(rel).replace("\\", "/")))

    def _sync_media(self, chat_dir, day=None):
        """某一天的 media/（或旧版平铺的 media/）若有增删，按目录实况重对 media 表。
        目录没动过直接返回；目录不存在且表里也没有它的记录时，一个字节都不写。"""
        d = self.media_dir(chat_dir, day)
        prefix = (day + "/" if day else "") + MEDIA_DIR + "/"
        st = None
        try:
            st = os.stat(d)
        except OSError:
            pass                                    # 目录不存在：表里这一天的记录（若有）作废
        key = str(d)
        if st is not None and self._media_seen.get(key) == (st.st_mtime_ns, st.st_size):
            return
        names = []
        if st is not None:
            try:
                names = os.listdir(d)
            except OSError:
                names = []
        rows = [(int(m.group(2)), m.group(1), prefix + n)
                for n in names for m in [_MEDIA_RE.match(n)] if m]
        with self._sql(chat_dir) as c:
            stale = c.execute("SELECT 1 FROM media WHERE substr(rel, 1, ?) = ? LIMIT 1",
                              (len(prefix), prefix)).fetchone() is not None
        if stale or rows:
            with self._sql(chat_dir, write=True) as c:
                c.execute("DELETE FROM media WHERE substr(rel, 1, ?) = ?", (len(prefix), prefix))
                c.executemany("INSERT OR IGNORE INTO media(local_id, stamp, rel) VALUES(?,?,?)", rows)
        with self._guard:
            if st is not None:
                self._media_seen[key] = (st.st_mtime_ns, st.st_size)
            else:
                self._media_seen.pop(key, None)

    def media_index(self, chat_dir, days=None):
        """{(local_id, 时间戳串): 文件路径}。
        旧版平铺的 <会话>/media/ 始终并入（历史文件原地保留）；days 给了就再加这些天的
        media/（同一条消息两处都有时以当天的为准）。同一消息多档时取无后缀的标准档。"""
        chat_dir = Path(chat_dir)
        with self._sql(chat_dir):                    # 先接上连接（首次会顺带迁移）
            pass
        for day in list(days or []):
            self._sync_media(chat_dir, day)
        self._sync_media(chat_dir)                   # 旧版平铺目录
        idx, plain = {}, {}
        with self._sql(chat_dir) as c:
            rows = c.execute("SELECT local_id, rel FROM media ORDER BY rel").fetchall()
        for local_id, rel in rows:
            name = rel.rsplit("/", 1)[-1]
            m = _MEDIA_RE.match(name)
            if not m:
                continue
            k = (int(local_id), m.group(1))
            is_plain = not name[m.end():].rpartition(".")[0]
            if k in idx and (not is_plain or plain[k]):
                continue                             # 同一消息多档：无后缀的标准档优先
            idx[k] = chat_dir / rel
            plain[k] = is_plain
        return idx

    @staticmethod
    def match_media(index, local_id, ts, off):
        """按 (local_id, 时间戳) 精确取媒体文件；对不上就返回 None，绝不猜。"""
        if local_id is None:
            return None
        return index.get((int(local_id), stamp_of(ts, off)))

    # ---------------- 迁移 ----------------

    def migrate_day_files(self, only=None):
        """旧版的按天 JSONL（<会话>/<日期>/messages.jsonl）并入 chat.db。
        每个会话一个事务；核对"文件里的每个键都已经在库里"之后，才把文件改名为 .migrated（不删）。
        only 给了只处理这一个会话文件夹。"""
        report = {"chats": 0, "files": 0, "records": 0, "skipped": []}
        chats = [(Path(only), {})] if only else self.chats()
        self._migrating += 1
        try:
            for d, _meta in chats:
                files = [p for day in self._day_dirs(d) for p in [day / DAY_FILE] if p.is_file()]
                if not files:
                    continue
                try:
                    raws, bad = [], 0
                    for p in files:
                        recs, b = _parse_jsonl(p.read_text("utf-8", "ignore"))
                        bad += b
                        raws += [r for r in recs if r.get("ts")]
                    want = {key_of(r) for r in raws if _lid(r) is not None}
                    if bad:
                        self._bad[str(d)] = bad
                    self.merge(d, raws)
                    have = set()
                    if want:
                        lo, hi = min(w[1] for w in want), max(w[1] for w in want)
                        with self._sql(d) as c:
                            have = {(r[0], r[1]) for r in c.execute(
                                "SELECT local_id, ts FROM messages WHERE ts BETWEEN ? AND ?", (lo, hi))}
                    if not want <= have:
                        report["skipped"].append({"dir": str(d), "reason": "并入后条数不足"})
                        continue
                    for p in files:                  # 都在了：文件改名保留（不删）
                        if p.exists():
                            os.replace(p, p.with_name(p.name + ".migrated"))
                    report["chats"] += 1
                    report["files"] += len(files)
                    report["records"] += len(want)
                except Exception as e:
                    report["skipped"].append({"dir": str(d), "reason": str(e)[:120]})
        finally:
            self._migrating -= 1
        return report

    def migrate_legacy(self, legacy_dir):
        """旧版单文件存储（<legacy_dir>/<会话>.jsonl）→ 本存储。
        逐文件处理：并入并核对条数后，才把旧文件改名 .migrated；任何一步失败都不动它。"""
        report = {"files": 0, "records": 0, "chats": [], "skipped": []}
        legacy_dir = Path(legacy_dir)
        if not legacy_dir.is_dir():
            return report
        for p in sorted(legacy_dir.glob("*.jsonl")):
            try:
                raw, _bad = _parse_jsonl(p.read_text("utf-8", "ignore"))
                raw = [r for r in raw if r.get("ts")]
                username = next((r.get("username") for r in raw if r.get("username")), "")
                recs = [rec_of(r) for r in raw]
                if not recs:
                    os.replace(p, p.with_name(p.name + ".migrated"))
                    continue
                chat_dir = self.ensure(username, raw[0].get("chat") or p.stem)
                self.merge(chat_dir, recs)
                n_keys = len({key_of(r) for r in recs})
                if self.count(chat_dir) < n_keys:
                    report["skipped"].append({"file": p.name, "reason": "并入后条数不足"})
                    continue
                os.replace(p, p.with_name(p.name + ".migrated"))
                report["files"] += 1
                report["records"] += n_keys
                report["chats"].append({"dir": str(chat_dir), "days": sorted(
                    {day_of(r["ts"], self.tz_of(chat_dir)) for r in recs})})
            except Exception as e:
                report["skipped"].append({"file": p.name, "reason": str(e)[:120]})
        return report
