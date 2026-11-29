# Minecraft 小游戏管理后端

运行于 Windows WSL2 的 Minecraft 小游戏控制平面，使用 Python、FastAPI、SQLite WAL、rootless Podman、systemd 和多实例 frpc。

![](./READMEsrc/screenshot1.jpg)
![](./READMEsrc/screenshot2.jpg)

## 领域模型

- `Map / map_id`：仓库中的地图模板，来源可以是上传世界或自然生成配置。详情页可编辑名称、默认服务端设置、资源包强制接受开关及下载提示；配置变更只应用于之后创建的游戏，不修改已有游戏副本。世界文件、版本和校验信息保持只读。
- `Game / game_id`：从 Map 创建的持久可玩副本，类似带持久卷的 container。
- `Run / run_id`：Game 的一次临时运行，仅供后端内部使用。
- `Backup / backup_id`：Game 内部有限时间线上的恢复点。
- `Task / task_id`：创建、启动、停止、恢复或删除的异步任务。

Map 与 Game 使用不同 ID 空间；API 不公开 `run_id`。

地图可以保存受管的 `server.properties` 默认值；创建 Game 时可以覆盖，并把最终配置固化到
Game。自然生成 Map 不预先创建世界，每个 Game 首次启动 Paper 时独立生成世界；种子留空
表示随机，填写固定种子则可复现。

## 项目目录结构

```text
mc-minigame-manager/
├── .env.example                 # 后端环境变量示例（可提交）
├── config/                      # 当前机器的实际配置入口
│   ├── README.md                # 配置初始化、部署和迁移说明
│   ├── mc-manager.env           # 实际后端配置（生成后被 Git 忽略）
│   ├── frpc.toml                # 前端地址对应的主 frpc 配置（被 Git 忽略）
│   ├── frpc-*.toml              # 可选的额外 frpc 配置，每个运行独立进程
│   └── hooks/game_started.py    # 可选的私有启动推送脚本（被 Git 忽略）
├── deploy/                      # 生产部署模板
│   ├── containers/              # rootless Podman/容器源配置
│   ├── frp/                     # 可提交的 frpc.toml.example
│   ├── hooks/                   # 可提交的启动 hook 示例，仅含虚构目标
│   ├── sysctl/                  # rootless Podman 所需内核参数
│   ├── systemd/                 # API、Worker、迁移和 frpc 服务单元
│   ├── windows/                 # Windows 任务计划程序启动脚本
│   └── wsl.conf                 # WSL systemd 配置模板
├── docs/                        # 架构文档和从克隆到启用的部署手册
├── frontend/                    # Vue 3 + Vite + TypeScript 管理台
├── migrations/                  # Alembic 数据库迁移
├── scripts/
│   ├── init-config.sh           # 从示例生成项目 config/ 实际配置
│   ├── build-frontend.sh        # 测试、检查并构建生产前端
│   └── install-wsl.sh           # 幂等安装/升级 WSL 生产服务
├── src/mc_manager/
│   ├── app.py                   # FastAPI API、上传和静态前端入口
│   ├── worker.py                # 异步任务 Worker
│   ├── models.py                # SQLAlchemy 数据模型
│   ├── runtime/                 # Podman、Docker 和测试运行时后端
│   ├── services/                # Map、Backup、Paper、端口等领域服务
│   └── static/                  # build-frontend.sh 生成的生产前端
├── tests/                       # 后端 pytest 测试
├── alembic.ini                  # Alembic 配置
└── pyproject.toml               # Python 项目、依赖和质量工具配置
```

`.venv/`、`frontend/node_modules/`、`dist/` 和各类测试/类型检查缓存都是本地生成内容，不属于
项目结构说明。开发默认配置可能按需重新创建项目根目录下的 `var/`；pytest 也可能创建
`tmp/`，二者均被 Git 忽略且不是生产数据。生产数据库与 Map/Game/Backup 分别位于
`/var/lib/mc-manager` 和 `/srv/mc-manager`，不会保存在仓库目录中。

## 开发
```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/pip install -e '.[dev]'
cp .env.example .env
# 开发时设置 MC_RUNTIME_BACKEND=fake
.venv/bin/mc-manager-init
.venv/bin/mc-manager-api
```

另一个终端运行 Worker：
```bash
.venv/bin/mc-manager-worker
```

## 生产配置

示例配置保留在 [.env.example](.env.example) 和
[deploy/frp/frpc.toml.example](deploy/frp/frpc.toml.example)。实际配置不修改示例文件，统一放在
Git 忽略的 `config/` 目录：

```bash
bash scripts/init-config.sh
```

然后直接用 VS Code 编辑：

- `config/mc-manager.env`
- `config/frpc.toml`（必须保留的主配置）；
- 可选的额外 `config/frpc*.toml`。

所有以 `frpc` 开头、以 `.toml` 结尾的直属文件都会被发现、校验并各自运行一个 frpc
进程。frps Token 直接写入各配置的 `auth.token`；这些文件与后端环境文件均为 `0600`，
不会被 Git 提交。前端显示的游戏连接地址只以主配置 `frpc.toml` 为准，额外配置适合连接
其它域名或承载其它代理。

