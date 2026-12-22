# 8799 网关 Xcode 调度规范（XCODE-NORM v1）

本规范定义本机 8799 网关对 **Xcode 16.1**（`macOS 15.1` / `DriverKit 24.1` SDK、`xcrun metal`/`metallib`、`swift 6.0.2`、`xctrace`）的受控调度入口与安全边界。

## 1. 调度入口

- **HTTP 直调**：
  - `GET http://127.0.0.1:8799/gw-agent/xcode` — 查询 Xcode/Metal/Swift 实时状态与本规范摘要。
  - `POST http://127.0.0.1:8799/gw-agent/xcode` — 执行受控调度动作，JSON 请求体见下表。
- **网关工具调用（`gw-agent` 模型侧）**：调用工具 `xcode_dispatch`。

| `action` | 用途 | 必填参数 | 可选参数 |
|---|---|---|---|
| `info`（默认） | 探查 Xcode 版本、SDK、`metal`/`metallib`/`swift`/`xctrace` 路径 | 无 | 无 |
| `norm` | 读取本规范全文 | 无 | 无 |
| `metal_compile` | 将 `.metal` 离线编译为 `.metallib`（`xcrun metal` → `xcrun metallib`） | `src`（`.metal` 文件） | `out`（`.metallib` 输出路径，默认同目录同名）、`std`（默认 `metal3.1`，可选 `metal3.0`/`metal3.2`） |
| `swift_check` | 在工作区执行 Swift 构建/测试/类型检查 | `workdir` | `subcmd`（`build` \| `test` \| `typecheck`，默认 `build`）、`target_file`（`typecheck` 用）、`timeout`（默认 90s，上限 180s） |
| `build` | 受控 `xcodebuild` 构建/查询 | `workdir` | `scheme`、`configuration`（`Debug`\|`Release`）、`subcmd`（`build`\|`test`\|`clean`\|`-list`\|`-showBuildSettings`，默认 `build`）、`sdk`（默认 `macosx`）、`timeout`（默认 120s，上限 180s） |

## 2. 硬安全边界（网关强制校验）

0. **默认只读（Read-Only by Default）**：
   - 所有接口（`POST /gw-agent/xcode`、`POST /gw-agent/run`）默认处于只读模式（`allow_write=false`），仅开放 `info`、`norm`、`swift_check(typecheck)`、`build(-list/-showBuildSettings)`；
   - 涉及写盘/编译的动作（`metal_compile`、`swift_check(build/test)`、`build(build/test/clean)`）必须在请求体显式传 `"allow_write": true` 才放行，否则返回 `403`。
   - 规则按任务类型与接口按需注入（`POST /gw-agent/policy` 可预览分配结果），非 Xcode 任务不注入本规范。
1. **目录白名单**：所有 `workdir`、`src`、`out` 经 `realpath` 解析后，**必须**位于以下目录之一，其余路径一律拒绝（`403`）：
   - `${AEGIS_WORKSPACE_ROOT:-$HOME/workspace}`
   - `$TMPDIR`（`/var/folders/...`，建议子目录 `$TMPDIR/agent-task-<时间戳>`，用完即删）
2. **禁止系统/提权/GUI 阻塞**：
   - 严禁触碰 `/System/`、`/Library/`、`/Applications/`、EFI 分区或 `~/.dsh/gateway/`；
   - 严禁调用 `sudo`、`xcode-select --switch/--install`、`open -a Xcode`、`xcodebuild install/archive`；
   - 全程 `shell=False` 参数数组执行，拒绝任何 shell 元字符注入。
3. **签名与无弹窗约束**：
   - `xcodebuild` 默认附加 `CODE_SIGNING_ALLOWED=NO`（本地开发二进制与 dylib 落盘后如需签名，统一使用无弹窗的 `codesign --force --sign -` ad-hoc 签名，严禁触发钥匙串弹窗）。
4. **单次超时与日志截断**：
   - 默认超时 60–120s，硬上限 180s；构建日志自动截断保留首尾关键错误段，防止撑爆模型上下文。
