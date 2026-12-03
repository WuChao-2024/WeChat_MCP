# -*- coding: utf-8 -*-
"""wx_snapshot.py 和 wx_client.WxReader 的单元测试：纯合成 SQLCipher 加密库 + WAL，
不碰微信进程、不碰真实数据库、不碰真实密钥。

运行：.venv\\Scripts\\python.exe -B tests\\test_snapshot.py
"""
import hashlib
import json
import os
import shutil
import sqlite3
import struct
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from wechat_reader_mcp import wx_snapshot as S  # noqa: E402
from wechat_reader_mcp.wx_client import WxReader  # noqa: E402

PAGE, RESERVE, FRAME = S.PAGE, S.RESERVE, S.FRAME
KEY = bytes(range(32))                      # 合成 32 字节密钥
USER = "wxid_synth_user"
TABLE = "Msg_" + hashlib.md5(USER.encode()).hexdigest()


def _make_plain_db(path):
    """建一份带 80 字节页尾预留（SQLCipher-4 布局）的明文 SQLite 库（含 Name2Id + Msg 表）。"""
    c = sqlite3.connect(path, isolation_level=None)
    c.execute("PRAGMA page_size=4096")
    # 建库前设 reserved bytes：Python stdlib SQLite 无直接 PRAGMA，用手工改页 1 字节 20 再 VACUUM
    c.execute("CREATE TABLE Name2Id (user_name TEXT)")
    c.execute("INSERT INTO Name2Id(rowid, user_name) VALUES(1, 'wxid_self'), (2, ?)", (USER,))
    c.execute(f"CREATE TABLE [{TABLE}] ("
              "local_id INTEGER PRIMARY KEY, local_type INTEGER, real_sender_id INTEGER, "
              "create_time INTEGER, message_content TEXT, compress_content BLOB, "
              "server_id INTEGER, sort_seq INTEGER)")
    c.execute(f"CREATE INDEX idx_seq ON [{TABLE}](sort_seq)")
    c.close()
    # 写入 reserved=80 到 SQLite 头第 20 字节，再 VACUUM 让全部页面按可用 4016 字节重排
    raw = bytearray(Path(path).read_bytes())
    raw[20] = RESERVE
    Path(path).write_bytes(raw)
    c = sqlite3.connect(path, isolation_level=None)
    c.execute("VACUUM")
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA wal_autocheckpoint=0")
    return c