运行 `sudo bash scripts/install-wsl.sh` 时，这些文件会以受限权限部署到
`/opt/mc-manager/config/`，systemd 直接读取部署副本。后续修改仍在项目 `config/` 中进行，
改完重新运行安装脚本同步，无需 `sudoedit`。不直接让 systemd 读取用户 Home 下的项目文件，
因为服务启用了 `ProtectHome=true`，且生产服务不应信任普通用户可随时改写的密钥文件。

旧版安装若仍使用 `/etc/mc-manager` 和 `/etc/frp`，不要提前运行初始化脚本覆盖迁移机会；
先运行 `bash scripts/build-frontend.sh`，再运行新版安装脚本，脚本会将旧配置迁移到项目
`config/`。

前端开发使用 Node.js 26：
```bash
cd frontend
npm install
npm run dev
```

Vite 开发服务器将 `/api` 和 `/healthz` 转发到本机 FastAPI。生产构建由 FastAPI 直接托管，不需要 Caddy：
```bash
bash scripts/build-frontend.sh
```

脚本要求 Node.js 26 和 npm 11+，依赖锁文件及 Node/npm 版本未变化时跳过 `npm ci`，随后
自动执行前端测试、类型检查和生产构建。结果写入 `src/mc_manager/static/`，再安装或部署
Python 包即可。

若地图需要向玩家下发客户端资源包，在环境文件中配置玩家可访问的 HTTP(S) 根地址：

```text
MC_RESOURCE_PACK_BASE_URL=https://packs.example.com
```

上传 Map 时单独选择一个资源包 ZIP。系统会验证根级 `pack.mcmeta`，计算 SHA-1，写入 `server.properties`，并通过无需管理 Token 的 `/resource-packs/` 路由提供下载。Paper 负责通知客户端，不负责托管本地文件；公网地址必须通过 FRP 或已有 HTTPS 反向代理到达 API。

管理台“添加地图”同时支持上传已有世界和创建自然生成模板。两种模式都可以设置出生点保护、
游戏模式、难度、PVP、飞行、人数、白名单、视距和受校验的自定义 `server.properties`；
种子、世界类型和结构生成仅适用于自然生成模板。端口、世界目录、命令权限和资源包字段由
系统托管，不能通过自定义键覆盖。当前不编辑 Paper/Bukkit/Spigot YAML。

游戏详情的“游戏日志”页签显示持久目录中 `logs/latest.log` 的末尾内容，默认每 3 秒刷新，
支持暂停刷新、手动刷新和跟随最新内容；离开页签后停止轮询。停止游戏后仍可查看保留日志，
尚未生成日志时显示空状态。此处是 Minecraft 服务端日志，不包含 JVM/Paper 写入日志前的
容器启动错误，也不提供历史压缩日志。API 用户需拥有游戏日志的读取权限。安装脚本将
游戏根目录设为 Worker 所有、共享组 `mcmanager` 可读和可遍历的 `2750`；API 的 systemd
沙箱仍保持游戏目录只读。旧部署若提示日志读取失败，需重新运行安装脚本更新目录权限，
仅重启 API 不会修复权限。手工导入的游戏还需保证子目录可供共享组遍历、日志文件可读。
接口 `GET /api/games/{game_id}/logs?tail=500` 使用现有管理鉴权，`tail` 范围为 1–1000，
每次最多读取末尾 256 KiB；返回 `lines`、`available` 和 `truncated`，不跟随符号链接。

### 私有启动 hook

Paper 就绪后，Worker 执行可选的 `config/hooks/game_started.py`，通过 stdin JSON 传入
游戏名、端口和版本；脚本不存在就跳过，失败或超过 10 秒仅记录日志，不影响游戏。
私有脚本被 Git 忽略，推送目标和格式不进入仓库。

复制 [最小示例](deploy/hooks/game_started.py.example)、修改接口、运行安装脚本即可接入。
安装时自动同步并限制权限，删除本地脚本后重新安装即可停用。
具体操作和输入协议见 [快速接入](config/README.md#快速接入)。

质量检查：
```bash
.venv/bin/pytest
.venv/bin/ruff check .
.venv/bin/mypy src/mc_manager
bash scripts/build-frontend.sh
```

完整 API、状态机、存储、Podman、frpc 和 WSL 部署说明见 [MC 小游戏管理后端设计与部署](docs/MC小游戏管理后端设计与部署.md)。

部署后的管理台内置“教程”页面，包含首次安装、环境配置、FRP、地图要求、日常使用和故障排查。打开 `http://127.0.0.1:8080/help` 即可查看。

## WSL2 排障：连续放置时“吞方块”

如果连续搭建时只有部分方块留下，TPS、MSPT 却正常，先检查**运行服务端的 Windows 主机**：在“设置 → 时间和语言 → 日期和时间”中开启“自动设置时间”。
关键是钟快会倒退。Paper 用系统时间判断放置和右键操作是否过于频繁；时钟回拨可能让原本相隔几秒的操作仍被算在同一个限流窗口内，导致服务器忽略部分操作。

一次现场排查中，WSL 的时钟约每 5 秒前跳 37 秒后又退回。开启 Windows 自动对时后，连续观察 60 秒未再发现跳变，玩家在同一局也未再遇到吞方块。遇到类似情况，可先观察 WSL 时间至少一分钟，再保持原来的连接方式和 Paper 配置复测；若时钟稳定但仍吞块，再排查其他原因。
