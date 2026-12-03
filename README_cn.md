# wechat-reader

**一句话**：把本机微信桌面端的聊天记录，变成 AI 可直接调用的**本地数据服务**——只读取、纯本地、闭源自用。

**English docs: [README.md](README.md)**

## 一句话让 AI 装好它

把下面这句原样发给任何能跑命令 / 支持 MCP 的 AI 助手（ZCode、Claude Desktop、Cursor…）：

> 运行 `wechat-reader-mcp\install.bat` 完成安装与注册，然后用 wechat_status 验证已连接微信，再总结我最近 5 个会话。

人也一样：双击 `install.bat`，装完**重启 AI 客户端**即可。

## 它是什么

- **真实数据，不是截图**：解密本机微信数据库（SQLCipher）读消息；密钥来自对运行中微信进程的只读内存扫描——无注入、不碰协议
- **默认只读**：8 个读取工具；发送工具不配置不注册
- **纯本地、无前端**：数据不出本机；服务只暴露 JSON API 与 MCP 端点
- **两种取数方式**：AI 客户端走 MCP 工具；任何程序走常驻 REST 服务（本地存储直查，毫秒级）
- **按需极速更新、空载零轮询**：不跑后台定时同步线程，按需更新单个会话（增量解密 WAL 帧 + 按会话游标）通常十几毫秒完成
- **SQLite 本地存储**：每会话一个 `chat.db`，主键 `(ts, local_id)` 范围直查，毫秒级响应，聊多少年都不变慢

```
微信桌面端 (Weixin.exe 4.1.12+，已实测 4.2.0.53)
   │  本地加密 SQLite + WAL；密钥=只读内存扫描
   ▼
wx_snapshot.py + wx_client.py（增量解密快照 + 自有 SQL 读取 / 媒体解密）
   ▼
server.py（MCP，stdio） ──或── service.py（常驻：REST + /mcp + /sse 同端口，空载零轮询）
   │                         ▼
   │            store.py（每会话 SQLite：chat.db + 按天 chat.md）
   ▼
AI 客户端 / 你自己的程序
```

## 用法一：AI 客户端（MCP）

`install.bat` 自动注册到检测到的每个客户端（ZCode / Claude Desktop / Cursor）。
"本目录级注册"默认不写（它会把含本机路径的 `.agents/mcp.json` 放进项目目录；确有需要用 `register_mcp.py --target local`）。
工具：`wechat_status` · `wechat_sessions` · `wechat_read` · `wechat_contacts` ·
`wechat_media_fetch` · `wechat_listen_add` · `wechat_listen_remove` · `wechat_listen_poll`

- `chat` 参数 = 微信里的备注/昵称/群名（先 `wechat_sessions` 查）
- 消息已解析成可读文本：链接=`[链接] 标题：摘要`、引用=`[引用] 回复 ↩ 谁：原文`、表情=`[表情#md5前6位]`
- 要图片/文件本体：`wechat_media_fetch(chat, count)` 解密落盘后返回路径
- URL 型注册（指向常驻服务）：`register_mcp.py --url`；回退 stdio：`register_mcp.py`

## 用法二：常驻服务（REST，推荐给程序化调用）

```
run_service.bat          # 控制台模式；关窗口=停服务
autostart_on.bat         # 开机自启（pythonw 静默后台，日志 <data_dir>/service.log）
```

服务起来后，**浏览器/ curl 访问 `http://127.0.0.1:8790/` 会返回全部接口的自描述索引**。核心两个：

```
POST /api/store_backfill  {"chat": "<会话名>"}                    # 按需增量更新这一个会话（十几毫秒）
GET  /api/days?chat=<会话名>                                      # 有哪几天、每天多少条
GET  /api/messages?chat=<会话名>&since=2026-11-01&until=2026-11-21 20:00&limit=1000
GET  /api/messages?chat=<会话名>&day=2026-11-20                   # 只查某一天
```

- `/api/messages` 读**本地 SQLite 存储（`chat.db`）**：走主键范围扫描，耗时只看返回条数，
  与这个会话聊了多久无关；微信不在线也能查。还没建本地库的会话自动回退实时读库，
  响应 `source` 字段标明 `store|live`
