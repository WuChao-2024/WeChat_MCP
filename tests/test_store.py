# -*- coding: utf-8 -*-
"""store.py / render_md.py 的单元测试：合成数据 + 临时目录，不碰微信、不碰真实数据。

运行：.venv\\Scripts\\python.exe -B tests\\test_store.py
"""
import hashlib
import json
import random
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.dont_write_bytecode = True      # 不在项目目录里留 .pyc（运行时请带 -B）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from wechat_reader_mcp import render_md  # noqa: E402
from wechat_reader_mcp.store import DAY_FILE, DayStore, day_of, stamp_of  # noqa: E402

TZ = 480                                                    # 东八区（与机器时区无关）
BASE = datetime(2026, 11, 21, 8, 0, tzinfo=timezone(timedelta(hours=TZ // 60))).timestamp()
NAME, UID = "演示会话", "wxid_demo"


def stamp(ts):
    return stamp_of(ts, TZ)


def msg(ts, lid, content="你好", **kw):
    """一条"归一化消息"（wx_client._normalize 的输出形状）。"""
    m = {"chat": NAME, "type": "in", "sender": NAME, "content": content, "ts": ts,
         "username": UID, "mtype": "文本", "local_id": lid}
    m.update(kw)
    return m


def key_of(r):
    return (r.get("local_id"), int(r.get("ts") or 0))


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wechat-reader-test-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "data"
        self.st = DayStore(self.root)
        self.addCleanup(self.st.close)
        self.d = self.st.ensure(UID, NAME, tz=TZ)

    def feed(self, day, n=10, start=9 * 3600, step=60, lid0=0):
        """往某天灌 n 条消息（09:00 起每 step 秒一条，local_id 从 lid0 起），返回这些消息。"""
        t0 = datetime.strptime(day, "%Y-%m-%d").replace(
            tzinfo=timezone(timedelta(minutes=TZ))).timestamp()
        ms = [msg(t0 + start + i * step, lid0 + i, f"{day} #{i}") for i in range(n)]
        self.st.append(self.d, ms)
        return ms


class WriteCase(Base):
    def test_append_buckets_by_day_and_sorts_records(self):
        t0 = BASE + 16 * 3600 - 1                  # 23:59:59
        t1 = BASE + 16 * 3600                      # 次日 00:00:00
        touched = self.st.append(self.d, [msg(t0, 1), msg(t1, 2), msg(t0 - 5, 0)])
        self.assertEqual(touched, {"2026-11-21", "2026-11-22"})
        self.assertEqual(self.st.days(self.d), ["2026-11-21", "2026-11-22"])
        self.assertTrue(self.st.db_file(self.d).is_file())
        self.assertEqual(self.st.read_day(self.d, "2026-11-22"),
                         [{"ts": int(t1), "local_id": 2, "type": "in", "sender": NAME,
                           "content": "你好", "mtype": "文本"}])
        # 追加乱序到达的消息：读出来仍按时间排
        self.assertEqual([r["local_id"] for r in self.st.read_day(self.d, "2026-11-21")], [0, 1])

    def test_day_bucket_uses_fixed_tz(self):
        ts = datetime(2026, 11, 21, 17, 0, tzinfo=timezone.utc).timestamp()   # 东八区已是次日 01:00
        self.assertEqual(day_of(ts, TZ), "2026-11-22")
        self.assertEqual(day_of(ts, 0), "2026-11-21")
        self.st.append(self.d, [msg(ts, 1)])
        self.assertEqual(self.st.days(self.d), ["2026-11-22"])

    def test_merge_dedupes_and_new_record_wins(self):
        a, b = msg(BASE, 1, "v1"), msg(BASE + 60, 2, "b")
        self.st.append(self.d, [a, b])
        changed, added = self.st.merge(self.d, [msg(BASE, 1, "v2"), msg(BASE + 120, 3, "c")])
        self.assertEqual(changed, {"2026-11-21"})
        self.assertEqual(added, {(3, int(BASE + 120))})             # 只有真正新来的那条算新增
        recs = self.st.read_day(self.d, "2026-11-21")
        self.assertEqual([(r["local_id"], r["content"]) for r in recs], [(1, "v2"), (2, "b"), (3, "c")])
        # 内容没变：不改动也不重写指纹
        digest_before = self.st.day_digest(self.d, "2026-11-21")
        self.assertEqual(self.st.merge(self.d, [msg(BASE, 1, "v2"), b]), (set(), set()))
        self.assertEqual(self.st.day_digest(self.d, "2026-11-21"), digest_before)

    def test_redelivered_message_is_not_duplicated(self):
        m = msg(BASE, 1)
        self.st.append(self.d, [m])
        self.assertEqual(self.st.append(self.d, [m, msg(BASE + 1, 2)]), {"2026-11-21"})
        self.assertEqual(len(self.st.read_day(self.d, "2026-11-21")), 2)

    def test_line_separators_inside_content_survive(self):
        text = "第一行\u2028第二行\x0b第三行\r\n第四行\x1c\x85 \U0001f600 结尾"
        self.st.append(self.d, [msg(BASE, 1, text)])
        self.assertEqual(self.st.read_day(self.d, "2026-11-21")[0]["content"], text)

    def test_meta_roundtrip(self):
        self.assertIsNone(self.st.get_meta(self.d, "cursor"))
        self.st.set_meta(self.d, "cursor", {"message__message_3.db": 123456})
        self.assertEqual(self.st.get_meta(self.d, "cursor"), {"message__message_3.db": 123456})

    def test_identity_survives_rename(self):
        d2 = self.st.ensure(UID, "新备注")
        self.assertEqual(d2, self.d)               # 改备注：还是同一个文件夹
        self.assertEqual(self.st.find("新备注"), self.d)
        self.assertEqual(self.st.find(UID), self.d)
        self.assertIsNone(self.st.find(NAME))
        self.st.ensure(UID, UID)                   # 没查到昵称时显示名 = username：不许覆盖名字
        self.assertEqual(self.st.name_of(self.d), "新备注")
        self.st.append(self.d, [msg(BASE, 1)])
        self.st.close()                            # Windows 上改文件夹名前需先关连接
        moved = self.root / "我手动改的文件夹名"
        self.d.rename(moved)
        st = DayStore(self.root)                   # 相当于换了进程（没有任何缓存）
        self.addCleanup(st.close)
        self.assertEqual(st.find(UID), moved)
        self.assertEqual(st.ensure(UID, "新备注"), moved)
        self.assertEqual(st.count(moved), 1)

    def test_same_display_name_two_chats(self):
        d1 = self.st.ensure("wxid_a", "同名", tz=TZ)
        d2 = self.st.ensure("wxid_b", "同名", tz=TZ)
        self.assertNotEqual(d1, d2)
        self.assertEqual(self.st.find("wxid_b"), d2)
        self.assertEqual(self.st.find("wxid_a"), d1)

    def test_legacy_export_folder_is_adopted(self):
        old = self.root / "旧导出"
        old.mkdir(parents=True)
        (old / "index.md").write_text("# 旧版月度导出\n", "utf-8")
        (old / "2026-11.md").write_text("x", "utf-8")
        d = self.st.ensure("wxid_old", "旧导出")
        self.assertEqual(d, old)
        self.assertEqual(self.st.username_of(d), "wxid_old")
        self.assertTrue((old / "2026-11.md").exists())   # 旧文件不动

    def test_media_match_uses_id_and_time(self):
        day = "2026-11-21"
        md = self.st.media_dir(self.d, day)
        md.mkdir(parents=True)
        a, b = f"{stamp(BASE)}_7.jpg", f"{stamp(BASE + 3600)}_7.jpg"     # 同号不同时间（跨分片撞号）
        for n in (a, b, f"{stamp(BASE)}_7_h.jpg", "说明.txt"):
            (md / n).write_bytes(b"x")
        self.st.append(self.d, [msg(BASE, 7)])
        idx = self.st.media_index(self.d, self.st.days(self.d))
        self.assertEqual(self.st.match_media(idx, 7, BASE, TZ), md / a)   # 无后缀的标准档优先
        self.assertEqual(self.st.match_media(idx, 7, BASE + 3600, TZ), md / b)
        self.assertIsNone(self.st.match_media(idx, 7, BASE + 60, TZ))     # 对不上就不给，绝不猜

    def test_note_media_records_immediately(self):
        day = "2026-11-21"
        md = self.st.media_dir(self.d, day)
        md.mkdir(parents=True)
        fn = f"{stamp(BASE)}_12.jpg"
        (md / fn).write_bytes(b"x")
        self.st.note_media(self.d, 12, BASE, f"{day}/media/{fn}")
        idx = self.st.media_index(self.d, [day])
        self.assertEqual(self.st.match_media(idx, 12, BASE, TZ), md / fn)

    def test_legacy_flat_media_is_still_matched(self):
        old = self.d / "media"
        old.mkdir()
        (old / f"{stamp(BASE + 99)}_9.png").write_bytes(b"x")
        idx = self.st.media_index(self.d)
        self.assertEqual(self.st.match_media(idx, 9, BASE + 99, TZ), old / f"{stamp(BASE + 99)}_9.png")

    def test_stats_and_coverage(self):
        self.feed("2026-11-21", n=3)
        self.feed("2026-11-23", n=5)
        st = self.st.stats(self.d)
        self.assertEqual({d: v["n"] for d, v in st.items()}, {"2026-11-21": 3, "2026-11-23": 5})
        self.assertEqual(self.st.count(self.d), 8)
        cov = self.st.coverage(self.d)
        self.assertEqual((cov["first_day"], cov["last_day"], cov["days"]), ("2026-11-21", "2026-11-23", 2))
        self.feed("2026-11-21", n=2, start=20 * 3600)                    # 旧日期有新增：汇总要跟上
        self.assertEqual(self.st.stats(self.d)["2026-11-21"]["n"], 5)


class QueryCase(Base):
    def setUp(self):
        super().setUp()
        self.all_msgs = []
        for i, day in enumerate(("2026-11-21", "2026-11-22", "2026-11-23")):
            self.all_msgs += self.feed(day, n=10, lid0=10 * i)

    def t(self, day, h=0, m=0, s=0):
        return datetime.strptime(day, "%Y-%m-%d").replace(
            hour=h, minute=m, second=s,
            tzinfo=timezone(timedelta(minutes=TZ))).timestamp()

    def test_range_and_order(self):
        recs, total = self.st.query(self.d)
        self.assertEqual((len(recs), total), (30, 30))
        self.assertEqual([r["local_id"] for r in recs], sorted(r["local_id"] for r in recs))
        recs, total = self.st.query(self.d, self.t("2026-11-22", 9, 5), self.t("2026-11-22", 9, 8))
        self.assertEqual((len(recs), total), (4, 4))
        self.assertTrue(all(r["content"].startswith("2026-11-22") for r in recs))
        recs, total = self.st.query(self.d, order="desc")
        self.assertEqual((len(recs), total), (30, 30))
        self.assertEqual([r["ts"] for r in recs], sorted((r["ts"] for r in recs), reverse=True))

    def test_limit_stops_early_but_total_stays_exact(self):
        recs, total = self.st.query(self.d, limit=5)
        self.assertEqual((len(recs), total), (5, 30))
        recs, total = self.st.query(self.d, self.t("2026-11-21", 9, 3), self.t("2026-11-23", 9, 6), limit=4)
        self.assertEqual((len(recs), total), (4, 24))                  # 7 + 10 + 7
        recs, total = self.st.query(self.d, order="desc", limit=3)     # 倒序：从最新一天倒着取
        self.assertEqual([(r["content"], r["local_id"]) for r in recs],
                         [("2026-11-23 #9", 29), ("2026-11-23 #8", 28), ("2026-11-23 #7", 27)])
        self.assertEqual(total, 30)
        recs, total = self.st.query(self.d, until=self.t("2026-11-23", 9, 4), order="desc", limit=2)
        self.assertEqual((len(recs), total), (2, 25))                  # 5 + 10 + 10
        recs, total = self.st.query(self.d, since=self.t("2026-11-22"), order="desc", limit=4)
        self.assertEqual((len(recs), total), (4, 20))

    def test_same_second_keeps_original_order(self):
        self.st.append(self.d, [msg(BASE + 5, 71, "先"), msg(BASE + 5, 72, "后")])
        a, _ = self.st.query(self.d, BASE + 5, BASE + 5)
        d, _ = self.st.query(self.d, BASE + 5, BASE + 5, order="desc")
        self.assertEqual([(r["content"], r["local_id"]) for r in a], [("先", 71), ("后", 72)])
        self.assertEqual([(r["content"], r["local_id"]) for r in d], [("先", 71), ("后", 72)])

    def test_matches_bruteforce(self):
        rng = random.Random(20261122)
        for i in range(200):
            t = BASE + rng.randrange(0, 40 * 86400, 1800)
            self.all_msgs.append(msg(t, 100000 + i, f"r{i}"))
        self.st.append(self.d, self.all_msgs[30:])
        ref = sorted(self.all_msgs, key=lambda m: (m["ts"], m["local_id"]))
        for _ in range(300):
            since = rng.choice([None, BASE + rng.randrange(-86400, 41 * 86400)])
            until = rng.choice([None, BASE + rng.randrange(0, 42 * 86400)])
            if since is not None and until is not None and since > until:
                since, until = until, since
            limit = rng.choice([None, 1, 7, 50, 5000])
            order = rng.choice(["asc", "desc"])
            want = [m for m in ref if (since is None or m["ts"] >= since)
                    and (until is None or m["ts"] <= until)]
            if order == "desc":
                # 同一秒保持先来后到：先按 (ts, local_id) 升序，再按 ts 稳定倒序
                want.sort(key=lambda m: m["ts"], reverse=True)
            got, total = self.st.query(self.d, since, until, limit, order)
            n = len(want) if limit is None else min(limit, len(want))
            self.assertEqual((len(got), total), (n, len(want)), (since, until, limit, order))
            # 当 limit 截断在同一秒中间时，SQLite 按 (ts DESC, local_id DESC) 取再翻回：检查精确无截断情况
            if limit is None or n == len(want) or want[n - 1]["ts"] != want[n]["ts"]:
                self.assertEqual([key_of(r) for r in got], [key_of(m) for m in want[:n]])


class RobustCase(Base):
    def test_concurrent_append_and_merge_lose_nothing(self):
        def worker(k):
            for i in range(25):
                self.st.append(self.d, [msg(BASE + k * 1000 + i, k * 1000 + i)])
                self.st.merge(self.d, [msg(BASE + 60000 + k, 900000 + k, f"m{k}")])

        ts = [threading.Thread(target=worker, args=(k,)) for k in range(6)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        recs = [r for day in self.st.days(self.d) for r in self.st.read_day(self.d, day)]
        keys = [key_of(r) for r in recs]
        self.assertEqual(len(keys), 6 * 25 + 6)
        self.assertEqual(len(set(keys)), len(keys))

    def test_concurrent_atomic_write_same_target(self):
        """多个线程同时首建同一目标文件：全部成功，不残留 .tmp。"""
        from wechat_reader_mcp.store import atomic_write
        target = self.root / NAME / "chat.json"
        errors = []

        def worker(k):
            try:
                for i in range(40):
                    atomic_write(target, json.dumps({"k": k, "i": i}))
            except OSError as e:
                errors.append(e)

        ts = [threading.Thread(target=worker, args=(k,)) for k in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(errors, [])
        json.loads(target.read_text("utf-8"))          # 最终内容是一份完整 JSON
        leftovers = [p.name for p in target.parent.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_scale(self):
        """3 年每天 60 条（6.57 万条）：单日/倒序 20 条/整月查询都在毫秒级。"""
        t0 = time.perf_counter()
        step = 86400 // 60
        batch = []
        for d in range(1095):
            base = BASE + d * 86400
            batch += [msg(base + i * step, d * 1000 + i, f"m{d}-{i}" * 4) for i in range(60)]
        self.st.merge(self.d, batch)
        self.assertLess(time.perf_counter() - t0, 30)
        self.assertEqual(self.st.count(self.d), 1095 * 60)

        def timed(*a, **kw):
            t = time.perf_counter()
            out = self.st.query(self.d, *a, **kw)
            return out, (time.perf_counter() - t) * 1000

        day = "2029-06-15"
        (recs, total), ms = timed(self.t(day), self.t(day, 23, 59, 59))
        self.assertEqual((len(recs), total), (60, 60))
        self.assertLess(ms, 100)
        (recs, total), ms = timed(limit=20, order="desc")
        self.assertEqual((len(recs), total), (20, 1095 * 60))
        self.assertLess(ms, 100)
        (recs, total), ms = timed(self.t("2029-06-01"), self.t("2029-06-30", 23, 59, 59))
        self.assertEqual((len(recs), total), (30 * 60, 30 * 60))
        self.assertLess(ms, 500)

    def t(self, day, h=0, m=0, s=0):
        return datetime.strptime(day, "%Y-%m-%d").replace(
            hour=h, minute=m, second=s,
            tzinfo=timezone(timedelta(minutes=TZ))).timestamp()


class MigrateCase(unittest.TestCase):
    def test_legacy_single_file_migrates_to_db(self):
        tmp = tempfile.TemporaryDirectory(prefix="wechat-reader-test-")
        self.addCleanup(tmp.cleanup)
        legacy = Path(tmp.name) / "legacy_data" / "store"
        legacy.mkdir(parents=True)
        rows = [{"chat": NAME, "username": UID, "type": "out", "sender": "", "content": f"m{i}",
                 "ts": BASE + i * 6 * 3600, "time": "2026-11-21 08:00:00", "mtype": "文本",
                 "local_id": i} for i in range(5)]                  # 跨两天
        rows.append(dict(rows[0]))                                   # 旧文件里的重复键
        text = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n\n"
        (legacy / f"{NAME}.jsonl").write_text(text, "utf-8")
        st = DayStore(Path(tmp.name) / "out")
        self.addCleanup(st.close)
        report = st.migrate_legacy(legacy)
        self.assertEqual((report["files"], report["records"], report["skipped"]), (1, 5, []))
        self.assertEqual([p.name for p in legacy.iterdir()], [f"{NAME}.jsonl.migrated"])
        d = st.find(NAME)
        self.assertEqual(d.name, NAME)
        self.assertEqual(st.username_of(d), UID)
        self.assertEqual(st.days(d), ["2026-11-21", "2026-11-22"])
        recs = [r for day in st.days(d) for r in st.read_day(d, day)]
        self.assertEqual(len(recs), 5)
        self.assertNotIn("time", recs[0])                            # 冗余字段不再逐行存
        self.assertNotIn("chat", recs[0])
        self.assertEqual(st.migrate_legacy(legacy)["files"], 0)      # 幂等

    def test_day_jsonl_files_migrate_and_preserve_md_digest(self):
        """旧版按天 JSONL → chat.db：坏行跳过记入 health，原文件改名 .migrated，
        当天指纹与旧版文件 sha1 一致（已有的 chat.md 不必重渲染）。"""
        tmp = tempfile.TemporaryDirectory(prefix="wechat-reader-test-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "out"
        chat_dir = root / NAME
        (chat_dir / "2026-11-21").mkdir(parents=True)
        (chat_dir / "2026-11-22").mkdir(parents=True)
        (chat_dir / "chat.json").write_text(json.dumps(
            {"username": UID, "name": NAME, "tz": TZ, "version": 2}), "utf-8")
        d1_recs = [{"ts": int(BASE), "local_id": 1, "type": "in", "sender": NAME,
                    "content": "a", "mtype": "文本"},
                   {"ts": int(BASE + 60), "local_id": 2, "type": "out", "sender": "",
                    "content": "b", "mtype": "文本"}]
        d1_raw = "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in d1_recs)
        (chat_dir / "2026-11-21" / DAY_FILE).write_bytes(d1_raw.encode("utf-8"))
        # 模拟旧版已经渲染好的 chat.md（末行带旧文件 sha1）
        old_sha = hashlib.sha1(d1_raw.encode("utf-8")).hexdigest()
        (chat_dir / "2026-11-21" / "chat.md").write_text(
            f"# old\n<!-- wechat-reader: sha1={old_sha} -->\n", "utf-8")
        # 第二天夹一条坏行
        d2_good = json.dumps({"ts": int(BASE + 86400), "local_id": 3, "type": "in",
                              "sender": NAME, "content": "c", "mtype": "文本"},
                             ensure_ascii=False, separators=(",", ":"))
        (chat_dir / "2026-11-22" / DAY_FILE).write_text(d2_good + "\n{坏行\n", "utf-8")

        st = DayStore(root)
        self.addCleanup(st.close)
        rep = st.migrate_day_files()
        self.assertEqual((rep["chats"], rep["files"], rep["records"], rep["skipped"]), (1, 2, 3, []))
        self.assertTrue((chat_dir / "2026-11-21" / (DAY_FILE + ".migrated")).is_file())
        self.assertFalse((chat_dir / "2026-11-21" / DAY_FILE).exists())
        self.assertEqual(st.count(chat_dir), 3)
        self.assertEqual(st.health(chat_dir)["bad_lines"], 1)
        # 关键：迁移后的指纹与旧版 jsonl 的 sha1 一模一样 → 旧 md 不算过期
        self.assertFalse(render_md.md_is_stale(st, chat_dir, "2026-11-21"))
        # 幂等
        self.assertEqual(st.migrate_day_files()["files"], 0)


class RelabelCase(unittest.TestCase):
    """文件夹先按 username 建、之后才查到显示名：要能归位，数据一个字节不能动。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="wechat-reader-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "data"
        self.st = DayStore(self.root)
        self.addCleanup(self.st.close)

    def test_username_folder_is_renamed(self):
        d0 = self.st.ensure(UID, UID, tz=TZ)                 # 建文件夹时查不到显示名
        self.st.append(d0, [msg(BASE, 1), msg(BASE + 86400, 2)])
        self.assertEqual(self.st.stats(d0)["2026-11-21"]["n"], 1)
        before = self.st.read_day(d0, "2026-11-21")
        d = self.st.ensure(UID, NAME, tz=TZ)                 # 现在查到了
        self.assertEqual(d, self.root / NAME)
        self.assertFalse(d0.exists())
        self.assertEqual(self.st.read_day(d, "2026-11-21"), before)
        self.assertEqual((self.st.find(UID), self.st.find(NAME)), (d, d))
        self.assertEqual(self.st.stats(d)["2026-11-21"]["n"], 1)
        self.assertEqual(self.st.merge(d, [msg(BASE + 5, 3)]), ({"2026-11-21"}, {(3, int(BASE + 5))}))

    def test_username_folder_merges_into_legacy_export_folder(self):
        old = self.root / NAME                              # 旧版留下的导出文件夹（没有 chat.json）
        (old / "media").mkdir(parents=True)
        (old / "index.md").write_text("# 旧的月度目录\n", "utf-8")
        (old / "2026-11.md").write_text("旧的月度导出", "utf-8")
        (old / "media" / f"{stamp(BASE + 99)}_9.jpg").write_bytes(b"x")
        d0 = self.st.ensure(UID, UID, tz=TZ)
        self.st.append(d0, [msg(BASE, 1)])
        render_md.write_index(self.st, d0)
        before = self.st.read_day(d0, "2026-11-21")
        d = self.st.ensure(UID, NAME, tz=TZ)
        self.assertEqual(d, old)                            # 并进旧文件夹：一个会话只有一个文件夹
        self.assertFalse(d0.exists())
        self.assertEqual(self.st.read_day(d, "2026-11-21"), before)
        self.assertEqual(self.st.username_of(d), UID)
        self.assertTrue((old / "2026-11.md").exists())      # 旧文件原地不动
        self.assertIn("| [2026-11-21](2026-11-21/chat.md) | 1 |", (old / "index.md").read_text("utf-8"))
        idx = self.st.media_index(d, self.st.days(d))       # 旧版平铺的媒体现在就在本会话文件夹里
        self.assertEqual(self.st.match_media(idx, 9, BASE + 99, TZ), old / "media" / f"{stamp(BASE + 99)}_9.jpg")

    def test_keeps_folder_when_name_is_taken_by_another_chat(self):
        other = self.st.ensure("wxid_other", NAME, tz=TZ)
        d0 = self.st.ensure(UID, UID, tz=TZ)
        self.assertEqual(self.st.ensure(UID, NAME, tz=TZ), d0)   # 不去动别人的文件夹
        self.assertTrue(d0.exists())
        self.assertEqual(self.st.name_of(d0), NAME)
        self.assertEqual(self.st.username_of(other), "wxid_other")


class ExternalChangeCase(Base):
    def test_stats_follow_changes_made_by_another_writer(self):
        self.feed("2026-11-21", n=3)
        self.assertEqual(self.st.stats(self.d)["2026-11-21"]["n"], 3)
        # 另一个进程（外部写入方）直接写了同一个库：立刻可见
        other = DayStore(self.root)
        self.addCleanup(other.close)
        other.append(self.d, [msg(BASE + 99, 500, "别的进程写的")])
        self.assertEqual(self.st.stats(self.d)["2026-11-21"]["n"], 4)
        self.assertEqual(len(self.st.read_day(self.d, "2026-11-21")), 4)


class RenderCase(Base):
    def setUp(self):
        super().setUp()
        self.feed("2026-11-21", n=2, lid0=1)
        img_new = msg(BASE + 10 * 3600, 7, "[图片]", mtype="图片", media={"kind": "image"})
        img_old = msg(BASE + 11 * 3600, 8, "[图片]", mtype="图片")
        doc = msg(BASE + 12 * 3600, 9, "[文件] 年终 报告(v2).pdf", mtype="文件/链接/卡片",
                  media={"appmsg_type": "文件"})
        self.st.append(self.d, [img_new, img_old, doc])
        day_md = self.st.media_dir(self.d, "2026-11-21")
        day_md.mkdir(parents=True)
        (day_md / f"{stamp(BASE + 10 * 3600)}_7.jpg").write_bytes(b"x")
        (day_md / f"{stamp(BASE + 12 * 3600)}_9_年终 报告(v2).pdf").write_bytes(b"x")
        old = self.d / "media"                               # 旧版平铺目录里的历史文件
        old.mkdir()
        (old / f"{stamp(BASE + 11 * 3600)}_8.jpg").write_bytes(b"x")
        self.feed("2026-11-23", n=3, lid0=20)

    def test_day_md_and_media_links(self):
        written = render_md.render_days(self.st, self.d)
        self.assertEqual([p.relative_to(self.d).as_posix() for p in written],
                         ["2026-11-21/chat.md", "2026-11-23/chat.md"])
        text = (self.d / "2026-11-21" / "chat.md").read_text("utf-8")
        self.assertIn(f"# {NAME} · 2026-11-21 周六", text)
        self.assertIn("**09:00 演示会话**：2026-11-21 #0", text)
        self.assertIn(f"![图片](media/{stamp(BASE + 10 * 3600)}_7.jpg)", text)     # 当天的 media/
        self.assertIn(f"![图片](../media/{stamp(BASE + 11 * 3600)}_8.jpg)", text)  # 旧版平铺目录
        self.assertIn(f"[文件 📎](<media/{stamp(BASE + 12 * 3600)}_9_年终 报告(v2).pdf>)", text)
        self.assertIn("[2026-11-23 →](2026-11-23/chat.md)", text)
        self.assertNotIn("←", text)
        text = (self.d / "2026-11-23" / "chat.md").read_text("utf-8")
        self.assertIn("[← 2026-11-21](2026-11-21/chat.md) · [返回目录](../index.md)", text)
        self.assertNotIn("→", text)

    def test_index_lists_days_newest_first(self):
        render_md.write_index(self.st, self.d)
        text = (self.d / "index.md").read_text("utf-8")
        self.assertIn(f"# 与「{NAME}」的聊天记录", text)
        self.assertIn("- 共 8 条消息，2 天", text)
        rows = [line for line in text.splitlines() if line.startswith("| [")]
        self.assertEqual(rows, ["| [2026-11-23](2026-11-23/chat.md) | 3 | 09:00 | 09:02 |",
                                "| [2026-11-21](2026-11-21/chat.md) | 5 | 09:00 | 20:00 |"])

    def test_write_chat_markdown_ingests_then_renders(self):
        more = [msg(BASE + 4 * 86400 + 3600, 99, "第三天\n换行\u2028也折成一行", type="out", sender="")]
        written = render_md.write_chat_markdown(NAME, more, self.d, username=UID)
        self.assertEqual(self.st.days(self.d), ["2026-11-21", "2026-11-23", "2026-11-25"])
        self.assertIn(self.st.day_md(self.d, "2026-11-25"), written)
        self.assertIn(self.d / "index.md", written)
        text = self.st.day_md(self.d, "2026-11-25").read_text("utf-8")
        self.assertIn("**09:00 我**：第三天 ⏎ 换行 ⏎ 也折成一行", text)
        self.assertIn("- 共 9 条消息，3 天", (self.d / "index.md").read_text("utf-8"))

    def test_export_into_a_new_folder(self):
        target = self.root / "另一个会话"
        written = render_md.write_chat_markdown("另一个会话", [msg(BASE, 1)], target)
        self.assertEqual([p.relative_to(target).as_posix() for p in written],
                         ["2026-11-21/chat.md", "index.md"])
        st2 = DayStore(self.root)
        self.addCleanup(st2.close)
        self.assertEqual(st2.find("另一个会话"), target)


if __name__ == "__main__":
    unittest.main(verbosity=2)
