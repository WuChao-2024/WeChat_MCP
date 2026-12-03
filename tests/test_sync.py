# -*- coding: utf-8 -*-
"""server.py 的按需更新 / 同步渲染 / 迁移逻辑 与 web_api.py 的 REST 接线。

用替身微信客户端 + 临时目录 + 临时配置：不连微信、不读真实配置、不碰真实数据。

运行：.venv\\Scripts\\python.exe -B tests\\test_sync.py
"""
import atexit
import asyncio
import io
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_CFG_TMP = tempfile.TemporaryDirectory(prefix="wechat-reader-test-")
atexit.register(_CFG_TMP.cleanup)
os.environ["WECHAT_READER_CONFIG"] = str(Path(_CFG_TMP.name) / "config.json")   # 须在导入 server 之前

from starlette.applications import Starlette  # noqa: E402
from wechat_reader_mcp import server, web_api  # noqa: E402
from wechat_reader_mcp.render_md import md_is_stale  # noqa: E402
from wechat_reader_mcp.store import DAY_FILE, DayStore, fmt_ts, stamp_of  # noqa: E402
from wechat_reader_mcp.wx_client import WxClient  # noqa: E402

BASE = datetime(2026, 11, 21, 8, 0, tzinfo=timezone(timedelta(hours=8))).timestamp()
NAME, UID, SHARD = "演示会话", "wxid_demo", "message__message_2.db"


def msg(ts, lid, content="你好", **kw):
    m = {"chat": NAME, "type": "in", "sender": NAME, "content": content, "ts": ts,
         "username": UID, "mtype": "文本", "local_id": lid, "shard": SHARD,
         "sort_seq": int(ts * 1000) + int(lid)}
    m.update(kw)
    return m


class FakeDb:
    """名字解析要用的最小数据库。默认联系人表里查不到昵称（和真库对"只有备注"的联系人
    一样），显示名只能靠 search_contact 的备注绑上。"""

    fail = False
    nick = False

    def get_sessions(self, limit=100):
        if self.fail:
            raise RuntimeError("database is locked")
        return [{"username": UID, "unread": 0, "summary": "", "last_time": 0}]

    def get_nickname(self, user):
        if self.fail:
            raise RuntimeError("database is locked")
        return NAME if (self.nick and user == UID) else user

    def search_contact(self, keyword):
        if self.fail:
            raise RuntimeError("database is locked")
        return [{"username": UID, "nick_name": "", "remark": NAME}] if keyword == NAME else []

    def group_name_to_id(self, name):
        return None


class FakeWx(WxClient):
    """微信客户端替身：名字解析（_resolve / _display_of / _bind）用真实现，数据库换成 FakeDb，
    并记录 read_since 调用参数以校验增量游标路径。"""

    def __init__(self):
        super().__init__()
        self._db = FakeDb()
        self._listened = [UID]
        self.queue, self.rows, self.downloaded, self.read_calls = [], [], [], []

    def connect(self):
        return True

    def add_listen(self, name):
        pass

    def remove_listen(self, name):
        pass

    def poll_listen(self):
        out, self.queue = self.queue, []
        return out

    def read_history_username(self, username, limit=50):
        return list(self.rows[-limit:])

    def read_since(self, username, cursor, limit=50000, tail=200):
        self.read_calls.append({"user": username, "cursor": dict(cursor) if cursor is not None else None,
                                "limit": limit, "tail": tail})
        if cursor is None:
            picked = list(self.rows[-int(limit):])
        else:
            after = [r for r in self.rows if (r.get("sort_seq") or 0) > cursor.get(r.get("shard") or "", 0)]
            top = list(self.rows[-int(tail):]) if tail else []
            seen, picked = set(), []
            for r in top + after:
                k = (r.get("shard") or "", r.get("local_id"))
                if k not in seen:
                    seen.add(k)
                    picked.append(r)
            picked.sort(key=lambda r: (r.get("sort_seq") or 0, r.get("local_id") or 0))
        return picked, self.advance(cursor, picked)

    def download_media_to(self, username, local_id, dest_dir, ts=0.0,
                          shard=None, kind=None, tz=None):
        self.downloaded.append((local_id, shard, kind, tz))
        p = Path(dest_dir) / f"{stamp_of(ts, tz)}_{local_id}.jpg"
        p.write_bytes(b"jpg")
        return str(p)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="wechat-reader-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "data"
        self.app = server._App()                 # 全新状态；配置来自临时文件
        self.app.wxc = self.wx = FakeWx()
        self.wx._resolve(NAME)                   # 绑定显示名 ↔ username
        self.app._standby = False                # 不去探测常驻服务
        self.app.cfg["auto_sync"]["enabled"] = True
        self.app.store = DayStore(self.root)
        self.app.media_dir = Path(tmp.name) / "manual"
        self.app._legacy_store_dir = Path(tmp.name) / "legacy"
        self.addCleanup(self.app.close)          # LIFO：先关 SQLite 再删临时目录
        web_api._scan_cache["data"] = None
        quiet = io.StringIO()                    # _log 写 stderr：测试里收起来
        self._stderr, sys.stderr = sys.stderr, quiet
        self.addCleanup(setattr, sys, "stderr", self._stderr)

    @property
    def d(self):
        return self.app.store.find(NAME)

    @property
    def tz(self):
        return self.app.store.tz_of(self.d)