- `POST /api/store_backfill` 同步更新单个会话：已建库时走增量游标 + 尾部复核，直接返回
  `count`/`added`/`changed_days`/`incremental`/`ms`；传 `limit` 可强制按条数全量合并
- 每条消息带 `day` 和 `dir`（会话文件夹）；媒体消息带 `media.path`：**已解密文件的绝对路径**，
  图片内容怎么理解由你的 Agent 用自己的视觉引擎决定；链接带原始 url，不抓正文
- `total_in_range` 是区间内的精确总条数；它大于 `count` 说明结果被 `limit` 截断了
- 可读版 `chat.md` / `index.md` 不经服务也能直接读（结构见下）

其余端点：`/api/sync`（开/关某会话同步）、`/api/store_backfill`、`/api/media_backfill`、
`/api/render`（从存储重渲染 md）、`/api/sessions`（全部会话）、`/api/chats`（存储盘点）、
`/api/status`、`/api/config`——详见 `GET /`。

## 环境要求

| | |
|---|---|
| 系统 | Windows 10/11 |
| Python | 3.10–3.12（PATH 有 `python` 或装了 `py`） |
| 微信 | 桌面端 4.1.12+，读取期间保持登录 |
| 网络 | 仅安装依赖时需要（默认清华镜像） |

## 数据放哪（项目目录只放代码）

配置与运行数据默认都在**用户目录**，不进项目目录（`%LOCALAPPDATA%\wechat-reader\`，可用环境变量
`WECHAT_READER_CONFIG` 指定配置文件；项目目录内的旧版 `config.json` 仍兼容）：

- 配置：`%LOCALAPPDATA%\wechat-reader\config.json`（首次保存时自动生成，含同步会话名，属于个人数据）
- `<data_dir>/service.json|service.log`、`wx_snapshot/`（增量解密快照）与底层库日志 —— 也在此；
  `data_dir` 默认是用户目录下的 `data/`（服务启动即切到该目录）
- `<数据根目录>/<会话>/` —— 本地存储：**一个会话一个文件夹，消息存 `chat.db`，可读版按天分文件夹**。
  数据根目录就是 `auto_sync.out_dir`，默认 `<data_dir>/exports`：

```
<数据根目录>/
  <会话>/                     文件夹名 = 备注/昵称，只是给人看的；真正的身份在 chat.json
    chat.json                 username、当前显示名、固定时区偏移
    chat.db                   该会话全部消息（SQLite：messages / days / media / meta）
    index.md                  每天一行：日期 / 条数 / 首末时间
    2026-11-21/
      chat.md                 当天的可读版，由 chat.db 生成
      media/                  当天的图片 / 语音 / 视频 / 文件
    2026-11-22/
      …
