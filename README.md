# codextui

`codextui` 现在是独立本地项目，不依赖 `codex-lb` 服务端。

它参考了 `codex-lb` 的账户导入、OAuth 和 API key 管理思路，但数据目录、控制逻辑、交互模式和启动入口都由本项目自己维护。

当前版本已经可以做这些事：

- 本地持久化保存账户、API key 和设置
- 启动时选择 `CLI shell`、`Dashboard TUI` 或 `Daemon service`
- 导入单个 `auth.json`
- 递归批量导入目录里的 `auth.json` / `*.json`
- 启动 OAuth browser/device flow，并通过 manual callback / device poll 导入账户
- 暂停、恢复、删除账户
- 创建、更新、启用/禁用、重置、删除 API key
- 管理本地 API 监听地址、默认模型、导入策略等设置
- daemon 常驻运行，供本机或 Docker 外部的 `CLI/TUI` 连接配置

## 技术选型

- Python 3.11+
- [Textual](https://github.com/Textualize/textual)
- [Rich](https://github.com/Textualize/rich)
- [prompt_toolkit](https://github.com/prompt-toolkit/python-prompt-toolkit)
- `httpx` 持久会话
- `pydantic` 数据模型

## 安装

推荐先创建虚拟环境，再以 editable 模式安装：

```bash
cd codextui
python3 -m venv .venv
.venv/bin/pip install -e .
```

## 运行

```bash
cd codextui
.venv/bin/codextui
```

默认会先弹出模式选择：

- `1` = 纯终端 `CLI shell`
- `2` = 图形化 `Dashboard TUI`
- `3` = `Daemon service`

也可以直接指定模式：

```bash
.venv/bin/codextui --mode cli
.venv/bin/codextui --mode tui
.venv/bin/codextui --mode daemon
```

也可以指定本地数据目录：

```bash
export CODEXTUI_DATA_DIR=~/.codextui
.venv/bin/codextui --data-dir ~/.codextui
```

### daemon 本地运行

```bash
cd codextui
.venv/bin/codextui --mode daemon --data-dir ~/.codextui --daemon-host 127.0.0.1 --daemon-port 8099
```

然后从另一个终端连接：

```bash
.venv/bin/codextui --mode cli --daemon-url http://127.0.0.1:8099
.venv/bin/codextui --mode tui --daemon-url http://127.0.0.1:8099
```

说明：

- daemon 持有真实数据目录和 OAuth 状态
- `CLI/TUI` 只是客户端，可以随开随关
- 即使 daemon 在 Docker 里，`/import /path/to/auth.json` 这种导入仍然可用，因为客户端会把文件内容上传给 daemon，而不是让容器直接读取宿主机路径

### Docker 24H 常驻

```bash
cd codextui
docker compose up -d --build
```

默认会启动：

- daemon API: `http://127.0.0.1:8099`
- OAuth callback 端口映射: `1455:1455`
- 持久化目录: `./docker-data`

宿主机上的 CLI/TUI 连接方式：

```bash
.venv/bin/codextui --mode cli --daemon-url http://127.0.0.1:8099
.venv/bin/codextui --mode tui --daemon-url http://127.0.0.1:8099
```

如果你通过浏览器走 OAuth，Docker 模式下要保留 `1455` 端口映射，因为回调会打到 `http://localhost:1455/auth/callback`。

如果宿主机上的 `1455` 已经被占用，可以改宿主机公开端口：

```bash
cd codextui
CODEXTUI_OAUTH_REDIRECT_PORT=2455 docker compose up -d --build
```

这个 compose 会自动：

- 把宿主机 `2455` 映射到容器内 `1455`
- 把 daemon 的 `oauth_redirect_uri` 覆盖成 `http://localhost:2455/auth/callback`
- 保持容器内实际监听地址为 `0.0.0.0:1455`

## 使用说明

### CLI shell

`CLI shell` 是纯终端命令模式，不走 `Textual` 图形界面，交互风格更接近终端型 coding tool。

它支持：

- 命令历史
- 输入 `/` 时即时弹出命令候选
- 输入 `/he`、`/key up` 这类前缀时自动补全候选
- 非交互管道场景下自动回退到普通 stdin 读取

常用命令：

```bash
/help
/overview
/accounts
/import /path/to/auth.json
/oauth browser
/oauth device start
/oauth device poll
/keys
/key create
/key update <id-or-name>
/settings
/settings set listen_port 8088
/exit
```

### Dashboard TUI

- 左侧是数据目录、总览信息和全局日志。
- 如果用 `--daemon-url` 启动，它会把 daemon 当作后端，不直接碰本地 `data.json`。
- `Accounts` 页支持单文件导入和目录批量导入。
- `Accounts` 页里可以直接发起 browser/device OAuth。
- `API Keys` 页里，更新表单时留空表示“不修改”，输入 `-` 表示“清空这个字段”。
- `Settings` 页里可以直接配置 `Auth base URL`、`OAuth redirect URI`、`OAuth callback bind host/port` 和默认监听端口。

## 验证

我本地做过这些验证：

- `python3 -m compileall src`
- 在项目本地 `.venv` 中安装依赖并 `pip install -e .`
- 导入检查：`from codextui.app import CodexTuiApp`
- Textual 挂载检查：`CodexTuiApp(...).run_test()`
- 启动入口检查：`.venv/bin/codextui --help`
- CLI 模式检查：`.venv/bin/codextui --mode cli`
- daemon 健康检查：`GET /v1/health`
- 远程 CLI 连接检查：`.venv/bin/codextui --mode cli --daemon-url http://127.0.0.1:8099`

## 当前边界

这个版本已经是独立应用，也已经支持 daemon + Docker + 远程 CLI/TUI 客户端。但当前重点仍然是“账户管理 + OAuth + API key + 本地状态管理”。真正的本地 OpenAI-compatible 代理服务还没有完整移植进来。

这样做的好处是：

- 先把终端工作台和核心数据模型独立出来
- 后面继续接入本地 API server 时，不会再被 `codex-lb` 绑住
- 账户导入和密钥管理已经不依赖外部 dashboard
