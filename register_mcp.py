# -*- coding: utf-8 -*-
"""把 wechat-reader MCP Server 注册进各 AI 客户端（一键接入）。

用法：
  python register_mcp.py            # stdio 注册：写入检测到的已安装客户端（不含本目录级注册）
  python register_mcp.py --url      # URL 注册（服务模式）：写 http 型条目，指向常驻服务的 /mcp
  python register_mcp.py --remove   # 从所有位置移除注册
  python register_mcp.py --target zcode,claude   # 只写指定目标（zcode/claude/cursor/local）
  python register_mcp.py --target local          # 本目录级注册（.agents/mcp.json，按需开启）
  python register_mcp.py --name wechat-reader    # 自定义服务器名

两种模式：
  stdio（默认）  AI 客户端每次会话拉起 server.py 子进程；随时可用
  --url [URL]    指向常驻服务（run_service.bat）的 streamable HTTP 端点，
                 默认 http://127.0.0.1:8790/mcp —— 需要服务在跑，否则工具不可用；
                 服务在跑时，stdio 子进程会自动退居 standby，不会双写

写入位置：
  ZCode          ~/.zcode/cli/config.json            → mcp.servers
  Claude Desktop %APPDATA%\\Claude\\claude_desktop_config.json → mcpServers
  Cursor         ~/.cursor/mcp.json                  → mcpServers
  本目录级(按需) <项目>/.agents/mcp.json             → mcpServers（含本机绝对路径，默认不写；--target local 开启）
"""
import argparse
import json
import os
import shutil
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent
VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
SERVER = ROOT / "wechat_reader_mcp" / "server.py"

EXPECTED_TOOLS = ["wechat_status", "wechat_sessions", "wechat_read", "wechat_contacts",
                  "wechat_media_fetch", "wechat_listen_add", "wechat_listen_remove",
                  "wechat_listen_poll"]


def _targets():
    """返回 {key: (配置文件路径, 顶层键, 是否嵌套 mcp.servers)}"""
    home = Path.home()
    appdata = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
    return {
        "zcode": (home / ".zcode" / "cli" / "config.json", "mcp.servers", True),
        "claude": (appdata / "Claude" / "claude_desktop_config.json", "mcpServers", False),
        "cursor": (home / ".cursor" / "mcp.json", "mcpServers", False),
        "local": (ROOT / ".agents" / "mcp.json", "mcpServers", False),
    }


def _installed(key: str, path: Path) -> bool:
    """local 永远可写；其他目标要求客户端目录存在（避免给没装的客户端造配置）。"""
    if key == "local":
        return True
    return path.parent.exists()


def _load(path: Path):
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text("utf-8"))
    except Exception:
        bak = path.with_suffix(path.suffix + ".bak")
        shutil.copy2(path, bak)
        print(f"[warn] {path.name} 不是合法 JSON，已备份到 {bak.name} 后重建")
        return {}


def _save(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", "utf-8")


def _entry(key: str, url: str):
    """stdio 条目（默认）或 http 型条目（--url，指向常驻服务）。"""
    if not url:
        # -B：不让包目录里生成 __pycache__（缓存文件内嵌本机绝对路径）
        return {"command": str(VENV_PY), "args": ["-B", str(SERVER)]}
    if key == "cursor":           # Cursor 的 schema 只要 url，多余键可能被丢弃
        return {"url": url}
    return {"type": "http", "url": url}   # zcode / claude / local(.agents)


def _get_store(data: dict, top: str, nested: bool):
    if nested:
        mcp = data.setdefault("mcp", {})
        return mcp.setdefault("servers", {})
    return data.setdefault(top, {})


def register(keys, name, url=""):
    if not url and not VENV_PY.exists():
        print(f"[error] 未找到 {VENV_PY}\n请先运行 install.bat（或手动创建 venv 并安装依赖）。")
        sys.exit(1)
    t = _targets()
    for key in keys:
        path, top, nested = t[key]
        if not _installed(key, path):
            print(f"[skip] {key:8s} 未检测到该客户端（{path.parent} 不存在）")
            continue
        data = _load(path)
        store = _get_store(data, top, nested)
        store[name] = _entry(key, url)
        _save(path, data)
        entry_desc = f"URL {url}" if url else "stdio"
        print(f"[ok]   {key:8s} 已注册（{entry_desc}）→ {path}")


def remove(keys, name):
    t = _targets()
    for key in keys:
        path, top, nested = t[key]
        if not path.exists():
            continue
        data = _load(path)
        store = _get_store(data, top, nested)
        if name in store:
            del store[name]
            _save(path, data)
            print(f"[ok]   {key:8s} 已移除 → {path}")


def main():
    ap = argparse.ArgumentParser(description="注册/移除 wechat-reader MCP")
    ap.add_argument("--remove", action="store_true", help="移除而不是注册")
    ap.add_argument("--url", nargs="?", const="http://127.0.0.1:8790/mcp", default="",
                    help="URL 型注册（服务模式），可带自定义 URL，默认 http://127.0.0.1:8790/mcp")
    ap.add_argument("--target", default="", help="逗号分隔：zcode,claude,cursor,local")
    ap.add_argument("--name", default="wechat-reader", help="MCP 服务器名（默认 wechat-reader）")
    args = ap.parse_args()

    all_keys = list(_targets().keys())
    explicit = [k.strip() for k in args.target.split(",") if k.strip()]
    if args.remove:
        remove(explicit or all_keys, args.name)     # 注销时总是清掉本目录级注册
        return
    # 默认不写"本目录级"注册：.agents/mcp.json 含本机绝对路径，会落在项目目录里。
    # 需要时显式 --target local（可与其他目标并列）。
    keys = explicit or [k for k in all_keys if k != "local"]

    print(f"项目目录：{ROOT}")
    print(f"服务器  ：{args.name}  ({SERVER.name})")
    print(f"模式    ：{'URL 服务模式（' + args.url + '）' if args.url else 'stdio（每会话子进程）'}")
    print(f"目标    ：{', '.join(keys)}\n")
    register(keys, args.name, args.url)
    print("\n完成。重启 AI 客户端 / 新开会话后生效。")
    if args.url:
        print("注意：URL 模式要求常驻服务在跑（run_service.bat / autostart_on.bat），")
        print("      服务没跑时 AI 客户端里本工具不可用；回退 stdio：python register_mcp.py")
    print("新会话里 AI 可直接调用：", "、".join(EXPECTED_TOOLS))


if __name__ == "__main__":
    main()
