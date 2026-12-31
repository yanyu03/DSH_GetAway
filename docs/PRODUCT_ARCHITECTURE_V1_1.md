# DSH_GetAway 产品化架构说明（`v1.1.0-easy` / `8778-Anty`）

> **核心原则：零侵入、不劫持原版规则、默认直连官方、零内置外部中转接口。**

---

## 一、产品定位与核心形态

**DSH_GetAway（`v1.1.0-easy`）** 是面向个人开发者与中小研发团队的**跨平台（Windows / Linux / macOS）本地 AI Agent 治理底座**。

面向普通用户的标准接入形态为本机 **`8778-Anty`** 并列供应商模式：
- **不劫持客户端规则**：默认不重写、不删改用户原版 DSH（`standard` / `cordis` / `ptc` / `minimal`）的原始 System Prompt，避免破坏客户端工具契约；
- **不抢占已有账号**：保留用户原有的官方登录账号与配置原封不动，仅并列新增一个可随时切换的 **`8778-Anty`** 供应商；
- **网关默认启用 Anty 外部治理态**：
  1. 默认模型为官方 **`deepseek-flash`（DeepSeek-V4.1-Flash）**，默认开启思考模式（`thinking: {"type": "enabled"}`、`reasoning_effort: "high"`）；
  2. 内置跨平台 **`RuntimeFeel`**（自动识别 OS / Shell / BSD-GNU 方言）；
  3. 内置 **`LocalCommandSender`**（3 头 + 8 槽原子序列化命令帧、`shell=False`、自描述 `400 cmd_frame_guide`，原版客户端零改提示词 1 步适应）；
  4. 内置 **`PostLifeSpan`**（冷启动 2 并发 → 按生命周期回收平滑扩容至 8 并发，`401/422/429/403/400` 严格状态码分层）与 **`EasyWatchdog`**（截断与空转预警）；
  5. 客户端深度提示词瘦身（`dsh-presets/anty`）作为**可选显式开关（Opt-in）**，需要进一步压低 60%–83% Token 时由用户主动开启。

---

## 二、账号与 API 继承规则（后置判断机制）

网关启动后按以下优先级执行**只读后置判断**，不会要求用户重复输入已有凭据，也绝不外传或落盘明文密钥：

1. **优先识别本机已就绪配置**：
   - 若用户本机已配置并登录好本地环境变量或 DSH 配置目录（`DEEPSEEK_API_KEY`、工作区 `.env`、`~/.dsh/.env`、`~/.dsh/gateway/cloud-gw.env`），网关优先继承本机已生效的官方配置（并自动过滤 `your_*_here` 等模板占位符）。
   - 若用户使用的是 DSH 客户端内置的 `deepseek-account` 私有登录态，网关保持其原样独立运行，不窃取、不代理私有登录会话。
2. **自带 API Key 与多云兼容**：
   - 用户可在 `aegis.config.json` 或 `.env` 中自由填写自己的 DeepSeek 官方 Key，或切换为任意 OpenAI 兼容端点（如阿里云百炼、腾讯云混元等）。

---

## 三、`CF_Trans` 第三方转发策略与外部接口零内置声明

为满足部分用户接入第三方供应商或自建加速通道的需求，网关保留了可选的 **`CF_Trans`** 转发配置项，但严格遵守以下边界：

1. **默认关闭**：`cf_trans_enabled`（兼容环境变量 `AEGIS_CF_TRANS_ENABLED` / `AEGIS_CF_RELAY_ENABLED`）默认恒为 **`false`**，所有请求默认直连官方端点（`https://api.deepseek.com/v1`）。
2. **用户自部署原则**：若用户希望走 Cloudflare Worker 或自定义反向代理转发第三方供应商，需自行部署转发节点并在 `aegis.config.json` 中显式开启 `cf_trans_enabled: true`、填写自己的 `cf_trans_base_url` 且为对应供应商标记 `via_cf: true`。
3. **零外部接口声明**：**本项目开源仓库与默认安装包不提供、不内置、不绑定任何公共或私人外部转发接口**（包括作者个人测试环境部署的云端网关节点——因版本尚未同步，绝不纳入默认发布配置），确保每一台部署机的数据链路 100% 透明可控。

