# Subagent Cockpit

Subagent Cockpit 是 Antigravity 原生插件，在工作区内统一调度本地 Codex（GPT）和 DeepSeek Harness（DSH），并在 MCP App 中跟踪计划进度、会话和账号额度。

## 架构

```mermaid
flowchart LR
    AG[Antigravity]
    subgraph Plugin[Subagent Cockpit 插件]
        Launcher[launcher.py]
        Server[server.py]
        Router[session_router.py]
        Engines[engines/]
        Cockpit[Cockpit UI · MCP App]
        Launcher --> Server
        Server <--> Router
        Router <--> Engines
        Server <--> Cockpit
    end
    AG <--> Launcher
    AG <--> Cockpit
    Engines <--> Codex[Codex CLI]
    Engines <--> DSH[DeepSeek Harness CLI]
```

## 一键安装

使用完整的 v2.0.0 包。安装需要 Python 3.10+ 和 Git。请确保 Antigravity 的 `PATH` 上可执行 `python`，并安装你计划使用的 `codex` 或 `dsh` CLI。

Windows PowerShell 5.1+：

```powershell
& ([scriptblock]::Create((Invoke-RestMethod 'https://raw.githubusercontent.com/emmmmmzoz/Subagent-Cockpit-Gemini-Codex-DSH/main/install.ps1')))
```

macOS / Linux Bash：

```bash
curl -fsSL https://raw.githubusercontent.com/emmmmmzoz/Subagent-Cockpit-Gemini-Codex-DSH/main/install.sh | bash -s --
```

已克隆仓库时，可直接运行 `./install.ps1` 或 `bash install.sh`。默认安装到 `~/.gemini/config/plugins/subagent-cockpit`，首次远程安装需要目标目录为空。通过 `-TargetDir <目录>` 或 `--target <目录>` 可指定安装位置。更新现有安装时，从更新后的仓库再次运行安装脚本。

发布包内置 `extension/dist/cockpit.html`，常规安装无需 Node.js。页面缺失或传入 `-RebuildUi` / `--rebuild-ui` 时，安装脚本才使用 npm 构建。运行结束后，查看 Doctor 检查结果，并在 Antigravity 的 **Customizations → Installed** 启用或刷新 **Subagent Cockpit**。插件会加载自带的 MCP 配置和调度技能。[Antigravity 原生插件文档](https://antigravity.google/docs/build-plugins/)

## 功能矩阵

| 功能 | v2.0.0 行为 |
| --- | --- |
| Cockpit UI | 在 MCP App 中查看计划步骤、实时事件和 Token 用量，停止或续跑任务。 |
| History Drawer（历史抽屉） | 浏览当前与归档运行记录，查看摘要并定位可续聊的会话。 |
| Quota Alerts（额度预警） | 读取本地 Codex 额度记录。默认剩余 5 小时额度 ≤ 8% 或每周额度 ≤ 1% 时停止调度并保存换号断点。可在 Cockpit Settings 调整阈值。 |
| Cross-Plan Auto-Resume（跨计划自动续聊） | 根据工作区、文件和主题匹配既有会话，复用 Prompt Cache。跨引擎时使用只读的结构化交接摘要。 |
| Modular Engines（模块化引擎） | Codex 负责高难度代码与逻辑审查，DSH 负责文档阅读和按指示编辑。Codex 正文编辑使用 `doc_model`，默认 `gpt-6.1-sol`。 |

## 发布包目录

```text
├── plugin.json                        # 原生插件清单
├── mcp_config.json                    # 插件自带的 MCP 服务配置
├── mcp_config.example.json            # 手动注册示例
├── install.ps1 / install.sh           # 安装与 Doctor 检查
├── launcher.py                        # 启动入口，优先使用插件 .venv
├── server.py                          # MCP 工具与 Cockpit 资源
├── session_router.py                  # 会话匹配、续聊与交接
├── engines/                           # Codex 和 DSH 引擎
├── telemetry_store.py                 # 会话注册表、归档和设置
├── usage_collector.py                 # 本地账号额度与 Token 账本
├── cockpit_web.py                     # 可选本地 Web 预览
├── assets/logo.svg                    # 插件图标
├── extension/
│   ├── src/                           # Cockpit 前端源码
│   └── dist/cockpit.html              # 预构建 MCP App 页面
├── skills/subagent-dispatcher/SKILL.md # 调度与安全规范
├── tests/                             # Python 单元测试
└── requirements.txt                   # Python 依赖
```

原生安装在 `${PLUGIN_DATA}` 保存 `settings.json`、`session_registry.json`、`usage_ledger.json` 和历史运行记录。手动安装可指定数据目录，默认使用仓库内的 `telemetry/`。

## 手动注册 MCP 服务

需要单独注册 MCP 服务时，先安装 Python 依赖，再把 [配置示例](mcp_config.example.json) 中的 `local_subagents` 加入 Antigravity 的 MCP 配置。将 `<PATH_TO_REPO>` 换成完整包的绝对路径。可以删除 `--data-dir` 及其值，改用 `SUBAGENT_TELEMETRY_DIR`，或同时省略这两项来使用默认目录。删除 `env` 中未设置的占位项。

| 可选环境变量 | 用途 |
| --- | --- |
| `SUBAGENT_TELEMETRY_DIR` | 手动指定遥测、账本、设置和归档目录。 |
| `CODEX_CLI_PATH` / `DSH_CLI_PATH` | 显式指定 CLI 的可执行文件路径。 |
| `CODEX_MAX_CONCURRENCY` | Codex 进程并发上限，默认 `3`，最大 `4`。 |
| `CODEX_LAUNCH_STAGGER_SEC` | 相邻 Codex 启动的最小间隔，默认 `2.0` 秒。 |

在 Customizations 启用新注册的服务，并按需导入 [调度技能](skills/subagent-dispatcher/SKILL.md)。

## 开发与验证

以下命令在仓库根目录运行。前端构建使用 Node.js 22。

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
(cd extension && npm ci && npm run build)
```

构建会生成 `extension/dist/cockpit.html`。打包分支需要合入提供启动入口、模块化后端、Cockpit 更新、图标、预构建页面及测试的提交，才能完成发布包的端到端验证。