```

它靠什么保持健壮：

- **SQLite WAL 事务 + 主键索引**：增删改查走 `(ts, local_id)`，一次更新原子提交，不留半行
- **增量解密快照**：只解密微信 WAL 新增的已提交帧并校验 HMAC；检查点或换代时自动整库重建，异常自动退回底层库读法
- **改名不会把会话劈开**：存储按 `chat.json` 里的 `username` 认会话，不按文件夹名，也不按显示名
- **媒体按 `(local_id, 时间戳)` 匹配**：聊得久的会话会跨微信数据库分片，`local_id` 会重复
- **旧数据无损迁移**：旧版按天 `messages.jsonl` 首次启动时自动并入 `chat.db`，原文件改名 `.migrated` 保留不删；当天指纹算法不变，已有 `chat.md` 无需重渲染
- `chat.md` 和 `index.md` 是派生文件，删了会在自检或重渲染时重新长出来
- 微信数据库永远是唯一真源，以上全部可无损重建

## 配置（`%LOCALAPPDATA%\wechat-reader\config.json`，可省略）

| 键 | 默认 | 含义 |
|---|---|---|
| `allow_send` | `false` | `true` 才注册发送工具 |
| `listen_chats` | `[]` | 启动时登记按需监听的会话（调用 `wechat_listen_poll` 时才读增量） |
| `auto_sync.enabled` | `false` | 监听 poll 到的新消息是否顺手落盘与下载媒体 |
| `auto_sync.media_backfill` | `100` | 补拉最近多少条内的媒体（0=不补） |
| `auto_sync.store_backfill` | `50000` | 首次建库全量合并的历史条数上限（0=只记新消息） |
| `auto_sync.out_dir` | `""` | 数据根目录（默认 `<data_dir>/exports`） |
| `auto_sync.render_md` | `true` | 更新有变化时是否同步渲染 `chat.md` |
| `auto_sync.interval` / `reconcile` | `30` / `0` | 保留兼容键（已去掉后台防抖与定时对账，不再触发后台循环） |
| `data_dir` | `""` | 运行数据根目录（默认 `%LOCALAPPDATA%\wechat-reader\data`，在项目目录之外） |
| `media_dir` | `""` | `wechat_media_fetch` 手动解密的目录（默认 `<data_dir>/media`） |
| `service.host/port` | `127.0.0.1`/`8790` | 服务监听地址（改后需重启） |

## 常见问题

| 现象 | 处理 |
|---|---|
| 「连接微信数据库失败」 | 微信桌面端没开或未登录；登录后重试即可 |
| 「未找到会话「xx」」 | 名称须与微信里的备注/昵称完全一致；先 `wechat_sessions` 查 |
| URL 型注册后工具不可用 | 常驻服务没跑：`run_service.bat`，或回退 stdio `register_mcp.py` |
| 表情只有 `[表情#xx]` | 微信 4.x 本地加密，表情原图取不到；指纹稳定可统计复用 |
| 老图片取不到本体 | 只解本机缓存；先在微信里点开一次再补拉 |
| `/api/status` 里 `store.errors` 不为空 | 有一次写盘失败（磁盘满、文件被占用）；下一次对账会重试 |
| 会话文件夹里留着 `YYYY-MM.md` 和平铺的 `media/` | 旧版按月导出的文件。原样保留、仍然可用；月度 md 可以放心删 |

## 隐私与边界

- **闭源私有**（见 [LICENSE](LICENSE)）：仅供个人使用，不得分发
- 解密"自己电脑上自己的数据"严格说违反微信用户协议；读取纯本地、服务端侧实际不可见；
  **发送**路径（默认关）服务端可见，是封号风险集中区
- 本工具等于"能读全部聊天记录的钥匙"，锁好电脑；只接入你信任的 AI 客户端
- **项目代码与个人数据完全隔离**：项目目录只放代码——配置、聊天存储、媒体、日志、缓存都在用户目录或
  你指定的 `data_dir` / `data_root`（`.venv` 是本机环境，同样不属于代码）；文档与提交里只用占位名，
  不放任何真实会话名、wxid、本机路径

## 目录结构

```
wechat-reader-mcp/                 （项目目录：只有代码与文档）
├── install.bat / uninstall.bat     一键安装（注册+自检）/ 注销
├── run_service.bat                 常驻服务（REST + MCP + SSE 同端口）
├── autostart_on.bat / autostart_off.bat
├── register_mcp.py                 注册到 AI 客户端（--url 服务模式 / --remove / --target local 可选）
├── test_client.py                  端到端自检（stdio / --url 服务模式）
├── tests/                          单元测试，只用合成数据：test_store.py、test_sync.py、test_snapshot.py
├── README.md / README_cn.md / AGENTS.md / LICENSE
└── wechat_reader_mcp/
    ├── server.py        MCP server（8 只读工具 + 按需单人更新/同步渲染/standby）
    ├── service.py       常驻服务入口（chdir 到 data_dir，空载零轮询）
    ├── web_api.py       纯后端 REST（GET / 自描述索引 + /api/*）
    ├── store.py         本地 SQLite 存储（chat.db）：唯一读写存储文件的代码
    ├── render_md.py     每天的 chat.md + index.md，由 chat.db 生成
    ├── wx_snapshot.py   SQLCipher 增量解密快照（只解新增已提交 WAL 帧 + HMAC 校验）
    └── wx_client.py     微信适配层（快照直读 / 按需监听 / 媒体解密落盘）
```
