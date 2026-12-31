# DSH_GetAway (Aegis DSH Gateway)

## EasyToPlay 一键安装版（`v1.2.0-rc1` · Win / Linux / macOS / Docker / AI 命令行直装）

> **给各平台 AI Agent（DSH / Claude Code / Cursor / Codex / Antigravity / OpenCode）的一行零交互命令**：克隆、隔离建 `.venv-easy`、跑完自检、自动探测并接入 DSH 随启随停插件，最后吐出机器可读 JSON 回执：

```bash
# macOS / Linux（默认 GitHub）
curl -fsSL https://raw.githubusercontent.com/yanyu03/DSH_GetAway/main/easy-to-play/one-click.sh | sh

# macOS / Linux（国内清华 PyPI 镜像加速）
curl -fsSL https://raw.githubusercontent.com/yanyu03/DSH_GetAway/main/easy-to-play/one-click.sh | sh -s -- --cn

# Windows PowerShell 5.1 / 7（国内镜像可在前加 $env:AEGIS_USE_CN="1"; ）
irm https://raw.githubusercontent.com/yanyu03/DSH_GetAway/main/easy-to-play/one-click.ps1 | iex
```

已克隆到本地时，也可手动安装或 Docker 拉起：

```bash
sh easy-to-play/install.sh --cn                  # macOS / Linux
powershell -ExecutionPolicy Bypass -File easy-to-play\install.ps1 -CnMirror  # Windows
python3 easy-to-play/claim_dsh.py                # 一键幂等认领 DSH + 随启随停插件
docker compose up -d --build                     # Docker（适配腾讯云 / 阿里云 / 2GB VPS）
```

### `v1.2.0-rc1` 核心亮点
- **内置零依赖单页状态看板（`GET /` · `GET /ui`）**：打开 `http://127.0.0.1:8778/ui` 即看实时缓存命中率、吞吐 `T/s`、GC/RSS/FD、并发租约与已配置供应商（公网启用 `AEGIS_API_TOKEN` 时自动弹出 Token 验证，Token 仅存浏览器 `sessionStorage`）。
- **DSH 随启随停插件（`dsh-plugin/dsh-aegis-lifecycle`）**：开 DSH 自动拉起本地 `8778`（默认 `14ms` SSE 平滑节拍），关 DSH 优雅 `SIGTERM` 回收；若端口已有外部进程则自动避让、绝不误杀。
- **纯 ASGI 零缓冲流式引擎**：全量替换 `BaseHTTPMiddleware` 为纯 ASGI 中间件 + `httpx` HTTP/2 多路复用（`h2`）+ 零拷贝 SSE 透传 + `uvloop`/`httptools`；内置 `1h + 30m` 二次激活宽限纯内存缓存（`12 MB` 硬顶、零磁盘磨损）与 5 分钟 `[aegis-gc]` 保洁循环。
- **多租户唯一 API Key + 严格 BYOK 隔离**：配置 `AEGIS_TENANT_TOKENS=alice:agk_xxx,bob:agk_yyy` 后，租户通过 `X-Aegis-Token` 鉴权并在 `Authorization: Bearer <自有上游Key>` 携带自己的上游 Key；外部租户严禁回退使用宿主机余额（缺 Key 返回 `401 TENANT_UPSTREAM_KEY_REQUIRED`），会话配额与缓存按 `tenant_id` 强隔离，且完全不篡改租户原有提示词规则。
- **3 秒命令行协议演示**：
  ```bash
  .venv-easy/bin/python easy-to-play/demo_cmd_frame.py   # Windows: .venv-easy\Scripts\python.exe easy-to-play\demo_cmd_frame.py
  ```
- Agent 自装配规范：[AGENT_INSTALL.md](AGENT_INSTALL.md) · 架构文档：[docs/PRODUCT_ARCHITECTURE_V1_1.md](docs/PRODUCT_ARCHITECTURE_V1_1.md)

---

> **⚠️ 完整网关版门槛声明（非新手向 / Not for Beginners）**
>
> **本项目不是开箱即用的“一键图形化工具”，不面向零基础新手。**  
> 在使用前，请确认你具备以下前置能力：
> 1. 熟练使用命令行终端（`zsh` / `bash`、`curl`、`jq`、`git`）与环境变量配置；
> 2. 理解本地 HTTP 反向代理、OpenAI 兼容 `/v1/chat/completions` 协议与 KV-Cache 前缀缓存原理；
> 3. 能够独立阅读 Python 3.12 源码、管理 API Key 安全边界（`.env` 绝不入库）并在异常时自行排查日志；
> 4. 理解并认同**“默认只读 + 最小权限 + 底层看门狗硬兜底”**的 Agent 治理理念。
>
> 完整门槛说明、网关七大规范与进阶上手流程请先阅读：**[入门须知、网关规范与新手须知](docs/GETTING_STARTED_AND_NOTICE.md)**。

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
