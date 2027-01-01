# Agent 自装配说明（`AGENT_INSTALL.md`）

本文件面向任意具备文件与终端工具的 Coding Agent（DSH / WorkBuddy / Claude Code / Cursor / Codex / Antigravity / OpenCode / Windsurf，跨 Windows / macOS / Linux）。当用户对你说“帮我装好 DSH_GetAway 网关”时，**直接执行下面对应平台的单行非交互命令**（全自动克隆、隔离建 `.venv-easy`、跑完单测、自动识别并幂等接入 DSH 随启随停插件，最后输出机器可读 JSON 回执）：

### 极速一键命令行（推荐 AI 直接执行）
- **macOS / Linux（海外直连）**：
  ```sh
  curl -fsSL https://raw.githubusercontent.com/yanyu03/DSH_GetAway/main/easy-to-play/one-click.sh | sh
  ```
- **macOS / Linux（国内清华镜像加速）**：
  ```sh
  curl -fsSL https://raw.githubusercontent.com/yanyu03/DSH_GetAway/main/easy-to-play/one-click.sh | sh -s -- --cn
  ```
- **Windows PowerShell**：
  ```powershell
  irm https://raw.githubusercontent.com/yanyu03/DSH_GetAway/main/easy-to-play/one-click.ps1 | iex
  ```
  > 国内镜像可在前加 `$env:AEGIS_USE_CN="1"; `。命令执行完后会打印一行 JSON（含 `install_dir`、`dsh_claimed`、`dashboard_url: http://127.0.0.1:8778/ui`），直接据此向用户回报即可。

## 安全铁律（严禁违背）
1. **先备份再改动**：修改任何用户原有配置文件（如 `~/.dsh/profiles/desktop/cordis.patch.yml`）前，必须先生成带时间戳的 `.bak` 备份。
2. **只新增、不劫持**：仅并列新增一个 `8778-Anty` 供应商，**严禁删除、覆盖或劫持**用户原有的默认模型、原有提示词规则或 `deepseek-account` 登录态。
3. **零外传密钥**：不打印、不上传、不把任何真实 API Key 写入仓库或日志；网关会自动从环境变量及本机已有客户端配置（`.env`、`~/.dsh/`、`~/.workbuddy/`、`~/.codex/`、`~/.config/opencode/`、`~/.cursor/`、`~/.claude/`）无损继承 `DEEPSEEK_API_KEY`。
4. **默认关 `CF_Trans`**：保持 `cf_trans_enabled = false`，默认直连官方端点，不配置任何外部第三方中转地址。

## 4 步自装配流程

### Step 1：安装依赖并自检（隔离 `.venv-easy`）
- **macOS / Linux**：
  ```sh
  sh easy-to-play/install.sh --cn --check-only
  ```
- **Windows PowerShell**：
  ```powershell
  powershell -ExecutionPolicy Bypass -File easy-to-play\install.ps1 -CnMirror -CheckOnly
  ```
确认输出 `passed`（全部用例通过）后再继续。

### Step 2：启动本地 `8778` 网关
- **macOS / Linux**：
  ```sh
  AEGIS_PORT=8778 .venv-easy/bin/uvicorn aegis_fastapi.app:app --host 127.0.0.1 --port 8778
  ```
- **Windows PowerShell**：
  ```powershell
  $env:AEGIS_PORT="8778"; .venv-easy\Scripts\uvicorn.exe aegis_fastapi.app:app --host 127.0.0.1 --port 8778
  ```

### Step 3：一键体检与零手工 MCP 自动接入（DSH / WorkBuddy / Cursor / Claude / Windsurf）
```sh
# 1. 跨平台自检（核对 Python / RuntimeFeel / 继承 Key 来源 / 已装客户端 / HTTP2）
PYTHONPATH=. .venv-easy/bin/python -m aegis_fastapi.config doctor --json

# 2. 预览并一键合并 MCP 配置（自动生成 .aegis.bak 备份，不改写其余 MCP Server，支持 --undo）
PYTHONPATH=. .venv-easy/bin/python -m aegis_fastapi.config claim-mcp --dry-run --json
PYTHONPATH=. .venv-easy/bin/python -m aegis_fastapi.config claim-mcp --json
```
同时可请求 `GET http://127.0.0.1:8778/gw/config` 与 `GET http://127.0.0.1:8778/gw/bootstrap` 核对实时配置与 `RuntimeFeel`。

### Step 4：在用户 DSH 配置中并列新增 `8778-Anty`（可选）
仅在征得用户确认并完成 `.bak` 备份后，在 `llm-pi-ai.config.providers` 下**追加**以下节点（不改动用户原有默认项）：

```yaml
      8778-Anty:
        displayName: 8778-Anty (本地治理底座 · 官方 V4.1-Flash)
        apiKeyEnv: DEEPSEEK_API_KEY
        api: openai-completions
        baseURL: http://127.0.0.1:8778/v1
        models:
          - id: dsh_official_test/deepseek-flash
            name: DeepSeek V4.1 Flash (8778-Anty)
            contextWindow: 128000
```

完成后向用户汇报：备份文件路径、`http://127.0.0.1:8778/health` 状态、以及随时可一键切回原版供应商的回退方式。
