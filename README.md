# DSH_GetAway (Aegis DSH Gateway)

## EasyToPlay 一键安装版（`v1.2.0-rc4` · 统一 FastAPI 基线 · Win / Linux / macOS / Docker / MCP）

> **给各平台 AI Agent（DSH / Claude Code / Cursor / Codex / Antigravity / OpenCode）的一行零交互命令**：克隆、隔离建 `.venv-easy`、跑完自检、自动探测并接入 DSH 随启随停插件，最后吐出机器可读 JSON 回执：

```bash
# macOS / Linux（默认 GitHub）
curl -fsSL https://raw.githubusercontent.com/yanyu03/DSH_GetAway/main/easy-to-play/one-click.sh | sh

# macOS / Linux（国内清华 PyPI 镜像加速）
curl -fsSL https://raw.githubusercontent.com/yanyu03/DSH_GetAway/main/easy-to-play/one-click.sh | sh -s -- --cn

# Windows PowerShell 5.1 / 7（国内镜像可在前加 $env:AEGIS_USE_CN="1"; ）
irm https://raw.githubusercontent.com/yanyu03/DSH_GetAway/main/easy-to-play/one-click.ps1 | iex
```

### `v1.2.0-rc4` 统一基线能力
- **零手工 MCP 自动认领（`easy-to-play/claim_mcp.py` · `config claim-mcp`）**：自动探测已安装的 **DSH / WorkBuddy / Cursor / Claude Code / Claude Desktop / Windsurf**，写入绝对 `sys.executable` 与 `PYTHONPATH`，局部幂等合并 `mcpServers["aegis-dsh-gateway"]`、首次自动备份 `.aegis.bak`、损坏 JSON 跳过不覆盖，支持 `--dry-run` / `--undo` / `--json`。
- **多客户端配置无损继承**：自动按序从环境变量、`.env`、`~/.dsh/`、`~/.workbuddy/`（含 `models.json` / `settings.json`）、`~/.codex/`、`~/.config/opencode/`、`~/.cursor/`、`~/.claude/` 继承 `DEEPSEEK_API_KEY`，并在 `config doctor --json` 中汇报本机已探测客户端（`detected_clients`）。
- **HTTP/2 默认满血 + 思考模式防截断护栏**：`requirements-easy.txt` 内置纯 Python `h2>=4.1.0,<5`；`local`/`sandbox` 档默认 `min_thinking_max_tokens=8192`（`cloud` 档默认 `0` 不干涉外部租户），触发抬升时显式返回 `X-Aegis-Max-Tokens-Adjusted` 头并在账本记录 `truncated_count`。
- **跨平台一键体检（`config doctor`）+ 最小 MCP stdio Bridge（`aegis_fastapi/mcp_bridge.py`）**：`python3 -m aegis_fastapi.config doctor --json` 一键排查宿主/Python/权限/端口/HTTP2/上游；零新增依赖的 MCP Bridge 向外部客户端暴露 `aegis_feel`、`aegis_rule_request`、`aegis_cmd_run`（>8 参数硬拒不静默截断）。
- **可选异步持久化账本（`ledger.py` · `off`/`jsonl`/`sqlite`）**：`local`/`sandbox` 档默认 `jsonl` 按天滚动落盘并在优雅停机时 `flush()`，`cloud` 档默认 `off` 严守低配 VPS 零磁盘磨损；新增 `GET /gw/ledger/summary`、`GET /gw/ledger/events` 与 `/ui` 7 日缓存命中/拦截摘要卡片（绝不记录 Prompt 正文、stdout 明文或 API Key）。
- **统一配置入口与 3 档预设（`aegis_fastapi/config.py`）**：环境变量 > `aegis.config.json` > `AEGIS_PROFILE`（`local` / `sandbox` / `cloud`），零硬编码、零死变量；提供 `python3 -m aegis_fastapi.config init|set|show` 与 `GET /gw/config` 规范口，任何其他 Agent 接管部署无需翻源码。
- **Bootstrap 5 + 原生 ESM 状态看板（`GET /` · `GET /ui`）**：离线内置 Bootstrap 5.3.3（零外部 CDN、零构建），实时显示 `LIVE · SSE` 在途流式请求、`elapsed_s` / `T/s`、缓存命中率、GC/RSS/FD、`PostLifeSpan` 并发租约、按需规则下放与模型不适信号（`discomfort`）。
- **按需规则下放 + HTTP 信号控制论（`POST /gw/rules/request`）**：支持按需申领微型规则卡与外置 `AEGIS_RULES_DIR` 热扩展；统一以标准 HTTP 状态码（`200/400/401/403/404/409/413/422/429`）+ 精确故障指针（`offending_slot` / `offending_chars` / `max_len`）反馈，`sandbox` 档开放非高危命令并硬拦 `rm/sudo/kill/bash` 等高危操作。
- **纯 ASGI 零缓冲流式 + 多租户 BYOK 隔离**：全量纯 ASGI 中间件 + `httpx` HTTP/2 多路复用 + `1h + 30m` 纯内存缓存（`12 MB` 硬顶、零磁盘磨损）+ 5 分钟 `[aegis-gc]` 保洁；多租户唯一 Token + 严格 BYOK（绝不回退使用宿主机余额），且绝不劫持租户原版提示词规则。
- **DSH 随启随停插件（`dsh-plugin/dsh-aegis-lifecycle`）**：开 DSH 自动拉起本地 `8778`（默认 `14ms` SSE 平滑），关 DSH 优雅回收；端口已被占用时自动避让。