class NamingCase(Base):
    """文件夹必须是可读的名字，而不是 wxid。"""

    def test_lookup_by_username_does_not_clobber_the_display_name(self):
        self.assertEqual(self.wx._display_of(UID), NAME)
        self.assertEqual(self.wx._resolve(UID), UID)
        self.assertEqual(self.wx._display_of(UID), NAME)

    def test_failed_name_lookup_is_not_cached_forever(self):
        FakeDb.nick, FakeDb.fail = True, True
        self.addCleanup(setattr, FakeDb, "nick", False)
        self.addCleanup(setattr, FakeDb, "fail", False)
        self.wx._by_user.clear()
        self.assertEqual(self.wx._display_of(UID), UID)
        FakeDb.fail = False
        self.wx._name_miss.clear()
        self.assertEqual(self.wx._display_of(UID), NAME)

    def test_update_by_username_uses_readable_folder(self):
        self.wx.rows = [msg(BASE, 1)]
        self.app.update_chat(UID)
        self.assertEqual(self.d.name, NAME)
        self.assertEqual(self.app._store_count(self.d), 1)

    def test_folder_is_relabelled_when_name_becomes_known(self):
        FakeDb.nick, FakeDb.fail = True, True                # 首条消息到达时库正被占用
        self.addCleanup(setattr, FakeDb, "nick", False)
        self.addCleanup(setattr, FakeDb, "fail", False)
        self.wx._by_user.clear()
        self.wx._name_miss.clear()
        self.wx.queue = [msg(BASE, 1, chat=UID)]
        self.app.drain()
        d0 = self.app.store.find(UID)
        self.assertEqual(d0.name, UID)                       # 先按 wxid 建文件夹
        before = self.app.store.read_day(d0, "2026-11-21")
        FakeDb.fail = False                                  # 库恢复了
        self.wx._name_miss.clear()
        self.wx.rows = [msg(BASE, 1)]
        self.app.update_chat(UID)
        d = self.app.store.find(UID)
        self.assertEqual(d.name, NAME)                       # 归位成可读的名字
        self.assertFalse(d0.exists())                        # 旧文件夹不残留
        self.assertEqual(self.app.store.read_day(d, "2026-11-21"), before)
        self.assertEqual(self.app._chat_dir_for(UID, self.wx._display_of(UID)), d)
        self.assertEqual(self.app._store_errors, [])
        self.wx.queue = [msg(BASE + 60, 2, chat=self.wx._display_of(UID))]
        self.app.drain()                                     # 之后的消息写进新文件夹
        self.assertEqual(self.app._store_count(d), 2)
        self.assertFalse(d0.exists())


