# 入门须知、网关规范与新手须知（必读）

> **一句话定位**：`DSH_GetAway` 是为**重度终端/Agent 工程玩家**打造的本地治理网关，**不是面向零基础新手的消费级软件**。

---

## 一、新手须知与使用门槛（劝退说明）

在决定部署本网关之前，请先诚实对照以下 5 条门槛：

1. **无图形化安装器**：全程通过终端（`zsh`/`bash`）、配置文件（`.env` / `presets/*.md`）与本地 HTTP JSON 接口交互；没有“下一步”向导。
2. **必须自备上游 API 密钥并自负额度管理**：本仓库**不包含任何 API Key、凭证或中转服务**，你需要自行在 `.env` 中配置上游供应商密钥，并理解 Token 计费与 KV-Cache 机制。
3. **默认只读不是 Bug，是设计**：所有工具调度（含 Xcode/Metal 构建）默认处于 `read_only=true`，未显式授权 `"allow_write": true` 的写盘/构建请求会直接返回 `HTTP 403`。如果你不理解为什么需要最小权限边界，不建议使用。
4. **macOS/BSD 优先调优**：内置终端规范、Xcode 调度与部分硬件观测工具基于 macOS (`zsh` + BSD 工具链 + Python 3.12 + Node 24) 实测打磨；Linux 用户可复用核心治理与遥测模块，但需自行屏蔽 macOS 专属调度口。
5. **高危系统操作责任自负**：本网关内置红线严禁触碰 `/System/`、EFI、系统驱动二进制与未授权提权；若你自行关闭看门狗或强行对系统核心目录执行 `sudo`，后果由操作者自行承担。

---

## 二、网关核心设计规范（7 条铁律）

1. **接口默认只读（Read-Only by Default）**  
   所有 `/api/v1/agent/*` 与 `/api/v1/telemetry/*` 接口默认仅开放只读观测；写盘/编译必须显式声明 `allow_write=true` 且路径经 `realpath` 严格限定在 `AEGIS_WORKSPACE_ROOT` 或 `$TMPDIR` 内。
2. **规则按任务最小化分配（Task-Scoped Policy）**  
   拒绝把 10K 冗长教条硬塞进每一次请求。通过 `POST /api/v1/agent/policy` 按任务类型（`anty` / `standard` / `chat` / `cordis` / `raw` / `python` / `xcode`）动态裁剪提示词与工具子集，把约束下沉到工具 Schema 与底层看门狗。
3. **前缀不可变与 KV-Cache 护盾**  
   长上下文（`>32K tokens`）期间严禁中途切换 `thinking` 开关或篡改历史前缀，所有动态提醒与泄压信号只允许追加在最新一条工具结果尾部，确保长期缓存命中率稳定在 95%–98%+。
4. **要信号给信号，不靠说教靠反馈**  
   不粗暴关闭深度思考；当后置观测到“脑内默写/思考膨胀”时，在下一跳工具结果尾部给出简短正向信号，引导模型直接落盘/调工具获取真实编译或运行反馈。
5. **加密看门狗底层兜底（`WD-E*`）**  
   看门狗规则库（`.wd-vault.enc`）运行时自动以 `0o600` 权限生成于本地状态目录，默认对模型不可读；拦截时返回结构化错误码（详见 [WD_MANUAL.md](WD_MANUAL.md)）与 `direct_fix`，模型按指引一步纠偏即可继续。
6. **三档前向泄压（250K / 320K / 460K）**  
   在上下文撞穿 500K 红线前分级收紧工具输出并引导生成四柱交接检查点（`CHECKPOINT.md`）；**前任交接文档应设为只读（`chmod 444`），严禁新会话篡改前任约束**。
7. **隐私与脱敏底线**  
   遥测心跳自动将 `token`/`secret`/`password`/`api_key` 脱敏为 `[REDACTED]`；任何二次开发在 `git commit` 前必须通过 `python3 tests/test_gateway_std.py` 敏感串零泄露门禁。

---

## 三、10 分钟进阶上手步骤

### 步骤 1：准备环境
确认本机已安装：
- `python3`（推荐 3.12+）
- `curl`、`jq`、`git`
- （可选）`node` v24+（用于零依赖原地解码 `.v4.jsonl.zstd` 会话）
- （可选，macOS）Xcode 16+（用于 `/api/v1/agent/xcode` 调度口）

### 步骤 2：配置 `.env`
```bash
cp .env.example .env
# 填入你的 OPENCODE_GO_API_KEY / COMMAND_API_KEY / DEEPSEEK_API_KEY
# 并按需修改 AEGIS_WORKSPACE_ROOT 与 AEGIS_STATE_DIR
```

### 步骤 3：运行离线自检与隐私门禁
```bash
python3 tests/test_gateway_std.py
```
确认输出 `ALL_STANDARD_GATEWAY_TESTS_PASSED` 后再启动服务。

### 步骤 4：启动与核心接口验收
```bash
python3 gateway/server.py
```
在另一个终端核验：
```bash
# 1. 健康检查
curl -s http://127.0.0.1:8799/health | jq '{status, port, routes}'

# 2. 查看 5 款热加载模式（修改 presets/*.md 无需重启网关）
curl -s http://127.0.0.1:8799/api/v1/agent/presets | jq .

# 3. 预览按需策略分配（默认 read_only=true）
curl -s -X POST http://127.0.0.1:8799/api/v1/agent/policy \
  -H 'Content-Type: application/json' \
  -d '{"task_profile":"anty","prompt":"只读检查环境"}' | jq .

# 4. 查看标准 OpenAPI 3.0.3 契约
curl -s http://127.0.0.1:8799/api/v1/openapi.json | jq '.info'
```

### 步骤 5：接入客户端
将任意 OpenAI 兼容客户端（或 DeepSeek Harness 的 `baseURL`）指向：
- `http://127.0.0.1:8799/v1`
- 按需在请求头附带 `X-Session-Id` 实现多会话状态隔离；如需做脱离网关宏控制的纯净对照实验，可附加请求头 `X-Gw-No-Macro: 1`。

---

## 四、常见排障速查

| 现象 | 原因 | 解决方法 |
|---|---|---|
| `POST /api/v1/agent/xcode` 返回 `HTTP 403` | 触发默认只读保护或路径超出工作区白名单 | 确认路径在 `AEGIS_WORKSPACE_ROOT` / `$TMPDIR` 内，且显式传 `"allow_write": true` |
| 模型调用工具返回 `WD-E101` ~ `WD-E403` | 触发加密看门狗防线 | 查阅 [WD_MANUAL.md](WD_MANUAL.md) 按 `direct_fix` 修正，切勿探测规则库 |
| 修改 `presets/*.md` 后是否要重启？ | 不需要 | `presets/*.md` 每次请求实时热读，保存即生效 |
| 出现 `SECRET/PII GATE FAILED` | 仓库内残留了真实密钥或硬编码个人路径 | 按测试报错行号替换为环境变量后重跑 `tests/test_gateway_std.py` |