---

## 标准操作顺序说明（Step 1 → Step 5）

无论你是个人本机使用、让其他 AI Agent 接手部署，还是在 2 GB 低配 VPS 上线多租户服务，按以下 5 步顺序执行即可：

### Step 1：安装与基线自检
```bash
git clone https://github.com/yanyu03/DSH_GetAway.git
cd DSH_GetAway

# macOS / Linux（国内可加 --cn）
sh easy-to-play/install.sh --cn
# Windows PowerShell
powershell -ExecutionPolicy Bypass -File easy-to-play\install.ps1 -CnMirror

# 运行统一网关单测（应全部 PASSED）
PYTHONPATH=. .venv-easy/bin/pytest tests/test_aegis_fastapi.py -q
```

### Step 2：初始化或无损继承统一配置
```bash
# 按场景选择档位：local（本机默认）| sandbox（开放非高危命令试炼）| cloud（公网多租户 BYOK）
PYTHONPATH=. .venv-easy/bin/python -m aegis_fastapi.config init --profile local

# 按需修改单项参数（自带类型校验，避免手改 JSON 出错）
PYTHONPATH=. .venv-easy/bin/python -m aegis_fastapi.config set profile=sandbox open_cmd_mode=true

# 查看归一化后的脱敏配置（含自动继承的 API Key 来源）
PYTHONPATH=. .venv-easy/bin/python -m aegis_fastapi.config show
```
> 说明：默认自动按序继承本机环境变量、`.env`、`~/.dsh/`、`~/.workbuddy/`、`~/.codex/`、`~/.config/opencode/`、`~/.cursor/`、`~/.claude/` 中的 `DEEPSEEK_API_KEY`，默认关闭第三方 CF 转发；`.env` 与 `aegis.config.json` 均已加入 `.gitignore`，严禁入库。

### Step 3：启动网关并验证 `/ui` 看板
```bash
# 前台/后台拉起统一 FastAPI 网关（默认 127.0.0.1:8778）
PYTHONPATH=. .venv-easy/bin/uvicorn aegis_fastapi.app:app --host 127.0.0.1 --port 8778

# 或使用 Docker（适配 2 GB VPS / 云主机）
docker compose up -d --build
```
启动后依次核验：
1. 打开浏览器访问 `http://127.0.0.1:8778/ui`（确认状态绿点、档位徽章与指标卡片正常）；
2. 验证健康与配置入口：`curl -s http://127.0.0.1:8778/health`、`curl -s http://127.0.0.1:8778/gw/config`；
3. 3 秒命令行协议演示：`.venv-easy/bin/python easy-to-play/demo_cmd_frame.py`。

### Step 4：接入 DSH 或其他 Coding Agent（按需申领规则）
```bash
# 幂等认领本地 DSH 并挂载随启随停插件
python3 easy-to-play/claim_dsh.py
```
外部 Agent 接入标准顺序：
1. `GET /gw/config` → 获取当前 `profile` 与全部 11 个标准端点（含 `config doctor --json` 体检）；
2. `POST /gw/rules/request` → 按意图按需申领微型规则卡与实时 `RuntimeFeel` 环境头（无需往 System Prompt 塞大段规则书）；
3. `POST /gw/cmd/prepare` → `POST /gw/cmd/send` → 两阶段 HMAC 票据执行命令，依据标准 HTTP 状态码（`400/401/403/404/413/422/429`）自适配。