class _EncryptedPair:
    """一对同步的明文库 x.db（SQLite 真相）和加密库 e.db（模拟微信写盘）。"""

    def __init__(self, workdir, name="shard.db", key=KEY):
        self.dir = Path(workdir)
        self.x = str(self.dir / ("plain_" + name))
        self.e = str(self.dir / name)
        self.key = key
        self.salt = os.urandom(16)
        self.mk = S.mac_key_of(key, self.salt)
        self.conn = _make_plain_db(self.x)
        self._x_main = None
        self.seq = 0
        self.export()

    def close(self):
        self.conn.close()

    def insert(self, n, tag="m", sender=2):
        self.conn.execute("BEGIN")
        for _ in range(n):
            self.seq += 1
            self.conn.execute(
                f"INSERT INTO [{TABLE}](local_id, local_type, real_sender_id, create_time, "
                "message_content, compress_content, server_id, sort_seq) VALUES(?,?,?,?,?,?,?,?)",
                (self.seq, 1, sender, 1796200000 + self.seq, f"{tag}-{self.seq}", None,
                 self.seq, 1796200000000 + self.seq))
        self.conn.execute("COMMIT")

    def export(self):
        """把 x.db（含 -wal）按 SQLCipher-4 逐页加密到 e.db（含 -wal）。"""
        st = os.stat(self.x)
        cur = [st.st_mtime_ns, st.st_size]
        if cur != self._x_main:
            main = Path(self.x).read_bytes()
            with open(self.e, "wb") as f:
                for i in range(len(main) // PAGE):
                    plain = main[i * PAGE:(i + 1) * PAGE]
                    if i == 0:
                        plain = self.salt + plain[16:]
                    f.write(S.encrypt_page(self.key, self.mk, plain, i + 1))
            os.utime(self.e, ns=(st.st_atime_ns, st.st_mtime_ns))
            self._x_main = cur
        walp = self.x + "-wal"
        out = self.e + "-wal"
        if os.path.exists(walp) and os.path.getsize(walp) >= 32:
            raw = Path(walp).read_bytes()
            n = (len(raw) - 32) // FRAME
            with open(out, "wb") as f:
                f.write(raw[:32])
                for i in range(n):
                    fr = raw[32 + i * FRAME: 32 + (i + 1) * FRAME]
                    pgno = struct.unpack(">I", fr[:4])[0]
                    plain = fr[24:]
                    if pgno == 1:
                        plain = self.salt + plain[16:]
                    f.write(fr[:24] + S.encrypt_page(self.key, self.mk, plain, pgno))
        elif os.path.exists(out):
            os.remove(out)

    def truth_rows(self):
        return self.conn.execute(f"SELECT local_id, message_content, sort_seq FROM [{TABLE}] ORDER BY local_id").fetchall()


class SnapshotCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wechat-snap-test-")
        self.w = Path(self._tmp.name)
        self.pair = _EncryptedPair(self.w)
        self.snap = S.ShardSnapshot(self.pair.e, KEY, str(self.w / "snap"), label="shard.db")

    def tearDown(self):
        self.snap.close()
        self.pair.close()
        self._tmp.cleanup()

    def snap_rows(self):
        with self.snap.read() as c:
            return c.execute(f"SELECT local_id, message_content, sort_seq FROM [{TABLE}] ORDER BY local_id").fetchall()

    def test_lifecycle_commits_uncommitted_torn_corrupt_checkpoints(self):
        # 初始建快照 + 无变化快速路径
        self.assertEqual(self.snap_rows(), self.pair.truth_rows())
        self.assertEqual(self.snap.stats["full"], 1)
        gen0 = self.snap.generation
        self.assertEqual(self.snap_rows(), self.pair.truth_rows())
        self.assertEqual(self.snap.generation, gen0)

        # WAL 首次出现 → 安全全量重建，之后连续提交走增量
        self.pair.insert(3, "a")
        self.pair.export()
        self.assertEqual(self.snap_rows(), self.pair.truth_rows())
        self.assertEqual(self.snap.stats["full"], 2)

        self.pair.insert(2, "b")
        self.pair.insert(2, "c")
        self.pair.export()
        self.assertEqual(self.snap_rows(), self.pair.truth_rows())
        self.assertEqual(self.snap.stats["incremental"], 1)

        # UPDATE + DELETE 也走增量
        self.pair.conn.execute(f"UPDATE [{TABLE}] SET message_content='edited' WHERE local_id=1")
        self.pair.conn.execute(f"DELETE FROM [{TABLE}] WHERE local_id=2")
        self.pair.export()
        self.assertEqual(self.snap_rows(), self.pair.truth_rows())
        self.assertEqual(self.snap.stats["incremental"], 2)

        # 大批提交（80 次小事务）
        for _ in range(80):
            self.pair.insert(1, "bulk")
        self.pair.export()
        self.assertEqual(self.snap_rows(), self.pair.truth_rows())
        self.assertEqual(self.snap.stats["incremental"], 3)

        # 未提交尾巴 + 撕裂尾巴都忽略
        wal_path = self.pair.e + "-wal"
        wal = Path(wal_path).read_bytes()
        n = (len(wal) - 32) // FRAME
        cm = bytearray(wal[32 + (n - 1) * FRAME: 32 + n * FRAME])
        uncommitted = bytearray(wal[32 + (n - 2) * FRAME: 32 + (n - 1) * FRAME])
        uncommitted[4:8] = b"\0\0\0\0"
        with open(wal_path, "ab") as f:
            f.write(uncommitted)
        self.assertEqual(self.snap_rows(), self.pair.truth_rows())
        good_sz = os.path.getsize(wal_path)
        with open(wal_path, "ab") as f:
            f.write(os.urandom(1500))
        self.assertEqual(self.snap_rows(), self.pair.truth_rows())
        self.assertEqual(self.snap.stats["incremental"], 3)

        # 随后提交帧落地：应用这一批
        os.truncate(wal_path, good_sz)
        with open(wal_path, "ab") as f:
            f.write(cm)
        self.assertEqual(self.snap_rows(), self.pair.truth_rows())
        self.assertEqual(self.snap.stats["incremental"], 4)

        # 清理手工拼接帧：检查点回到干净状态
        self.pair.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.pair.export()
        self.assertEqual(self.snap_rows(), self.pair.truth_rows())

        # 未应用的已提交帧被破坏 → 拒绝，抛 CorruptFrame（绝不静默返回错误数据）
        self.pair.insert(2, "z")
        self.pair.export()
        applied = json.loads(Path(self.snap.state_path).read_text("utf-8"))["applied"]
        pos = 32 + applied * FRAME + 24 + 100
        orig = Path(wal_path).read_bytes()[pos]
        with open(wal_path, "r+b") as f:
            f.seek(pos)
            f.write(bytes([orig ^ 0xFF]))
        with self.assertRaises(S.CorruptFrame):
            self.snap.ensure()
        with open(wal_path, "r+b") as f:
            f.seek(pos)
            f.write(bytes([orig]))
        self.assertEqual(self.snap_rows(), self.pair.truth_rows())

        # WAL 文件头损坏 → 抛 WalUnreadable（绝不悄悄退回只读旧主库）
        hdr0 = Path(wal_path).read_bytes()[:1]
        with open(wal_path, "r+b") as f:
            f.seek(0)
            f.write(b"\xc4")
        with self.assertRaises(S.WalUnreadable):
            self.snap.ensure()
        with open(wal_path, "r+b") as f:
            f.seek(0)
            f.write(hdr0)
        self.assertEqual(self.snap_rows(), self.pair.truth_rows())

        # FULL 检查点保留 WAL，接着 WAL 换 salt 重起 → 全量重建，再下一笔走增量
        self.pair.conn.execute("PRAGMA wal_checkpoint(FULL)")
        self.pair.export()
        self.assertEqual(self.snap_rows(), self.pair.truth_rows())
        self.pair.insert(2, "after_full")
        self.pair.export()
        self.assertEqual(self.snap_rows(), self.pair.truth_rows())
        inc_before = self.snap.stats["incremental"]
        self.pair.insert(2, "inc_again")
        self.pair.export()
        self.assertEqual(self.snap_rows(), self.pair.truth_rows())
        self.assertEqual(self.snap.stats["incremental"], inc_before + 1)

    def test_concurrent_readers_while_incremental_updates_arrive(self):
        self.pair.insert(5, "init")
        self.pair.export()
        self.assertEqual(len(self.snap_rows()), 5)
        errors = []

        def reader():
            try:
                for _ in range(30):
                    with self.snap.read() as c:
                        c.execute(f"SELECT COUNT(*) FROM [{TABLE}]").fetchone()
            except Exception as e:
                errors.append(e)

        ts = [threading.Thread(target=reader) for _ in range(4)]
        for t in ts:
            t.start()
        for i in range(5):
            self.pair.insert(1, f"live{i}")
            self.pair.export()
            self.snap.ensure()
        for t in ts:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(self.snap_rows()), 10)


