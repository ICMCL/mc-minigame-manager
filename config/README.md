# 实际部署配置

此目录保存当前机器真正使用的配置，但实际配置和 Token 均被 Git 忽略。

在项目根目录执行：

```bash
bash scripts/init-config.sh
```

该命令从以下 Git 示例创建主配置，且不会覆盖已有配置：

- `.env.example` → `config/mc-manager.env`
- `deploy/frp/frpc.toml.example` → `config/frpc.toml`

直接用 VS Code 编辑这些实际文件。然后依次运行 `bash scripts/build-frontend.sh` 和
`sudo bash scripts/install-wsl.sh`。安装脚本会将配置以受限权限复制到
`/opt/mc-manager/config/`，供 systemd 服务读取。

可以在此目录增加更多以 `frpc` 开头、以 `.toml` 结尾的普通文件，例如
`frpc-resources.toml` 或 `frpc-admin.toml`。安装脚本会发现所有直属的 `frpc*.toml`，逐个
校验和部署，并为每个配置运行独立的 frpc 进程；删除配置后再次安装会同时停止并清理对应
进程。子目录中的文件不会被发现。

`config/frpc.toml` 是必须保留的主配置：它对应 `frpc.service`，后端环境中的
`MC_PUBLIC_GAME_HOST`、`MC_PUBLIC_GAME_PORT_MIN` 以及前端显示的游戏连接地址都应与它
保持一致。额外配置对应 `frpc@.service` 实例，不参与前端地址展示。

frps Token 直接填写在各自配置的 `auth.token` 中，因此所有 `frpc*.toml` 都必须保持私密。
多个进程不能重复使用同一个本地 `webServer.port`，不同 frps 上的相同远端端口则互不冲突。

从旧版升级且实际配置仍在 `/etc/mc-manager`、`/etc/frp` 时，不要先运行初始化脚本；先
运行统一前端构建脚本，再运行安装脚本。安装脚本会把旧配置和 Token 迁移到此目录，不需要
重新填写。

不要提交此目录中的实际配置、Token、备份或临时副本。

`MC_CONTAINER_CPUS` 和 `MC_CONTAINER_MEMORY` 设置每个游戏容器的 CPU 算力和内存上限，
例如 `4` 和 `3g` 表示每局最多 4 核算力、3 GiB 内存。多局并行时需为宿主机和其他服务
预留资源。配置部署并重启 Worker 后，对新创建的容器生效；已有游戏需停止后重新启动。

`MC_DEFAULT_OPERATORS_JSON` 配置所有游戏的默认 4 级 OP 名单，格式为
`{"Java玩家名":"正版UUID"}`。Worker 会在每次启动 Paper 前合并名单，不会删除地图已有
管理员。玩家改名后应更新键名，UUID 保持不变。

## 私有启动推送

### 快速接入

1. 在项目根目录复制 [最小示例](../deploy/hooks/game_started.py.example)，不覆盖已有脚本：
```bash
mkdir -p config/hooks
cp -n deploy/hooks/game_started.py.example config/hooks/game_started.py
```

2. 修改私有副本里的示例地址 `https://boardcast.com/api`，或替换成自己的推送逻辑。
   示例只读取 JSON 再 POST，无需 Token，也无需额外安装依赖。
3. 生产环境运行 `sudo bash scripts/install-wsl.sh` 同步，自动设置部署副本的权限，
   不需要手动 `chmod`；本地开发直接从项目根目录启动 Worker。

`config/hooks/` 被 Git 忽略。真实目标和消息格式只放私有副本，不修改公开示例，也不要用
`git add -f` 提交。修改后重新安装同步；删除本地脚本后重新安装即可停用。

### 协议说明

唯一入口是 `config/hooks/game_started.py`。Paper 就绪、启动状态事务提交后，Worker 使用
自身 Python 解释器执行脚本，通过 UTF-8 stdin 传入：
```json
{"game_name":"Arena","port":31002,"mc_version":"26.3"}
```

- `port` 是本地分配端口；若需要 FRP 公网映射，在脚本内转换。
- 脚本继承 Worker 环境；`MC_API_TOKEN` 以实际加载的配置为准，未配置时不传入。
- 脚本不存在就跳过，启动失败或提前取消不调用。
- 非零退出、执行错误或 10 秒超时只记录错误类型或退出码，不影响游戏、不弹提示、不重试。
- stdout/stderr 不进入日志，避免泄露私有信息；脚本出错应抛异常或非零退出。
- 同步等待最多 10 秒，不占数据库事务；示例 HTTP 超时为 5 秒。

安装脚本单独部署到 `/opt/mc-manager/config/hooks/game_started.py`，自动设置部署目录
`0700`、脚本 `0600`，仅 Worker 和 root 可读；不修改工作区 hook 目录和文件的权限。
只接受普通文件，不允许源或部署路径使用符号链接；
私有代码不会进入 Python 包。脚本以 Worker 权限运行，仍受 systemd 的只读系统保护，
只能放受信任的本机代码。

手动测试（会真实发起 POST，先替换示例地址）：
```bash
printf '%s\n' '{"game_name":"Arena","port":31002,"mc_version":"26.3"}' \
  | .venv/bin/python config/hooks/game_started.py
```
手动执行不读取环境文件；自定义鉴权所需 Token 应在本机安全提供，不写进命令示例或公开日志。