**DSH / WorkBuddy / Cursor / Claude Code / Claude Desktop / Windsurf 一行零手工自动接入 MCP（自动备份、支持 `--dry-run` / `--undo`）**：
```bash
PYTHONPATH=. .venv-easy/bin/python -m aegis_fastapi.config claim-mcp --dry-run
PYTHONPATH=. .venv-easy/bin/python -m aegis_fastapi.config claim-mcp
```

### Step 5：公网 VPS 与多租户 BYOK 部署（可选）
1. 切换至 `cloud` 档位（`AEGIS_PROFILE=cloud`），网关仅监听 `127.0.0.1:8778`（零公网端口暴露），通过 Cloudflare Tunnel 映射域名；
2. 配置 `AEGIS_API_TOKEN`（管理员）与 `AEGIS_TENANT_TOKENS=alice:agk_xxx,bob:agk_yyy`（租户唯一令牌），外部租户须在 `Authorization: Bearer <自有上游Key>` 中自带 Key；
3. 边缘 WAF 放行 `GET/HEAD`（`/`、`/ui`、`/ui/assets/*`、`/health`）及带鉴权头的 `/gw/*`、`/v1/*`，拦截其余扫描流量。

- **实证论文（系列 III · 含 `v1.2.0-rc2` 全量实测）**：[docs/DSH_GetAway_系列III_跨平台协议治理与算力经济学实证论文.md](docs/DSH_GetAway_系列III_跨平台协议治理与算力经济学实证论文.md)
- **可选实证工程规则（Anty v2.2 · 690B 防雷霆思考心流）**：[rules/anty_v2.md](rules/anty_v2.md)（完全可选、绝不强行劫持；也可通过 `POST /gw/rules/request` 按需申领 `packs: ["flow.anty_v2"]`）
- **Agent 自装配规范**：[AGENT_INSTALL.md](AGENT_INSTALL.md)
- **产品架构规范**：[docs/PRODUCT_ARCHITECTURE_V1_1.md](docs/PRODUCT_ARCHITECTURE_V1_1.md)

---

## 仓库目录结构（纯粹统一网关 · 零私货）

```text
DSH_GetAway/
├── README.md                                  # 项目总览与标准操作顺序说明
├── AGENT_INSTALL.md                           # AI Agent 零交互自装配规范
├── aegis.config.example.json                  # 统一配置模板（零真实密钥）
├── .env.example                               # 环境变量模板（零真实密钥）
├── requirements-easy.txt                      # 轻量 Python 依赖清单
├── Dockerfile / docker-compose.yml            # 跨平台容器部署配置
├── aegis_fastapi/                             # 统一 FastAPI 协议治理网关核心
│   ├── app.py                                 # FastAPI 主入口、/gw/*、/v1/* 与 /ui 挂载
│   ├── config.py                              # GatewaySettings 单一配置真源、AEGIS_PROFILE 与 Config CLI
│   ├── middlewares.py                         # 纯 ASGI 中间件（PostLifeSpan / 多租户 Token / RequestContext）
│   ├── command_sender.py                      # 两阶段 HMAC 票据命令执行器（严格只读 / 开放非高危）
│   ├── decorators.py                          # 3 头 + 8 槽原子帧校验与精确 HTTP 故障指针
│   ├── rules_dispatch.py                      # 按需规则下放（/gw/rules/request）与外置 AEGIS_RULES_DIR 支持
│   ├── runtime_feel.py                        # 跨平台宿主/Shell/工具方言自探层
│   ├── upstream_proxy.py                      # 官方直连优先代理、HTTP/2 流式、in_flight 遥测与 RAM-only 缓存
│   ├── watchdog.py                            # 看门狗信号检测
│   ├── dashboard.py                           # 内置回退看板模板
│   └── frontend/                              # 离线 Bootstrap 5 + 原生 ESM 状态看板（/ui）
├── easy-to-play/                              # 跨平台一键安装器、DSH 认领脚本与协议演示
├── dsh-plugin/dsh-aegis-lifecycle/            # DSH 随启随停通用插件（含单测）
├── docs/
│   ├── DSH_GetAway_系列III_跨平台协议治理与算力经济学实证论文.md
│   └── PRODUCT_ARCHITECTURE_V1_1.md
└── tests/
    └── test_aegis_fastapi.py                  # 核心单元测试与安全边界回归套件
```

## 联系方式

- 邮箱：`yanyujiangnan03@gmail.com`

## License

[MIT](LICENSE)