class UpdateAndDrainCase(Base):
    def test_drain_persists_and_renders_immediately(self):
        self.wx.queue = [msg(BASE, 1, "在吗"), msg(BASE + 90000, 2, "在", type="out", sender="")]
        self.wx.queue.append({"chat": "别人", "type": "in", "sender": "别人", "content": "x",
                              "ts": BASE, "username": "wxid_other", "mtype": "文本", "local_id": 1})
        self.app.drain()
        self.assertEqual(self.app.store.days(self.d), ["2026-11-21", "2026-11-22"])
        self.assertEqual(self.app.store.count(self.d), 2)    # 非同步会话不落盘
        # 同步渲染：不用等防抖线程，md 和 index 已经落好
        text = self.app.store.day_md(self.d, "2026-11-21").read_text("utf-8")
        self.assertIn(f"**{fmt_ts(BASE, self.tz, '%H:%M')} {NAME}**：在吗", text)
        self.assertIn("| [2026-11-21](2026-11-21/chat.md) | 1 |", (self.d / "index.md").read_text("utf-8"))
        self.wx.queue = [msg(BASE + 5, 3, "补充")]
        self.app.drain()
        self.assertEqual([r["local_id"] for r in self.app.store.read_day(self.d, "2026-11-21")], [1, 3])

    def test_media_lands_in_its_day_and_is_downloaded_once(self):
        m = msg(BASE + 3600, 5, "[图片]", mtype="图片", shard=SHARD, media={"kind": "image"})
        self.wx.queue = [m]
        self.app.drain()
        f = self.app.store.media_dir(self.d, "2026-11-21") / f"{stamp_of(BASE + 3600, self.tz)}_5.jpg"
        self.assertTrue(f.exists())
        self.assertEqual(self.wx.downloaded, [(5, SHARD, "图片", self.tz)])
        self.wx.queue = [m]
        self.app.drain()
        self.assertEqual(len(self.wx.downloaded), 1)         # 已落位不重复下

    def test_update_chat_uses_cursor_incrementally(self):
        # 首次更新：空库 → 全量读并写下 cursor
        self.wx.rows = [msg(BASE, 1), msg(BASE + 86400, 2)]
        r1 = self.app.update_chat(NAME)
        self.assertFalse(r1["incremental"])
        self.assertEqual((r1["count"], r1["added"]), (2, 2))
        self.assertIsNone(self.wx.read_calls[-1]["cursor"])
        cur = self.app.store.get_meta(self.d, "cursor")
        self.assertEqual(cur, {SHARD: self.wx.rows[-1]["sort_seq"]})

        # 第二次更新：带游标增量读，新增的图片顺手落位
        lost = msg(BASE + 86460, 9, "[图片]", mtype="图片", shard=SHARD)
        self.wx.rows.append(lost)
        r2 = self.app.update_chat(NAME)
        self.assertTrue(r2["incremental"])
        self.assertEqual((r2["count"], r2["added"], r2["changed_days"]), (3, 1, ["2026-11-22"]))
        self.assertEqual(self.wx.read_calls[-1]["cursor"], cur)
        self.assertEqual([x[0] for x in self.wx.downloaded], [9])

        # 第三次更新：无新消息 → 无变化也不重写 md
        md_mtime = self.app.store.day_md(self.d, "2026-11-22").stat().st_mtime_ns
        r3 = self.app.update_chat(NAME)
        self.assertTrue(r3["incremental"])
        self.assertEqual((r3["added"], r3["changed_days"]), (0, []))
        self.assertEqual(self.app.store.day_md(self.d, "2026-11-22").stat().st_mtime_ns, md_mtime)

        # 显式传 limit → 强制按条数全量合并
        r4 = self.app.update_chat(NAME, limit=100)
        self.assertFalse(r4["incremental"])
        self.assertIsNone(self.wx.read_calls[-1]["cursor"])
        self.assertEqual(self.app._store_errors, [])

    def test_verify_md_rebuilds_missing_or_corrupt_files_immediately(self):
        self.wx.rows = [msg(BASE, 1), msg(BASE + 86400, 2)]
        self.app.update_chat(NAME)
        self.app.store.day_md(self.d, "2026-11-21").unlink()
        self.app.store.day_md(self.d, "2026-11-22").write_text("坏的", "utf-8")
        self.app._verify_md()                    # 立即重渲染，不需等后台线程
        for day in ("2026-11-21", "2026-11-22"):
            self.assertIn("**", self.app.store.day_md(self.d, day).read_text("utf-8"))
            self.assertFalse(md_is_stale(self.app.store, self.d, day))

    def test_boot_migrates_legacy_and_day_files(self):
        legacy = self.app._legacy_store_dir
        legacy.mkdir(parents=True)
        rows = [msg(BASE + i * 86400, i + 1) for i in range(2)]
        for r in rows:
            r["time"] = "x"
        (legacy / f"{NAME}.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", "utf-8")
        # 另一个会话放旧版按天 jsonl
        other = self.root / "老会话"
        (other / "2026-11-21").mkdir(parents=True)
        (other / "chat.json").write_text(json.dumps({"username": "wxid_old", "name": "老会话", "tz": 480}), "utf-8")
        (other / "2026-11-21" / DAY_FILE).write_text(
            json.dumps({"ts": int(BASE), "local_id": 10, "type": "in", "sender": "老会话",
                        "content": "旧日文件", "mtype": "文本"}, ensure_ascii=False) + "\n", "utf-8")

        self.app._migrate_and_verify()
        self.assertEqual((self.app.migration["legacy_files"], self.app.migration["day_files"],
                          self.app.migration["records"]), (1, 1, 3))
        self.assertEqual([p.name for p in legacy.iterdir()], [f"{NAME}.jsonl.migrated"])
        self.assertTrue((other / "2026-11-21" / (DAY_FILE + ".migrated")).is_file())
        self.assertTrue((self.d / "index.md").exists())
        self.assertFalse(md_is_stale(self.app.store, self.d, "2026-11-21"))
        self.assertFalse(md_is_stale(self.app.store, other, "2026-11-21"))

    def test_store_failures_are_reported_not_swallowed(self):
        def boom(*a, **k):
            raise OSError(28, "No space left on device")

        self.app.store.append = boom
        self.wx.queue = [msg(BASE, 1)]
        self.app.drain()
        self.assertEqual(len(self.app._store_errors), 1)
        self.assertEqual(self.app._store_errors[0]["op"], "append")
        self.assertIn("No space left", self.app._store_errors[0]["error"])
        self.assertIn("No space left", sys.stderr.getvalue())

    def test_listen_set_persists_to_the_config_file(self):
        self.assertEqual(self.app.listen_set(NAME, True), [NAME])
        cfg = json.loads(Path(os.environ["WECHAT_READER_CONFIG"]).read_text("utf-8"))
        self.assertEqual(cfg["listen_chats"], [NAME])
        for _ in range(100):
            if not any(j.get("running") for j in self.app._jobs.values()):
                break
            time.sleep(0.05)