---

## 四、一键认领与接口总览（默认端口 `8778`）

| 路由 | 作用 |
|---|---|
| `GET /health` | 网关健康状态、默认供应商、`CF_Trans` 状态、`RuntimeFeel` 与 `PostLifeSpan` 快照 |
| `GET /gw/bootstrap` | **Agent 自动认领清单**：供 DSH Agent 一次读取即完成 `8778-Anty` 配置对接 |
| `GET /gw/providers` | 当前生效的供应商列表与 `CF_Trans` 开关状态 |
| `GET /gw/feel` | 跨平台宿主环境与 Shell 方言实时探针 |
| `GET /gw/cmd/status` | `LocalCommandSender` 与 `PostLifeSpan` 并发租约实时统计 |
| `POST /gw/cmd/prepare` | Stage 1：3 头 + 8 槽原子校验与一次性票据签发（格式错附带 `cmd_frame_guide`） |
| `POST /gw/cmd/send` | Stage 2：凭票据独占执行并按生命周期回收租约 |
| `POST /v1/chat/completions` | OpenAI 兼容透明代理（默认直连官方 `deepseek-flash` + 默认思考） |
| `GET /gw/telemetry` | 实时 Token、KV-Cache 命中率与换窗建议统计 |
| `GET /` · `GET /ui` | 内置零依赖单页状态看板（支持 `AEGIS_API_TOKEN` 会话级验证） |
| `GET /v1/models` | OpenAI 兼容模型发现列表 |

---

## 5. `v1.2.0-rc1` 产品化与多租户容灾演进

1. **纯 ASGI 零包装流式与 HTTP/2 多路复用**：
   - `RequestContextMiddleware`、`ApiTokenAuthMiddleware`、`PostLifeSpanMiddleware` 全部重构为纯 ASGI 中间件，消除 `BaseHTTPMiddleware` 对 SSE 的多层任务组包装；
   - 上游启用 `httpx.AsyncClient(http2=True)` 300s 长连接池；VPS 裸模式（`AEGIS_SSE_PACE_MS=0`）走零拷贝原始字节透传，本地平滑模式（如 `AEGIS_SSE_PACE_MS=14`）平滑跨洋微抖动。
2. **多租户唯一网关 Key + 严格 BYOK 隔离**：
   - 通过 `AEGIS_TENANT_TOKENS="tenantA:agk_xxx,tenantB:agk_yyy"` 为每个租户颁发唯一网关 Key（`X-Aegis-Token`）；
   - 外部租户强制 BYOK（`Authorization: Bearer <租户自有上游Key>`），严禁回退使用宿主机 `.env` 密钥（缺 Key 返回 `401 TENANT_UPSTREAM_KEY_REQUIRED`）；
   - 会话配额与内存缓存均按 `tenant_id` 隔离，`/v1/chat/completions` 全量纳入 `PostLifeSpan`（全局 `10 req/min` + 多租户并发锁 `10` + 断连 `finally` 归还租约），且不篡改租户客户端原有系统规则。
3. **零磁盘磨损内存缓存与 GC 治理**：
   - `BoundedTTLCache` 纯内存 LRU（硬顶 `12 MB / 256` 条），实行 **`1h` 热窗 + `30m` 二次激活宽限**（`5400s` 无二次激活自动硬删）；
   - FastAPI `lifespan` 启动时调优 GC 阈值至 `[1200, 15, 15]`，每 5 分钟执行一次 `[aegis-gc]` 保洁并清理空闲会话与过期缓存，停机时优雅关闭 `httpx` 连接池。
4. **AI 友好一键安装与 DSH 随启随停**：
   - 提供 `easy-to-play/one-click.sh`（macOS/Linux）与 `easy-to-play/one-click.ps1`（Windows）单行非交互安装器，结尾输出机器可读 JSON 回执；
   - 提供 `dsh-plugin/dsh-aegis-lifecycle` 零依赖插件与 `easy-to-play/claim_dsh.py` 幂等认领脚本，实现 DSH 随启随停且绝不误杀外部已运行网关。

