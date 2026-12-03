# -*- coding: utf-8 -*-
"""常驻服务模式：一个端口同时提供 MCP 与纯后端 REST（无前端）。

  /                    自描述接口索引（JSON：全部端点/参数/示例）
  /mcp                 streamable HTTP MCP 端点（AI 客户端注册此 URL）
  /sse + /messages/    旧式 SSE（兼容老客户端；私有 API 失配时自动跳过）
  /api/*               REST（messages/store_backfill/sync/…，见 GET /）

用法：
  run_service.bat                                        # 控制台模式
  python wechat_reader_mcp/service.py [--host H --port P] [--quiet]

空载零轮询：没有后台定时同步/对账线程，只有在收到请求时才按需读库或更新指定会话。
与 stdio 模式共存：服务写 <data_dir>/service.json 锁；stdio 进程启动时探测
/api/ping，服务在跑则退居 standby（不恢复监听、不落盘），避免双写。
"""
import argparse
import atexit
import json
import logging
import logging.handlers
import os
import sys
import threading
from datetime import datetime
from pathlib import Path

_DIR = Path(__file__).resolve().parent

# 项目目录只放代码：不在这里生成 __pycache__（须在导入本包之前设置）
sys.dont_write_bytecode = True

try:
    from .server import app, mcp, default_data_dir
    from . import web_api
except ImportError:
    _ROOT = _DIR.parent
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    from wechat_reader_mcp.server import app, mcp, default_data_dir
    from wechat_reader_mcp import web_api

log = logging.getLogger("wechat-service")

# 运行数据根目录：config data_dir 优先，默认用户目录下的 data/（项目目录之外）。
# 服务锁/日志在此；启动即 chdir 过去——底层库（wechatauto）的日志按 CWD
# 落盘，跟着进数据目录，不会混进代码目录。
DATA_DIR = Path(app.cfg.get("data_dir") or default_data_dir())
LOCK_PATH = DATA_DIR / "service.json"
LOG_PATH = DATA_DIR / "service.log"


def _setup_logging(quiet: bool):
    handler = (logging.StreamHandler(sys.stderr) if (sys.stderr and not quiet)
               else logging.handlers.RotatingFileHandler(
                   LOG_PATH, maxBytes=1 << 20, backupCount=2, encoding="utf-8"))
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[handler], force=True)


def _write_lock(port: int):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOCK_PATH.write_text(json.dumps(
        {"pid": os.getpid(), "port": port,
         "started": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}), "utf-8")


def _clear_lock():
    try:
        rec = json.loads(LOCK_PATH.read_text("utf-8"))
        if rec.get("pid") == os.getpid():
            LOCK_PATH.unlink()
    except Exception:
        pass


def _already_running(url: str) -> bool:
    """已有服务实例在跑则返回 True（避免双实例抢端口/双写）。"""
    try:
        import urllib.request
        with urllib.request.urlopen(url + "/api/ping", timeout=1.0) as r:
            return r.status == 200
    except Exception:
        return False


def _boot():
    """启动一次性初始化：迁移旧存储、校验 md、连接微信并登记监听起点（不启后台轮询）。"""
    app._standby = False          # 钉死：自己就是服务，不做 standby 探测
    app._started = True
    app._migrate_and_verify()
    err = app.connect_or_error()
    if err:
        log.info("微信暂未连接：%s（服务继续运行，收到请求时再按需连接）", err)
        return
    # 不把账号昵称写进日志：service.log 落在数据目录，没必要留个人标识
    log.info("已连接微信")
    app._restore_listeners()


def _legacy_sse_routes():
    """老式 SSE 端点（仍按 URL 接入的旧客户端）。SDK 私有 API 变动则跳过。"""
    try:
        from mcp.server.sse import SseServerTransport
        from starlette.responses import Response
        from starlette.routing import Mount, Route

        sse = SseServerTransport("/messages/")
        low = mcp._lowlevel_server
        host_ok = web_api._host_ok

        async def handle_sse(request):
            if not host_ok(request):
                return Response("forbidden host", status_code=403)
            async with sse.connect_sse(request.scope, request.receive, request._send) as streams:
                await low.run(streams[0], streams[1],
                              low.create_initialization_options())
            return Response()

        async def post_message(request):
            if not host_ok(request):
                return Response("forbidden host", status_code=403)
            await sse.handle_post_message(request.scope, request.receive, request._send)

        return [Route("/sse", endpoint=handle_sse, methods=["GET"]),
                Mount("/messages/", app=post_message)]
    except Exception as e:
        log.warning("旧式 /sse 端点未启用：%s", e)
        return []


def main():
    ap = argparse.ArgumentParser(description="微信 reader 常驻服务（REST + MCP 同端口）")
    ap.add_argument("--host", default="")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--quiet", action="store_true",
                    help="无控制台日志，仅写 <data_dir>/service.log")
    args = ap.parse_args()

    # 先切到数据目录：底层库的日志按 CWD 落盘，确保进数据目录而非代码目录
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    os.chdir(DATA_DIR)
    # 顺序关键：底层库一被导入就清空根记录器上的处理器。必须让它先导入、再配置日志，
    # 否则本文件的处理器在首次连微信时被清掉，service.log 只留得下启动最初的两行。
    try:
        import wechatauto  # noqa: F401
    except Exception:
        pass
    _setup_logging(args.quiet)

    svc = app.cfg.get("service") or {}
    host = args.host or svc.get("host", "127.0.0.1")
    port = args.port or int(svc.get("port", 8790))
    base = f"http://{host}:{port}"

    if _already_running(base):
        print(f"服务已在运行：{base}（先停掉旧实例再启动）")
        sys.exit(1)

    _write_lock(port)
    atexit.register(_clear_lock)
    atexit.register(app.close)

    threading.Thread(target=_boot, daemon=True).start()

    # 顺序关键：custom routes 在 streamable_http_app() 构建时被快照，
    # 必须先注入 API/SSE 路由再构建 Starlette app
    routes = _legacy_sse_routes() + web_api.build_routes(app)
    mcp._custom_starlette_routes.extend(routes)
    starlette_app = mcp.streamable_http_app(streamable_http_path="/mcp", host=host)

    import uvicorn
    log.info("服务启动：%s  接口索引=%s/  MCP=%s/mcp", base, base, base)
    # use_colors 必须显式关掉：uvicorn 的"auto"会调 sys.stdout.isatty()，
    # 无窗口模式（pythonw，如 autostart）下 stdout 是 None，直接崩——
    # 而且崩在任何日志落地之前，看起来像"启动了但秒死"。
    uvicorn.run(starlette_app, host=host, port=port, log_level="warning",
                use_colors=False)


if __name__ == "__main__":
    if sys.stderr:
        try:
            sys.stderr.reconfigure(encoding="utf-8")
        except Exception:
            pass
    if sys.stdout:
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    main()
