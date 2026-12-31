# DSH_GetAway (Aegis DSH Gateway)

## EasyToPlay 一键安装版（`v1.2.0-rc2` · 统一 FastAPI 基线 · Win / Linux / macOS / Docker）

> **给各平台 AI Agent（DSH / Claude Code / Cursor / Codex / Antigravity / OpenCode）的一行零交互命令**：克隆、隔离建 `.venv-easy`、跑完自检、自动探测并接入 DSH 随启随停插件，最后吐出机器可读 JSON 回执：

```bash
# macOS / Linux（默认 GitHub）
curl -fsSL https://raw.githubusercontent.com/yanyu03/DSH_GetAway/main/easy-to-play/one-click.sh | sh

# macOS / Linux（国内清华 PyPI 镜像加速）
curl -fsSL https://raw.githubusercontent.com/yanyu03/DSH_GetAway/main/easy-to-play/one-click.sh | sh -s -- --cn

# Windows PowerShell 5.1 / 7（国内镜像可在前加 $env:AEGIS_USE_CN="1"; ）
irm https://raw.githubusercontent.com/yanyu03/DSH_GetAway/main/easy-to-play/one-click.ps1 | iex
```

### `v1.2.0-rc2` 统一基线能力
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
> 说明：默认自动继承本机环境变量或 `~/.dsh/.env` 中的 `DEEPSEEK_API_KEY`，默认关闭第三方 CF 转发；`.env` 与 `aegis.config.json` 均已加入 `.gitignore`，严禁入库。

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
1. `GET /gw/config` → 获取当前 `profile` 与全部 9 个标准端点；
2. `POST /gw/rules/request` → 按意图按需申领微型规则卡与实时 `RuntimeFeel` 环境头（无需往 System Prompt 塞大段规则书）；
3. `POST /gw/cmd/prepare` → `POST /gw/cmd/send` → 两阶段 HMAC 票据执行命令，依据标准 HTTP 状态码（`400/401/403/404/413/422/429`）自适配。

### Step 5：公网 VPS 与多租户 BYOK 部署（可选）
1. 切换至 `cloud` 档位（`AEGIS_PROFILE=cloud`），网关仅监听 `127.0.0.1:8778`（零公网端口暴露），通过 Cloudflare Tunnel 映射域名；
2. 配置 `AEGIS_API_TOKEN`（管理员）与 `AEGIS_TENANT_TOKENS=alice:agk_xxx,bob:agk_yyy`（租户唯一令牌），外部租户须在 `Authorization: Bearer <自有上游Key>` 中自带 Key；
3. 边缘 WAF 放行 `GET/HEAD`（`/`、`/ui`、`/ui/assets/*`、`/health`）及带鉴权头的 `/gw/*`、`/v1/*`，拦截其余扫描流量。

- Agent 自装配规范：[AGENT_INSTALL.md](AGENT_INSTALL.md) · 架构文档：[docs/PRODUCT_ARCHITECTURE_V1_1.md](docs/PRODUCT_ARCHITECTURE_V1_1.md) · 进阶治理规范：[docs/GETTING_STARTED_AND_NOTICE.md](docs/GETTING_STARTED_AND_NOTICE.md)

---

## 项目简介

**DSH_GetAway（Aegis DSH Gateway）** 是一套面向本地 Coding Agent（DeepSeek Harness / OpenAI 兼容客户端）的**本地优先治理网关、可观测性与多供应商前哨编排框架**。

在不改动上游模型权重与服务商服务端配置的前提下，通过**“剥离客户端冗长预设 + 本地治理网关”**双层协同，实现低内耗、高缓存命中、严守红线的工程级自主执行：

