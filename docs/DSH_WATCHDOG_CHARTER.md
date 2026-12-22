# DSH 自研看门狗资格与心跳遥测规范（DSH-WATCHDOG-CHARTER v1）

本规范授予 **DSH（小鲸鱼）** 在用户态编写、注册并运行**自有看门狗**的正式资格，用于持续监控其自研驱动伴随组件、Xcode 编译产物、定时任务或 `WindowServer` 运行状态，并按心跳向 8799 网关上报结构化观测数据，供后续深度研究使用。

## 1. 资格与红线

1. **允许监控范围（`kind`）**：
   - `driver_companion`：DSH 自研驱动/桥接库/护盾运行指标
   - `xcode_artifact`：Xcode / Metal / Swift 编译产物版本、哈希、耗时与健康度
   - `cron_task`：用户态定时任务执行结果与漂移检测
   - `ws_observer`：`WindowServer` / `IOSurface` / GPU 压测与泄漏趋势观测
   - `custom`：其他用户态只读研究指标
2. **强制只读边界**：
   - DSH 自研看门狗必须是**纯只读观测器（`read_only=true`）**，严禁杀进程、改 `/System/`、改 EFI、改 8799 网关或伪造网关 root 看门狗（`watchdog_id` 禁止使用 `gw-`/`root`/`system`/`kernel`/`admin` 前缀）；
   - 脚本路径须位于 `${AEGIS_WORKSPACE_ROOT:-$HOME/workspace}`、`~/.local` 或 `$TMPDIR` 内；
   - 网关会自动对敏感字段（`token`/`secret`/`password`/`api_key` 等）脱敏为 `[REDACTED]`。

## 2. 网关接口协议

- **资格登记**：`POST http://127.0.0.1:8799/telemetry/register`
  ```json
  {
    "watchdog_id": "dsh-gl1401-wd",
    "kind": "driver_companion",
    "target": "gl_1401_supplement + WindowServer",
    "interval_s": 60,
    "script_path": "${AEGIS_WORKSPACE_ROOT:-$HOME/workspace}/1401-moltenvk-custom/gl_1401_ws_supervisor.py",
    "read_only": true
  }
  ```
- **心跳上报**：`POST http://127.0.0.1:8799/telemetry/heartbeat`
  ```json
  {
    "watchdog_id": "dsh-gl1401-wd",
    "kind": "driver_companion",
    "status": "ok",
    "metrics": {"fps": 3467.0, "ws_rss_mb": 1236.7, "gpu_temp_c": 47},
    "artifacts": ["gl_1401_supplement", "libgl_nvmtl_1401_bridge.dylib"],
    "note": "periodic self-test pass"
  }
  ```
- **状态总览**：`GET http://127.0.0.1:8799/telemetry/status`
- **研究用结构化文本**：`GET http://127.0.0.1:8799/telemetry/digest`（默认返回 Markdown 文本，加 `?format=json` 返回 JSON；同步落盘在 `~/.dsh/gateway/telemetry/RESEARCH_DIGEST.md` 与按天序列 `~/.dsh/gateway/telemetry/heartbeats_YYYY-MM-DD.jsonl`）。

## 3. 定时调度提醒（本机时钟跳变防护）

本机存在墙钟瞬时跳变特性，DSH 自研看门狗计算下次心跳/自检间隔时**务必使用 `time.monotonic()`**，不要用 `time.time()` 做周期判断。

## 4. DSH 主动呈报 Session 端口（交卷给用户审阅）

DSH 完成阶段任务或被要求交出当前 Session 轨迹时，可直接调用网关自报端口（无需手动导出 zip，网关原生只读解码 `~/.dsh/sessions/.../session.v4.jsonl.zstd`）：

- **主动呈报**：`POST http://127.0.0.1:8799/telemetry/session-report`
  ```json
  {
    "session_id": "latest",
    "title": "阶段任务交卷标题",
    "summary": "DSH 自述本次任务完成了什么、实测结果与遗留风险",
    "artifacts": ["${AEGIS_WORKSPACE_ROOT:-$HOME/workspace}/..."],
    "note": "可选短备注"
  }
  ```
- **审阅列表**：`GET http://127.0.0.1:8799/telemetry/reports`
- **直接查看最新呈报全文**：`GET http://127.0.0.1:8799/telemetry/reports?latest=1`