class _FakeWeChatDB:
    """WxReader 需要的最小 WeChatDB 替身。"""

    def __init__(self, pairs):
        self._pairs = pairs                      # rel -> _EncryptedPair
        self._keys = {rel: p.key for rel, p in pairs.items()}
        self.fallback_calls = []

    def _message_dbs(self):
        return sorted(self._pairs)

    def _db_path(self, rel):
        return self._pairs[rel].e

    @staticmethod
    def _msg_row_to_dict(row, maps):
        shard = row["shard"]
        sid = row["real_sender_id"]
        return {"local_id": row["local_id"], "type": "文本", "content": row["message_content"],
                "create_time": row["create_time"], "sort_seq": row["sort_seq"], "shard": shard,
                "sender_username": maps.get(shard, {}).get(sid, "")}

    def get_messages(self, user, limit=50):
        self.fallback_calls.append(("get_messages", user, limit))
        return [{"local_id": 999, "type": "文本", "content": "fallback",
                 "create_time": 1796200000, "sort_seq": 1, "shard": "fb"}]

    def get_new_messages(self, user, since_seq=0, limit=5000):
        self.fallback_calls.append(("get_new_messages", user, since_seq))
        return [{"local_id": 998, "type": "文本", "content": "fallback-new",
                 "create_time": 1796200001, "sort_seq": since_seq + 1, "shard": "fb"}]


class ReaderCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wechat-reader-wx-")
        w = Path(self._tmp.name)
        self.p0 = _EncryptedPair(w, "message_0.db")
        self.p1 = _EncryptedPair(w, "message_1.db")
        self.p0.insert(3, "s0")
        self.p0.export()
        self.p1.seq = 100
        self.p1.insert(3, "s1")
        self.p1.export()
        self.db = _FakeWeChatDB({os.path.join("message", "message_0.db"): self.p0,
                                 os.path.join("message", "message_1.db"): self.p1})
        self.warnings = []
        self.reader = WxReader(self.db, w / "snaps", log=self.warnings.append)

    def tearDown(self):
        self.reader.close()
        self.p0.close()
        self.p1.close()
        self._tmp.cleanup()

    def test_latest_after_since_and_max_seq_across_shards(self):
        got = self.reader.latest(USER, 4)
        self.assertEqual([r["local_id"] for r in got], [103, 102, 101, 3])
        self.assertEqual(got[0]["sender_username"], USER)

        cur = self.reader.max_seq(USER)
        self.assertEqual(len(cur), 2)
        self.assertEqual(self.reader.after(USER, cur), [])

        # 最新分片新增 2 条：after 只拿这 2 条；since 带 tail=2 拿到这 2 条 + 旧的 2 条去重
        self.p1.insert(2, "new")
        self.p1.export()
        added = self.reader.after(USER, cur)
        self.assertEqual([r["local_id"] for r in added], [104, 105])
        merged = self.reader.since(USER, cur, tail=3)
        self.assertEqual([r["local_id"] for r in merged], [103, 104, 105])
        self.assertEqual(self.db.fallback_calls, [])

    def test_falls_back_to_library_when_snapshot_fails(self):
        # 故意拿走密钥触发 SnapshotError → 必须退回底层库而不是直接炸
        self.db._keys.clear()
        self.reader.close()
        got = self.reader.latest(USER, 10)
        self.assertEqual(got[0]["content"], "fallback")
        self.assertEqual(len(self.db.fallback_calls), 1)
        self.assertTrue(self.warnings)


if __name__ == "__main__":
    unittest.main(verbosity=2)
