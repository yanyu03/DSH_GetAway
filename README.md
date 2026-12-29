# DSH_GetAway (Aegis DSH Gateway)

## EasyToPlay 一键安装版（`v1.0.0-beta` · Win / Linux / macOS / Docker）

想 30 秒体验**跨平台、零本机绑定、无多余工具**的本地治理底座（内置跨平台 `RuntimeFeel` + `LocalCommandSender` 3 头 8 槽序列化拼装 + `PostLifeSpan` 2→8 慢启动限流与 `401/422/429/403/400` 严格分层，兼容 DeepSeek / 阿里云百炼 / 腾讯云混元）：

```bash
# macOS / Linux（国内建议加 --cn 走清华源）
sh easy-to-play/install.sh --cn

# Windows PowerShell 5.1 / 7（国内建议加 -CnMirror）
powershell -ExecutionPolicy Bypass -File easy-to-play\install.ps1 -CnMirror

# Docker 一键拉起（适配腾讯云 Lighthouse / 阿里云计算巢）
docker compose up -d --build
```

启动后可另开终端运行 3 秒全链路演示脚本，直观验证 `RuntimeFeel` → 3 头 8 槽拼装 → 冷启动 2 并发 `429` → 回收扩容 `2→4` → 重放 `422` / 缺票 `401` / 裸命令 `403`：

```bash
.venv-easy/bin/python easy-to-play/demo_cmd_frame.py   # Windows: .venv-easy\Scripts\python.exe easy-to-play\demo_cmd_frame.py
```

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
