# -*- coding: utf-8 -*-
"""微信消息库分片的解密快照——读微信消息时唯一要碰加密文件的地方（wx_client.WxReader 用）。

微信 4.x 的消息库是 SQLCipher 加密文件 + WAL。底层库每次打开都是"主库或 WAL 动过就整库
重新解密 + 两次全库校验 + 整份复制"，一次 0.1~0.8 秒；而按需更新的特点是：每次来取数据时
WAL 几乎总是动过。这里自己维护一份解密副本，只做最少的工作：

    主库文件变了（微信做了检查点）   → 整库重建：解密主库 + 并入已提交的 WAL 帧 + 一次 quick_check
    WAL 换了盐值（被重置）            → 整库重建（稳妥起见）
    盐值没变、多了已提交的帧          → 只把这些帧解密后写进副本（每帧先验 HMAC）
    没有新东西                        → 直接把连接交出去（约 0.3 ms）

设计要点
- 不靠文件 mtime 判断 WAL：每次从"上次应用到的位置"开始解析帧头，遇到第一帧不属于当前代就停
- 只应用"最后一个提交帧"之前的帧：没提交的尾部、写到一半的帧一律不碰
- 每一帧先做页 HMAC 校验（SQLCipher 4：HMAC-SHA512，密钥由库密钥派生），不过就整体重建
- WAL 头读不出来（正在重写/损坏）时报错，不悄悄退回"只读主库"——那会少了最近的消息
- 上次应用的最后一帧留了指纹：那个位置之前的内容若变过，整体重建
- 本模块搞不定的情况一律抛 SnapshotError，由调用方退回底层库自己的读法
"""
import hashlib
import hmac
import json
import os
import sqlite3
import struct
import threading
import time
from collections import Counter

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

try:
    from .store import _proc_lock
except ImportError:                                   # 脚本方式运行
    from wechat_reader_mcp.store import _proc_lock

PAGE = 4096                 # 微信消息库的页大小
RESERVE = 80                # 每页尾部保留区：IV(16) + HMAC-SHA512(64)
FRAME = PAGE + 24           # WAL 帧：24 字节帧头 + 一页
WAL_HDR = 32                # WAL 文件头
_MAGIC = (0x377F0682, 0x377F0683)        # 标准 SQLite WAL 魔数（小端/大端校验和）


class SnapshotError(Exception):
    """快照做不下去了：调用方应退回底层库的读法。"""


class CorruptFrame(SnapshotError):
    """一个已提交的 WAL 帧没通过页 HMAC。"""


class WalUnreadable(SnapshotError):
    """WAL 文件存在且非空，但文件头读不出来（正在重写或已损坏）。"""


class TornMain(SnapshotError):
    """主库连续多次校验失败：微信正在往里写（检查点），稍后再试。"""


# ---------------- 页面的加解密与校验 ----------------

def _aes(key, iv, data, decrypt=True):
    c = Cipher(algorithms.AES(key), modes.CBC(iv))
    op = c.decryptor() if decrypt else c.encryptor()
    return op.update(data) + op.finalize()


def decrypt_page(key, page, pgno):
    """SQLCipher 4 页解密（与 wechatauto.db._decrypt_page 逐字节一致）。
    IV 在页尾保留区的前 16 字节；第 1 页的前 16 字节是明文（库盐值），不加密。"""
    iv = page[PAGE - RESERVE: PAGE - RESERVE + 16]
    if pgno == 1:
        enc = page[16: PAGE - RESERVE]
        if len(key) == 48:                            # "明文头"模式：key(32) + 盐(16)
            return page[:16] + _aes(key[:32], iv, enc) + b"\x00" * RESERVE
        return b"SQLite format 3\x00" + _aes(key, iv, enc) + b"\x00" * RESERVE
    return _aes(key[:32] if len(key) == 48 else key, iv, page[: PAGE - RESERVE]) + b"\x00" * RESERVE


def mac_key_of(key, salt):
    """页 HMAC 的密钥：PBKDF2-HMAC-SHA512(库密钥, 盐值 ^ 0x3a, 2 轮)。"""
    enc = key[:32] if len(key) == 48 else key
    return hashlib.pbkdf2_hmac("sha512", enc, bytes(b ^ 0x3A for b in salt), 2, dklen=32)


