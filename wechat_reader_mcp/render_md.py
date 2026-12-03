# -*- coding: utf-8 -*-
"""聊天记录 → Markdown（按天）。数据在 store.py 的 SQLite 存储里，这里只管"长什么样"。

    <会话文件夹>/index.md             导航：每天一行（日期 / 条数 / 首末时间）
    <会话文件夹>/YYYY-MM-DD/chat.md   当天可读版；媒体用相对路径引用当天的 media/
                                      （旧版平铺在 <会话文件夹>/media/ 的历史文件用 ../media/ 引用）

每行写法：**HH:MM 谁**：内容。`out`=我发出，`in`=对方发来，`system`=系统。
消息为 store 里的记录，或 wx_client 归一化后的 dict；[链接]/[引用]/[表情#xx] 已在归一化时解析好。

md 是存储的派生物：删了、写坏了，都能从 chat.db 重新长回来。
"""
import os
import re
import sys
from datetime import datetime
from pathlib import Path

_DIR = Path(__file__).resolve().parent

try:
    from .store import DAY_MD, INDEX_FILE, DayStore, atomic_write, fmt_ts
except ImportError:
    _ROOT = _DIR.parent
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    from wechat_reader_mcp.store import DAY_MD, INDEX_FILE, DayStore, atomic_write, fmt_ts

WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

# 正文里的各种换行符（含 U+2028、\x0b 这类少见的）：md 里统一折成一行
_BREAKS = re.compile(r"[\r\n\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]+")
_NEEDS_ANGLE = re.compile(r"[\s()<>]")


def _target(rel):
    """md 链接目标：含空格/括号时用尖括号包住，否则链接会被截断。"""
    return f"<{rel}>" if _NEEDS_ANGLE.search(rel) else rel


def _who(m, chat_name):
    if m.get("type") == "out":
        return "我"
    if m.get("type") == "system":
        return "系统"
    return m.get("sender") or chat_name


def _media_body(m, rel):
    """媒体消息 → (正文, 附加行)。rel 为本地文件的相对链接；不是可引用的媒体返回 (None, [])。"""
    link = _target(rel)
    mtype = m.get("mtype") or ""
    if mtype == "图片":
        return f"![图片]({link})", []
    if mtype == "语音":
        return f"[语音 🎵]({link})", []
    if mtype == "视频":
        return f"[视频 🎬]({link})", []
    if mtype == "文件/链接/卡片" and (m.get("media") or {}).get("appmsg_type") == "文件":
        return str(m.get("content", "")).replace("[文件]", f"[文件 📎]({link})", 1), []
    return None, []


def _line(m, chat_name, media, chat_dir, day, tz):
    ts = m.get("ts", 0)
    content, extra = None, []
    if media is not None:
        p = DayStore.match_media(media, m.get("local_id"), ts, tz)
        if p:
            content, extra = _media_body(
                m, os.path.relpath(p, Path(chat_dir) / day).replace("\\", "/"))
    if content is None:
        content = _BREAKS.sub(" ⏎ ", str(m.get("content", "")))
    lines = [f"**{fmt_ts(ts, tz, '%H:%M')} {_who(m, chat_name)}**：{content}"]
    lines.extend(extra)
    return lines


_FOOTER = "<!-- wechat-reader: 本文件由 chat.db 自动生成（sha1={}），会被覆盖；要写笔记请另存为别的文件 -->"