async def _req(api, method, path, query="", body=None, host=b"127.0.0.1:8790"):
    """不带 httpx 的最小 ASGI 调用：直接走 Starlette 的路由。"""
    payload = json.dumps(body).encode("utf-8") if body is not None else b""
    headers = [(b"host", host)]
    if body is not None:
        headers.append((b"content-type", b"application/json"))
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
             "http_version": "1.1", "method": method, "scheme": "http", "path": path,
             "raw_path": path.encode(), "query_string": query.encode(), "root_path": "",
             "headers": headers, "client": ("127.0.0.1", 1234),
             "server": ("127.0.0.1", 8790)}
    out, sent = {"status": None, "body": b""}, [False]

    async def receive():
        if not sent[0]:
            sent[0] = True
            return {"type": "http.request", "body": payload, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(m):
        if m["type"] == "http.response.start":
            out["status"] = m["status"]
        elif m["type"] == "http.response.body":
            out["body"] += m.get("body", b"")

    await api(scope, receive, send)
    return out["status"], json.loads(out["body"])


class ApiCase(Base):
    def setUp(self):
        super().setUp()
        self.api = Starlette(routes=web_api.build_routes(self.app))
        for day in ("2026-11-21", "2026-11-22", "2026-11-23"):
            t0 = datetime.strptime(day, "%Y-%m-%d").replace(
                tzinfo=timezone(timedelta(hours=8))).timestamp()
            self.wx.queue += [msg(t0 + 9 * 3600 + i * 60, sum(map(ord, day)) % 1000 + i, f"{day} #{i}")
                              for i in range(10)]
        self.wx.queue.append(msg(BASE + 16 * 3600 - 1, 77, "[图片]", mtype="图片"))   # 当天 23:59:59
        self.app.drain()

    LATE = BASE + 16 * 3600 - 1

    def get(self, path, **params):
        return asyncio.run(_req(self.api, "GET", path, urllib.parse.urlencode(params)))

    def post(self, path, body):
        return asyncio.run(_req(self.api, "POST", path, body=body))

    def test_index_lists_endpoints(self):
        status, data = self.get("/")
        self.assertEqual(status, 200)
        paths = [e["path"] for e in data["endpoints"]]
        for p in ("/api/messages", "/api/days", "/api/sync", "/api/store_backfill", "/api/status"):
            self.assertIn(p, paths)

    def test_messages_from_store(self):
        status, data = self.get("/api/messages", chat=NAME)
        self.assertEqual(status, 200)
        self.assertEqual((data["source"], data["count"], data["total_in_range"]), ("store", 31, 31))
        self.assertEqual(data["days"], ["2026-11-21", "2026-11-22", "2026-11-23"])
        self.assertTrue(all(m["day"] == "2026-11-23" for m in data["messages"][-10:]))
        self.assertEqual(data["coverage"]["days"], 3)
        self.assertEqual(data["coverage"]["first_day"], "2026-11-21")
        self.assertEqual(Path(data["dir"]), self.d)

    def test_day_and_date_range_use_the_chat_timezone(self):
        _s, data = self.get("/api/messages", chat=NAME, day="2026-11-22")
        self.assertEqual((data["count"], data["days"]), (10, ["2026-11-22"]))
        _s, data = self.get("/api/messages", chat=NAME, since="2026-11-21", until="2026-11-21")
        self.assertEqual((data["count"], data["days"]), (11, ["2026-11-21"]))
        self.assertEqual(data["messages"][-1]["local_id"], 77)
        self.assertEqual(data["messages"][-1]["time"], fmt_ts(self.LATE, self.tz))
        _s, data = self.get("/api/messages", chat=NAME, until="2026-11-21T12:00")
        self.assertEqual((data["count"], data["total_in_range"]), (10, 10))
        _s, data = self.get("/api/messages", chat=NAME, since="明天")
        self.assertFalse(data["ok"])

    def test_order_limit_and_total(self):
        _s, data = self.get("/api/messages", chat=NAME, order="desc", limit=2)
        self.assertEqual((data["count"], data["total_in_range"]), (2, 31))
        self.assertEqual([m["content"] for m in data["messages"]], ["2026-11-23 #9", "2026-11-23 #8"])
        _s, data = self.get("/api/messages", chat=NAME, since="2026-11-22", limit=4)
        self.assertEqual((data["count"], data["total_in_range"]), (4, 20))

    def test_media_path_is_absolute_and_exists(self):
        m = msg(BASE + 10 * 3600, 55, "[图片]", mtype="图片", shard=SHARD, media={"kind": "image"})
        self.wx.queue = [m]
        self.app.drain()
        _s, data = self.get("/api/messages", chat=NAME, day="2026-11-21")
        hit = [x for x in data["messages"] if x["local_id"] == 55][0]
        self.assertEqual(hit["media"]["kind"], "image")
        self.assertTrue(Path(hit["media"]["path"]).is_absolute())
        self.assertTrue(Path(hit["media"]["path"]).exists())
        for x in data["messages"]:
            if x["type"] == "文本":
                self.assertNotIn("media", x)
            elif "path" in x.get("media", {}):
                self.assertTrue(Path(x["media"]["path"]).exists())

    def test_store_only_and_username_lookup(self):
        _s, data = self.get("/api/messages", chat="查无此人", source="store")
        self.assertFalse(data["ok"])
        self.assertIn("/api/store_backfill", data["error"])
        _s, data = self.get("/api/messages", chat=UID, day="2026-11-22")
        self.assertEqual((data["source"], data["count"]), ("store", 10))

    def test_store_backfill_is_synchronous_and_incremental(self):
        self.wx.rows = [msg(BASE + 3 * 86400, 901, "新增1")]
        status, data = self.post("/api/store_backfill", {"chat": NAME})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual((data["count"], data["added"]), (32, 1))
        self.assertEqual(data["changed_days"], ["2026-11-24"])
        # 再来一条：走增量
        self.wx.rows.append(msg(BASE + 3 * 86400 + 60, 902, "新增2"))
        _s, data2 = self.post("/api/store_backfill", {"chat": NAME})
        self.assertTrue(data2["incremental"])
        self.assertEqual((data2["count"], data2["added"]), (33, 1))

    def test_days_endpoint(self):
        status, data = self.get("/api/days", chat=NAME)
        self.assertEqual(status, 200)
        self.assertEqual((data["count"], data["total"]), (3, 31))
        self.assertEqual([x["day"] for x in data["days"]], ["2026-11-23", "2026-11-22", "2026-11-21"])
        self.assertTrue(Path(data["db"]).exists())
        self.assertTrue(Path(data["days"][0]["db"]).exists())
        self.assertEqual(data["days"][2]["count"], 11)

    def test_chats_listing(self):
        self.app.cfg["listen_chats"] = [NAME, "还没同步过的会话"]
        _s, data = self.get("/api/chats")
        rows = {c["chat"]: c for c in data["chats"]}
        self.assertEqual((rows[NAME]["days"], rows[NAME]["messages"], rows[NAME]["syncing"]), (3, 31, True))
        self.assertGreater(rows[NAME]["db"]["bytes"], 0)
        self.assertEqual((rows["还没同步过的会话"]["days"], rows["还没同步过的会话"]["syncing"]), (0, True))

    def test_foreign_host_is_rejected(self):
        status, data = asyncio.run(_req(self.api, "GET", "/api/ping", host=b"evil.example:8790"))
        self.assertEqual(status, 403)
        self.assertFalse(data["ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