def _hmac_data(page, pgno):
    return page[16: PAGE - RESERVE + 16] if pgno == 1 else page[: PAGE - RESERVE + 16]


def page_hmac_ok(mac_key, page, pgno):
    """页尾的 HMAC 对不对（一页≈9µs）。对不上说明这一页没写完整或被改过。"""
    hm = hmac.new(mac_key, _hmac_data(page, pgno), hashlib.sha512)
    hm.update(struct.pack("<I", pgno))
    return hm.digest() == page[PAGE - 64:]


def encrypt_page(key, mac_key, plain, pgno, iv=None):
    """decrypt_page 的逆运算。微信读库用不到；测试用它造出以假乱真的加密库。"""
    iv = iv or os.urandom(16)
    head, data = (plain[:16], plain[16: PAGE - RESERVE]) if pgno == 1 else (b"", plain[: PAGE - RESERVE])
    enc = _aes(key[:32] if len(key) == 48 else key, iv, data, decrypt=False)
    page = head + enc + iv + b"\x00" * (RESERVE - 16)
    hm = hmac.new(mac_key, _hmac_data(page, pgno), hashlib.sha512)
    hm.update(struct.pack("<I", pgno))
    return page[: PAGE - 64] + hm.digest()


# ---------------- WAL 解析 ----------------

def read_wal_header(path):
    """WAL 文头 → {'salt','ckpt','size'}；文件不存在 / 为空 / 头不合法返回 None。"""
    try:
        with open(path, "rb") as f:
            head = f.read(WAL_HDR)
        size = os.path.getsize(path)
    except OSError:
        return None
    if len(head) < WAL_HDR:
        return None
    magic, _ver, psz, ckpt = struct.unpack(">4I", head[:16])
    if magic not in _MAGIC or psz != PAGE:
        return None
    return {"salt": head[16:24], "ckpt": ckpt, "size": size}


def read_frames(path, first, chunk=64):
    """当前这一代 WAL 里、下标从 first 起的帧。
    返回 (frames, last_commit_plus_1)：frames[k] = (页号, 提交帧的库大小或 0, 页在文件里的偏移)；
    第二项是"最后一个提交帧的下标 + 1"——只有它之前的帧才算数。
    当前代的帧是文件的一个前缀：遇到第一帧盐值不同（上一代的残留）或帧头不完整就停。"""
    hdr = read_wal_header(path)
    if hdr is None:
        return [], 0
    salt, n = hdr["salt"], (hdr["size"] - WAL_HDR) // FRAME
    frames, last_commit, i = [], -1, first
    if n <= first:
        return frames, 0
    with open(path, "rb") as f:
        f.seek(WAL_HDR + first * FRAME)
        while i < n:
            raw = f.read(min(chunk, n - i) * FRAME)
            got = len(raw) // FRAME
            if not got:
                break
            stop = False
            for j in range(got):
                off = j * FRAME
                h = raw[off: off + 24]
                if h[8:16] != salt:
                    stop = True
                    break
                pgno, commit = struct.unpack(">2I", h[:8])
                if pgno == 0:
                    stop = True
                    break
                frames.append((pgno, commit, WAL_HDR + (i + j) * FRAME + 24))
                if commit:
                    last_commit = i + j
            i += got
            if stop:
                break
    return frames, last_commit + 1


def frame_digest(plain_page):
    """一帧解密后的页的指纹（与页里随机的 IV 无关：同一页内容重新加密，指纹不变）。"""
    return hashlib.sha256(plain_page).hexdigest()[:24]


def _last_frame(path, idx, key):
    """下标 idx 那一帧的 (页号, 页指纹)；这一帧已经不在了返回 None。"""
    hdr = read_wal_header(path)
    if hdr is None or idx >= (hdr["size"] - WAL_HDR) // FRAME:
        return None
    with open(path, "rb") as f:
        f.seek(WAL_HDR + idx * FRAME)
        h, page = f.read(24), f.read(PAGE)
    if len(h) < 24 or h[8:16] != hdr["salt"] or len(page) < PAGE:
        return None
    pgno = struct.unpack(">I", h[:4])[0]
    return pgno, frame_digest(decrypt_page(key, page, pgno))


