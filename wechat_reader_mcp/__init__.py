# -*- coding: utf-8 -*-
"""wechat-reader-mcp：微信读取 MCP Server（只读为主，底层 wechatauto-replica 数据库直读）。

自包含项目：适配层 wx_client.py 与 MCP 协议层 server.py 均在本包内，无外部本地依赖。
项目目录只放代码：配置与运行数据默认在用户目录，且不在此生成 __pycache__。
"""
import sys as _sys

_sys.dont_write_bytecode = True   # 须在任何本包模块被导入之前生效（入口脚本里也已设置）