def render_day(store, chat_dir, day, msgs, digest, prev_day=None, next_day=None):
    """一天 → chat.md 的内容（msgs 为该天记录，时间升序；digest 为该天记录的指纹，
    由 DayStore.load_day 给出）。末行记下指纹，md_is_stale 靠它判断这份 md 是不是旧的。"""
    chat_dir = Path(chat_dir)
    chat_name, tz = store.name_of(chat_dir), store.tz_of(chat_dir)
    media = store.media_index(chat_dir, [day])
    first = fmt_ts(msgs[0].get("ts", 0), tz, "%H:%M") if msgs else ""
    last = fmt_ts(msgs[-1].get("ts", 0), tz, "%H:%M") if msgs else ""
    nav = [f"[← {prev_day}]({prev_day}/{DAY_MD})"] if prev_day else []
    nav.append("[返回目录](../index.md)")
    if next_day:
        nav.append(f"[{next_day} →]({next_day}/{DAY_MD})")
    lines = [
        f"# {chat_name} · {day} {WEEKDAYS[datetime.strptime(day, '%Y-%m-%d').weekday()]}",
        "",
        f"- 共 {len(msgs)} 条（{first} ~ {last}，时间升序）；`out`=我发出，`in`=对方发来",
        "- 媒体链接指向本文件夹 `media/`（更早的文件在 `../media/`）；结构化数据见 `../chat.db`",
        "",
        " · ".join(nav),
        "",
    ]
    for m in msgs:
        lines += _line(m, chat_name, media, chat_dir, day, tz)
    lines += ["", _FOOTER.format(digest)]
    return "\n".join(lines) + "\n"


def md_is_stale(store, chat_dir, day):
    """这一天的 chat.md 是否需要重渲染：不存在，或末行指纹与 chat.db 当天指纹对不上
    （数据变过、md 被改坏都算）。"""
    digest = store.day_digest(chat_dir, day)
    if not digest:
        return True
    md = store.day_md(chat_dir, day)
    try:
        last = md.read_text("utf-8").rstrip().splitlines()[-1]
    except (OSError, IndexError):
        return True
    return f"sha1={digest}" not in last


def render_index(chat_name, stats, tz=None):
    """index.md 的内容：stats 为 DayStore.stats() 的结果，新的日期排在前面。"""
    lines = [
        f"# 与「{chat_name}」的聊天记录",
        "",
        f"- 共 {sum(v['n'] for v in stats.values())} 条消息，{len(stats)} 天"
        "（数据源：本机微信数据库，可随时重建）",
        "- 存储：`chat.db`（结构化 SQLite）· `<日期>/chat.md`（可读版）· "
        "`<日期>/media/`（图片等本体）",
        f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "",
        "| 日期 | 条数 | 首条 | 末条 |",
        "|---|---|---|---|",
    ]
    lines += [f"| [{d}]({d}/{DAY_MD}) | {v['n']} | {fmt_ts(v['first'], tz, '%H:%M')} | "
              f"{fmt_ts(v['last'], tz, '%H:%M')} |"
              for d, v in sorted(stats.items(), reverse=True)]
    return "\n".join(lines) + "\n"


def write_index(store, chat_dir):
    """按存储的实况重写 index.md。"""
    chat_dir = Path(chat_dir)
    p = chat_dir / INDEX_FILE
    atomic_write(p, render_index(store.name_of(chat_dir), store.stats(chat_dir),
                                 store.tz_of(chat_dir)))
    return p


def render_days(store, chat_dir, days=None):
    """把某些日期（默认全部）从存储渲染成 chat.md，返回写入的文件。"""
    chat_dir = Path(chat_dir)
    all_days = store.days(chat_dir)
    todo = all_days if days is None else sorted(set(days) & set(all_days))
    written = []
    for day in todo:
        msgs, digest = store.load_day(chat_dir, day)
        if not msgs:
            continue
        i = all_days.index(day)
        p = store.day_md(chat_dir, day)
        atomic_write(p, render_day(
            store, chat_dir, day, msgs, digest,
            all_days[i - 1] if i > 0 else None,
            all_days[i + 1] if i + 1 < len(all_days) else None))
        written.append(p)
    return written


def write_chat_markdown(chat_name, msgs, chat_dir, username=None):
    """把一批消息（wx_client 归一化后的 dict）写进会话文件夹：先并入 chat.db，
    再渲染涉及的日期和 index.md。外部调用方用这个。返回写入的文件列表。"""
    chat_dir = Path(chat_dir)
    store = DayStore(chat_dir.parent)
    try:
        chat_dir = store.ensure(username, chat_name)
        changed, _ = store.merge(chat_dir, msgs)
        written = render_days(store, chat_dir, changed)
        written.append(write_index(store, chat_dir))
        return written
    finally:
        store.close()