- **KV-Cache 护盾（`GW-MACRO v2`）**：在 `>32K` 长上下文下严禁切换 `thinking` 模式以防缓存雪崩，实测长期缓存命中率 **97%–98%**。
- **免默写正向信号**：后置检测思考/输出膨胀（`out >= 6000` 或 `reasoning >= 4500`），仅在下一跳工具结果末尾追加零前缀破坏的轻反馈，显著压制“脑内先默写整份代码”的病理。
- **默认只读 + 按任务动态分配规则**：所有工具与调度口默认 `read_only=true`，规则与工具列表按任务类型最小化裁剪（`POST /api/v1/agent/policy`）。
- **加密根级看门狗（`gw_watchdog.py`）**：工具执行前强制拦截越权/破坏性命令/BSD 陷阱/机密读取，返回标准 `WD-E101..WD-E403` 错误码与一步自救指引（详见 [docs/WD_MANUAL.md](docs/WD_MANUAL.md)）。
- **热加载精简模式矩阵（`presets/*.md`）**：内置 `anty` / `standard` / `chat` / `cordis` / `raw` 5 款模式，修改即热生效、零重启。实测将 10K 冗长官方预设净化为 `anty` 后：
  - 平均思考长度 **-60.6%**（`4,298 → 1,692` 字）
  - 最长思考峰值 **-76.9%**（`51,659 → 11,929` 字）
  - 自我怀疑拉扯密度 **-63.4%**（`9.28 → 3.40` 次/步）
  - 中途废话播报 **-100%**（`176 → 0` 步），工具并发密度提升至 **1.75 工具/步**
- **双供应商并发前哨（`POST /api/v1/agent/outpost`）**：一条请求并发打向两家独立上游供应商（`cloud` + `comd`），按角色分工与交叉验真。
- **全链路白盒遥测与 Session 解剖**：支持 Agent 自研只读看门狗心跳上报并自动序列化为 `RESEARCH_DIGEST.md`，内置本地 Session 录制与 `.zip`/`.jsonl`/`.zstd` 只读解剖。

---

## 目录结构

```text
DSH_GetAway/
├── README.md                          # 项目总览与门槛声明
├── API.md                             # 标准化 REST API 契约（/api/v1/* + 兼容映射）
├── config.py                          # 统一环境变量配置与 OpenAPI 3.0.3 生成器
├── .env.example                       # 环境变量模板（零真实密钥）
├── gateway/
│   ├── server.py                      # 标准化 HTTP 网关主入口
│   ├── macro_controller.py            # GW-MACRO v2（KV-Cache 护盾、免默写信号、溢出截流）
│   ├── gw_watchdog.py                 # 加密看门狗与 WD-E* 执法引擎
│   ├── auto_relief.py                 # 三档前向泄压（250K / 320K / 460K 四柱检查点）
│   ├── gw_tools.py                    # 受控工具链、按需策略、Xcode 调度、双前哨并发
│   ├── dsh_telemetry.py               # 自研看门狗准入与结构化研究摘要序列化
│   └── session_recorder.py            # 本地 Session 录制、病理打标与只读解剖器
├── presets/                           # 5 款热加载提示词（anty / standard / chat / cordis / raw）
├── dsh-presets/                       # DSH 桌面端 Anty 净化规则库（含一键安全安装/回滚脚本）
├── docs/
│   ├── GETTING_STARTED_AND_NOTICE.md  # 入门须知、网关规范与新手须知（必读）
│   ├── WD_MANUAL.md                   # 看门狗错误码公开说明书
│   ├── XCODE_NORM.md                  # Xcode / Metal / Swift 受控调度规范
│   └── DSH_WATCHDOG_CHARTER.md        # 自研看门狗准入与 Session 呈报规范
└── tests/
    └── test_gateway_std.py            # 离线自检套件与零敏感串/路径脱敏门禁
```

---

## 快速启动（进阶用户）

```bash
git clone https://github.com/yanyu03/DSH_GetAway.git
cd DSH_GetAway
cp .env.example .env
# 在 .env 中填入你自己的上游 API Key（严禁提交 .env）

# 1. 运行离线自检与敏感串零泄露门禁
python3 tests/test_gateway_std.py

# 2. 启动本地治理网关（默认 127.0.0.1:8799）
python3 gateway/server.py

# 3. 验证健康状态与 OpenAPI 契约
curl -s http://127.0.0.1:8799/health | jq .
curl -s http://127.0.0.1:8799/api/v1/openapi.json | jq '.paths | keys'
```

- 完整接口契约：[API.md](API.md)
- 必读入门与规范：[docs/GETTING_STARTED_AND_NOTICE.md](docs/GETTING_STARTED_AND_NOTICE.md)
- 项目现状与 PR 审阅说明：[docs/PR_SUBMISSION_AND_HONEST_STATUS.md](docs/PR_SUBMISSION_AND_HONEST_STATUS.md)

## 联系方式

- 邮箱：`yanyujiangnan03@gmail.com`

## License

[MIT](LICENSE)