def _apply_pages(f, w, frames, key, mac_key, size_pages):
    """把 frames 解密后写进快照文件 f，返回 (写完后的库大小/页数, 最后一帧的页指纹)。"""
    truncate, digest = 0, ""
    for pgno, commit, off in frames:
        w.seek(off)
        page = w.read(PAGE)
        if len(page) < PAGE or not page_hmac_ok(mac_key, page, pgno):
            raise CorruptFrame(pgno)
        if pgno > size_pages:                         # 库长出了新页
            f.truncate(pgno * PAGE)
            size_pages = pgno
        plain = decrypt_page(key, page, pgno)
        f.seek((pgno - 1) * PAGE)
        f.write(plain)
        digest = frame_digest(plain)
        if commit:
            truncate = commit
    if truncate and truncate < size_pages:            # 提交帧记着提交后的库大小：多出来的尾巴截掉
        f.truncate(truncate * PAGE)
        size_pages = truncate
    return size_pages, digest


def _atomic_json(path, obj):
    tmp = "%s.%d-%d.tmp" % (path, os.getpid(), threading.get_ident())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


class ShardSnapshot:
    """一个分片库（message/message_N.db + -wal）的解密副本。线程安全：读与写互斥，
    跨进程写互斥（锁文件）。用法：`with snap.read() as conn: conn.execute(...)`。"""

    def __init__(self, src, key, workdir, label=None, text_factory=None):
        self.src, self.key = os.fspath(src), key
        self.text_factory = text_factory
        with open(self.src, "rb") as f:
            head = f.read(PAGE)
        self.mac_key = mac_key_of(key, key[32:48] if len(key) == 48 else head[:16])
        os.makedirs(workdir, exist_ok=True)
        base = os.path.join(workdir, label or os.path.basename(self.src))
        self.dst, self.state_path, self.wal = base, base + ".state", self.src + "-wal"
        self.lock_path = base + ".lock"
        self._lock = threading.RLock()
        self._ro = None                # 只读连接（全在 _lock 里用，改文件前关掉）
        self.generation = 0            # 每次写入（增量/重建）+1：调用方据此丢弃派生缓存
        self.stats = Counter()

    # ---------------- 对外 ----------------

    class _Reading:
        def __init__(self, snap):
            self.snap = snap

        def __enter__(self):
            s = self.snap
            s._lock.acquire()
            try:
                s.ensure()
                return s._conn()
            except Exception:
                s._lock.release()
                raise

        def __exit__(self, *exc):
            self.snap._lock.release()

    def read(self):
        """`with snap.read() as conn:`——期间快照是最新的，且不会被本进程别的线程改动。"""
        return self._Reading(self)

    def ensure(self):
        """把副本更新到最新（不返回连接；拿连接请用 read()）。"""
        with self._lock:
            try:
                st = os.stat(self.src)
                main = [st.st_mtime, st.st_size]
                s = self._state()
                if s is None or not os.path.exists(self.dst) or s.get("main") != main:
                    return self._full_build(main)
                hdr = self._readable_header()
                if hdr is None:                        # 没有 WAL（或 0 字节）：主库是完整的
                    return self._full_build(main) if s["applied"] else None
                if hdr["salt"].hex() != s["salt"]:
                    return self._full_build(main)
                if s["applied"] and _last_frame(self.wal, s["applied"] - 1, self.key) != tuple(s.get("last", ())):
                    return self._full_build(main)      # 已应用的位置上内容变过：不信任这个位置
                try:
                    return self._apply(s)
                except CorruptFrame:
                    return self._full_build(main)
            except (SnapshotError, OSError, sqlite3.Error, ValueError) as e:
                self.close()
                if isinstance(e, SnapshotError):
                    raise
                raise SnapshotError(f"快照更新失败 {os.path.basename(self.src)}: {e}") from e

    def close(self):
        """关掉本进程在这个快照上的只读连接。"""
        with self._lock:
            c, self._ro = self._ro, None
            if c is not None:
                try:
                    c.close()
                except sqlite3.Error:
                    pass

    # ---------------- 内部 ----------------

    def _state(self):
        try:
            with open(self.state_path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def _conn(self):
        if self._ro is None:
            c = sqlite3.connect("file:%s?mode=ro" % self.dst.replace("\\", "/"),
                                uri=True, check_same_thread=False)
            c.execute("PRAGMA query_only=1")
            if self.text_factory is not None:
                c.text_factory = self.text_factory
            self._ro = c
        return self._ro

    def _wal_nonempty(self):
        try:
            return os.path.getsize(self.wal) > 0
        except OSError:
            return False

    def _readable_header(self):
        """WAL 头；正在被重写时稍等再试，几次都读不出来就报错（绝不悄悄用旧的主库）。"""
        hdr, tries = read_wal_header(self.wal), 0
        while hdr is None and self._wal_nonempty():
            tries += 1
            if tries >= 4:
                raise WalUnreadable(f"WAL 文件头读不出来：{self.wal}")
            time.sleep(0.05)
            hdr = read_wal_header(self.wal)
        return hdr

    def _save(self, main, salt, applied, last):
        _atomic_json(self.state_path, {"main": main, "salt": salt, "applied": applied, "last": list(last or ())})

    def _apply(self, s):
        """只应用新增的已提交帧。"""
        frames, n_commit = read_frames(self.wal, s["applied"])
        done = s["applied"]
        if n_commit <= done:
            return None                              # 只有没提交的尾巴或上一代的残留
        self.close()                                 # 要就地改文件：连接全关，之后重开
        with _proc_lock(self.lock_path, timeout=10.0):
            # 拿到锁之后别的进程可能已经应用过了：按磁盘上的最新状态重新对一次
            s = self._state() or s
            frames, n_commit = read_frames(self.wal, s["applied"])
            done = s["applied"]
            if n_commit <= done:
                return None
            with open(self.wal, "rb") as w, open(self.dst, "r+b") as f:
                size_pages = os.fstat(f.fileno()).st_size // PAGE
                _apply_pages(f, w, frames[:n_commit - done], self.key, self.mac_key, size_pages)
                f.flush()
                os.fsync(f.fileno())
            last = _last_frame(self.wal, n_commit - 1, self.key)
        self._save(s["main"], s["salt"], n_commit, last)
        self.generation += 1
        self.stats["incremental"] += 1
        self.stats["frames"] += n_commit - done
        return None

    def _full_build(self, main):
        """整库重建：解密主库 → 并入当前代全部已提交帧 → quick_check → 原子替换。
        主库被微信检查点改写到一半时 quick_check 会失败：重读几次（每次都是新的快照）。"""
        self.close()
        tmp = "%s.%d-%d.tmp" % (self.dst, os.getpid(), threading.get_ident())
        n, last = 0, None
        with _proc_lock(self.lock_path, timeout=10.0):
            try:
                if read_wal_header(self.wal) is None and self._wal_nonempty():
                    raise WalUnreadable(f"WAL 文件头读不出来：{self.wal}")
                for attempt in range(1, 5):
                    with open(self.src, "rb") as fin:
                        raw = fin.read()
                    if len(raw) < PAGE:
                        raise SnapshotError(f"主库读不完整：{self.src}")
                    with open(tmp, "wb") as fout:
                        for pgno in range(1, len(raw) // PAGE + 1):
                            fout.write(decrypt_page(self.key, raw[(pgno - 1) * PAGE: pgno * PAGE], pgno))
                    del raw
                    frames, n = read_frames(self.wal, 0)
                    with open(tmp, "r+b") as f:
                        if frames[:n]:
                            with open(self.wal, "rb") as w:
                                _apply_pages(f, w, frames[:n], self.key, self.mac_key,
                                             os.fstat(f.fileno()).st_size // PAGE)
                    c = sqlite3.connect("file:%s?mode=ro" % tmp.replace("\\", "/"), uri=True)
                    try:
                        ok = [r[0] for r in c.execute("PRAGMA quick_check")] == ["ok"]
                    except sqlite3.Error:
                        ok = False
                    finally:
                        c.close()
                    if ok:
                        break
                    if attempt == 4:
                        raise TornMain(f"主库连续校验失败（微信正在检查点）：{self.src}")
                    time.sleep(0.35)
                st = os.stat(self.src)               # 读的过程中主库又变了：这一份可能不新，但一定自洽
                os.replace(tmp, self.dst)
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
            hdr = read_wal_header(self.wal)
            self._save([st.st_mtime, st.st_size], hdr["salt"].hex() if hdr else "", n,
                       _last_frame(self.wal, n - 1, self.key) if n else None)
        self.generation += 1
        self.stats["full"] += 1
        return None
