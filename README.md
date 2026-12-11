# Subagent Cockpit (Antigravity / Gemini + Codex + DeepSeek Harness)

一套面向 **Antigravity / Gemini** 主代理的本地多子代理编排 MCP 服务与原生侧边栏面板（**Subagent Cockpit**），支持统一调度本地 **Codex (GPT)** 与 **DeepSeek Harness (`dsh`)** 子代理，并提供跨计划会话续聊（保留 Prompt Cache）、跨子代理记忆交接、实时双层事件流与额度账本追踪。

> 本仓库仅包含脱敏后的插件服务端代码、Cockpit 前端源码及调度 Skill 模板，不包含任何本机路径、账号凭据、会话记录或项目业务文件。

---

## 核心特性

- **双级极简 Subagent Cockpit（MCP App）**
  - **主流程视图**：按步骤跟踪执行计划（`plan_init` / `plan_update_step`）、各子代理耗时与 Token 消耗，支持一键停止、断点续跑及路由徽标（`锚点续聊`、`自动续聊`、`续聊`、`自动记忆交接`、`新会话`）。
  - **详情页视图**：按思考阶段聚合折叠命令与输出预览、Token 明细气泡、手动「设为续聊锚点」锁定开关，以及直接输入框追问续跑；内置轻量本地 Web 兜底视图（[cockpit_web.py](cockpit_web.py)）。
- **持久化 Session Registry + 强信号自动路由器**
  - [telemetry_store.py](telemetry_store.py) 零 LLM 开销提取 `touched_files`、章节/符号关键词与摘要（≤260 字），持久化保存于 `session_registry.json`；切换新 `plan` 时历史 `runs/*.json` 自动归档至 `archive/` 而非删除。
  - [server.py](server.py) 支持 `session_mode: "auto" | "resume" | "new"`：同工作区空闲会话按文件与关键词强信号自动原生续聊；超轮次/超时效或跨引擎自动降级为结构化只读记忆交接（`inherit_run_ids` / `inherit_plan_memory`）；同 `session_id` 并发自动排队防写坏。
- **难度分流、模型锁定与安全防护**
  - 全局调度规范 [skills/subagent-dispatcher/SKILL.md](skills/subagent-dispatcher/SKILL.md)：
    - **Codex** 负责高难度代码修改、逻辑审查与复杂工程分析（正文文本编辑专用 `gpt-6.1-sol`，其余场景使用 `gpt-6.2-sol`）；**DSH** 负责低难度文档阅读与按主代理指令改文档。
    - **Cockpit 优先锁定**：面板中显式设置的 `reasoning_effort`（如 `xhigh`）会锁定生效，屏蔽调用方降级传参。
    - **并发与防封护栏**：Codex 全局默认 `Semaphore(3)`（上限 ≤4）+ 相邻启动错峰 `2.0s` + 非心跳报错/限流 `[NO_AUTO_RETRY]` 立即停报；支持 5h 窗口 ≤8% / 周窗口 ≤1% 额度预警停机并保留完整续聊断点。
- **纯本地账号额度与 Token 账本**
  - [usage_collector.py](usage_collector.py) 严格只读解析本地 `~/.codex/sessions/*.jsonl` 获取 5h / 周窗口剩余额度（刷新按钮绝不向 Codex 发探测消息），并持久化今日 / 7 日 / 累计本地 Token 账本。

---

## 目录结构

```text
├── server.py                         # MCP 主服务（Codex/DSH 调度、会话路由、MCP App 接口）
├── telemetry_store.py                # 状态持久化、历史归档与零成本 Session Registry
├── usage_collector.py                # Codex 本地 session JSONL 额度读取与 DSH 路由/账本
├── cockpit_web.py                    # 可选独立本地 Web 预览服务
├── requirements.txt                  # Python 依赖 (mcp>=1.6.0)
├── mcp_config.example.json           # Antigravity MCP 配置示例
├── extension/                        # Subagent Cockpit 前端源码 (TypeScript + esbuild)
│   ├── package.json
│   ├── package-lock.json
│   ├── build.mjs
│   └── src/
│       ├── app.ts
│       └── styles.css
└── skills/
    └── subagent-dispatcher/
        └── SKILL.md                  # 全局调度 Skill 规范
```

---

## 快速安装

### 1. 构建 Subagent Cockpit 前端

```bash
cd extension
npm install
npm run build
```

构建产物将输出到 `extension/dist/cockpit.html`（已加入 `.gitignore`，运行后由 `server.py` 动态读取）。

### 2. 准备 Python 环境

```bash
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 3. 注册 MCP 服务与全局 Skill

1. 参考 [mcp_config.example.json](mcp_config.example.json)，将 `local-subagents` 添加到你的 Antigravity MCP 配置文件（如 `~/.gemini/config/mcp_config.json`），将 `<PATH_TO_REPO>` 替换为本仓库实际路径，不需要的可选环境变量可直接删去。
2. 将 [skills/subagent-dispatcher/SKILL.md](skills/subagent-dispatcher/SKILL.md) 复制到 `~/.gemini/config/skills/subagent-dispatcher/SKILL.md`。
3. 在 Antigravity 的 **Skills & Customizations → MCP Servers** 中启用或重启 `local-subagents`。

---

## 可选环境变量

| 变量名 | 默认值 | 说明 |
|---|---|---|
| `SUBAGENT_TELEMETRY_DIR` | `<repo>/telemetry` | 自定义遥测、账本、`archive/` 与 `session_registry.json` 存储目录（例如放到大容量磁盘） |
| `CODEX_CLI_PATH` | 自动发现（Codex config / Appx / PATH） | 显式指定本机 `codex.exe` 路径 |
| `DSH_CLI_PATH` | 自动发现（PATH / 默认安装路径） | 显式指定本机 `dsh.cmd` / `dsh` 路径 |
| `CODEX_MAX_CONCURRENCY` | `3`（上限钳位 4） | Codex 最大并发进程数 |
| `CODEX_LAUNCH_STAGGER_SEC` | `2.0`（下限 1.5s） | 相邻两次拉起 Codex 进程的最小错峰间隔（秒） |
