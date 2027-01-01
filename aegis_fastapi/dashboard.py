"""Minimal emergency fallback HTML dashboard (used only when frontend/index.html is missing).

Primary UI is the offline Bootstrap 5 + Native ESM frontend under `aegis_fastapi/frontend/`.
"""
from __future__ import annotations

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Aegis Gateway · 状态看板</title>
<style>
  :root {
    --bg: #0b0f17;
    --panel: #121826;
    --panel-2: #182133;
    --border: #253147;
    --text: #e6edf7;
    --muted: #8b9bb4;
    --accent: #4f9cff;
    --ok: #2bd576;
    --warn: #f5b942;
    --err: #ff6b6b;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
  }
  .wrap { max-width: 1120px; margin: 0 auto; padding: 24px 20px 48px; }
  header {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 12px; margin-bottom: 20px; padding-bottom: 16px; border-bottom: 1px solid var(--border);
  }
  .brand { display: flex; align-items: center; gap: 10px; }
  .dot { width: 10px; height: 10px; border-radius: 50%; background: var(--ok); box-shadow: 0 0 10px var(--ok); }
  .dot.err { background: var(--err); box-shadow: 0 0 10px var(--err); }
  h1 { margin: 0; font-size: 18px; font-weight: 600; letter-spacing: 0.2px; }
  .sub { color: var(--muted); font-size: 12px; }
  .controls { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  button, input {
    background: var(--panel-2); color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 6px 12px; font-size: 12px;
  }
  button { cursor: pointer; }
  button:hover { border-color: var(--accent); }
  .badge {
    display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 600;
    background: rgba(79,156,255,0.14); color: var(--accent); border: 1px solid rgba(79,156,255,0.3);
  }
  .badge.ok { background: rgba(43,213,118,0.14); color: var(--ok); border-color: rgba(43,213,118,0.3); }
  .badge.warn { background: rgba(245,185,66,0.14); color: var(--warn); border-color: rgba(245,185,66,0.3); }
  .grid {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
    gap: 14px; margin-bottom: 20px;
  }
  .card {
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 16px;
  }
  .card .label { font-size: 12px; color: var(--muted); margin-bottom: 6px; }
  .card .val { font-size: 24px; font-weight: 700; letter-spacing: -0.3px; }
  .card .meta { font-size: 12px; color: var(--muted); margin-top: 6px; }
  .section {
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    padding: 16px; margin-bottom: 16px;
  }
  .section h2 {
    margin: 0 0 12px; font-size: 14px; font-weight: 600; color: var(--text);
    display: flex; align-items: center; justify-content: space-between;
  }
  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-weight: 500; }
  td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
  tr:last-child td { border-bottom: none; }
  .auth-box {
    display: none; background: rgba(245,185,66,0.08); border: 1px solid rgba(245,185,66,0.4);
    border-radius: 10px; padding: 12px 14px; margin-bottom: 16px; font-size: 13px;
  }
  .auth-box.show { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; justify-content: space-between; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="brand">
      <span id="statusDot" class="dot"></span>
      <div>
        <h1>Aegis DSH Gateway <span id="verBadge" class="badge">loading</span></h1>
        <div class="sub" id="hostSub">正在探测 RuntimeFeel 与网关状态…</div>
      </div>
    </div>
    <div class="controls">
      <span id="h2Badge" class="badge">HTTP/2</span>
      <span id="paceBadge" class="badge">Pacer: -</span>
      <button id="toggleBtn" type="button">暂停刷新</button>
      <button id="refreshBtn" type="button">立即刷新</button>
    </div>
  </header>

  <div id="authBox" class="auth-box">
    <div>🔒 当前网关启用了 <span class="mono">AEGIS_API_TOKEN</span>，请输入 Token 查看遥测与供应商明细（仅存当前标签页 sessionStorage）：</div>
    <div style="display:flex;gap:8px;">
      <input id="tokInput" type="password" placeholder="粘贴 AEGIS_API_TOKEN" style="min-width:220px;" />
      <button id="saveTokBtn" type="button">验证并加载</button>
    </div>
  </div>

  <div class="grid">
    <div class="card">
      <div class="label">上游缓存命中率</div>
      <div class="val" id="kpiHit">--%</div>
      <div class="meta" id="kpiTokMeta">请求: 0 · 输入: 0 · 输出: 0</div>
    </div>
    <div class="card">
      <div class="label">进程内存 / 句柄 / GC</div>
      <div class="val" id="kpiRss">-- MB</div>
      <div class="meta" id="kpiGcMeta">FD: -- · GC: -- · 宿主机可用: --</div>
    </div>
    <div class="card">
      <div class="label">并发锁与限流 (PostLifeSpan)</div>
      <div class="val" id="kpiLease">0 / 10</div>
      <div class="meta" id="kpiRateMeta">429 拦截: 0 · 追踪会话: 0</div>
    </div>
    <div class="card">
      <div class="label">1h+30m 纯内存临时缓存</div>
      <div class="val" id="kpiCache">0 条</div>
      <div class="meta" id="kpiCacheMeta">0 KB / 12 MB · 零磁盘磨损</div>
    </div>
    <div class="card">
      <div class="label">按需规则下放 / 模型不适信号</div>
      <div class="val" id="kpiRules">0 次</div>
      <div class="meta" id="kpiRulesMeta">规则包: 0 · 不适上报: 0 · 模式: --</div>
    </div>
  </div>

  <div class="section">
    <h2>最近请求明细（实测吞吐与缓存） <span class="sub" id="lastUpdated">--</span></h2>
    <div style="overflow-x:auto;">
      <table>
        <thead>
          <tr>
            <th>时间</th>
            <th>供应商 / 模型</th>
            <th>模式</th>
            <th class="num">输入 Tokens</th>
            <th class="num">缓存命中</th>
            <th class="num">输出 Tokens</th>
            <th class="num">耗时</th>
            <th class="num">综合速度</th>
          </tr>
        </thead>
        <tbody id="reqTbody">
          <tr><td colspan="8" class="sub">暂无请求记录</td></tr>
        </tbody>
      </table>
    </div>
  </div>

  <div class="section">
    <h2>已配置供应商与零私货策略</h2>
    <div style="overflow-x:auto;">
      <table>
        <thead>
          <tr>
            <th>ID</th>
            <th>名称</th>
            <th>默认模型</th>
            <th>上游地址</th>
            <th>CF 转发</th>
          </tr>
        </thead>
        <tbody id="provTbody">
          <tr><td colspan="5" class="sub">加载中…</td></tr>
        </tbody>
      </table>
    </div>
  </div>
</div>

<script>
(() => {
  let paused = false;
  let timer = null;
  const $ = (id) => document.getElementById(id);

  function authHeaders() {
    const t = sessionStorage.getItem("aegis_ui_token") || "";
    return t ? { "Authorization": "Bearer " + t } : {};
  }

  function fmtNum(n) {
    return Number(n || 0).toLocaleString("en-US");
  }

  function fmtTime(ts) {
    if (!ts) return "--";
    const d = new Date(ts * 1000);
    return d.toTimeString().slice(0, 8);
  }

  async function refresh() {
    try {
      const hResp = await fetch("/health");
      const h = await hResp.json();
      $("statusDot").className = h.status === "ok" ? "dot" : "dot err";
      $("verBadge").textContent = "v" + (h.version || "1.1");
      const rf = h.runtime_feel || {};
      const prof = (h.profile || "local").toUpperCase();
      const cmdMode = h.open_cmd_mode ? "OPEN-NONDESTRUCTIVE" : "STRICT-RO";
      $("hostSub").textContent = `[${prof} · ${cmdMode}] ${rf.system || "?"} ${rf.release || ""} (${rf.machine || ""}) · 默认供应商: ${h.default_provider || "-"} · CF_Trans: ${h.cf_relay_enabled ? "ON" : "OFF"}`;

      const rd = h.rules_dispatch || {};
      const ld = h.ledger || {};
      $("kpiRules").textContent = `${rd.requests_total ?? 0} 次`;
      const lastDisc = (rd.recent_discomforts && rd.recent_discomforts.length) ? rd.recent_discomforts[rd.recent_discomforts.length - 1].discomfort : "无";
      $("kpiRulesMeta").textContent = `规则包: ${rd.packs_dispatched ?? 0} · 不适: ${rd.discomfort_reports ?? 0} · 账本: ${ld.mode || "off"} · 最近: ${String(lastDisc).slice(0, 20)}`;

      const gc = h.gc || {};
      const hr = h.host_resources || {};
      $("kpiRss").textContent = (gc.rss_mb != null ? gc.rss_mb : "--") + " MB";
      $("kpiGcMeta").textContent = `FD: ${gc.open_fds ?? "--"} · GC阈值: [${(gc.thresholds || []).join(",")}] · 宿主机可用: ${hr.mem_avail_mb ?? "--"} MB`;

      const pl = h.post_lifespan || {};
      const ps = pl.stats || {};
      $("kpiLease").textContent = `${pl.active_leases ?? 0} / ${pl.max_concurrency ?? 10}`;
      $("kpiRateMeta").textContent = `429拦截: ${(ps.blocks_429_rate || 0) + (ps.blocks_429_concurrency || 0)} · 会话: ${pl.tracked_sessions ?? 0}`;

      const tResp = await fetch("/gw/telemetry", { headers: authHeaders() });
      if (tResp.status === 401) {
        $("authBox").classList.add("show");
        return;
      }
      $("authBox").classList.remove("show");
      const tel = await tResp.json();

      $("h2Badge").textContent = tel.http2_upstream ? "HTTP/2: ON" : "HTTP/1.1";
      $("h2Badge").className = tel.http2_upstream ? "badge ok" : "badge";
      $("paceBadge").textContent = tel.sse_pace_ms > 0 ? `Pacer: ${tel.sse_pace_ms}ms` : "Pacer: Raw 0ms";

      $("kpiHit").textContent = (tel.cache_hit_pct ?? 0) + "%";
      $("kpiTokMeta").textContent = `请求: ${fmtNum(tel.requests)} · 输入: ${fmtNum(tel.prompt_tokens)} · 输出: ${fmtNum(tel.completion_tokens)}`;

      const tc = tel.temp_cache || {};
      $("kpiCache").textContent = `${tc.entries ?? 0} 条`;
      $("kpiCacheMeta").textContent = `${tc.used_kb ?? 0} KB / ${tc.max_mb ?? 12} MB · 命中 ${tc.hits ?? 0} · 二次激活 ${tc.reactivations ?? 0}`;

      const recent = (tel.recent || []).slice().reverse();
      if (recent.length === 0) {
        $("reqTbody").innerHTML = '<tr><td colspan="8" class="sub">暂无请求记录</td></tr>';
      } else {
        $("reqTbody").innerHTML = recent.map((r) => {
          const tps = (r.completion_tokens > 0 && r.wall_ms > 0)
            ? (r.completion_tokens / (r.wall_ms / 1000)).toFixed(1) + " T/s"
            : "--";
          return `<tr>
            <td class="mono">${fmtTime(r.ts)}</td>
            <td class="mono">${r.provider}/${r.model}</td>
            <td><span class="badge ${r.stream ? "ok" : ""}">${r.stream ? "SSE" : "JSON"}</span></td>
            <td class="num">${fmtNum(r.prompt_tokens)}</td>
            <td class="num">${r.cache_hit_pct ?? 0}%</td>
            <td class="num">${fmtNum(r.completion_tokens)}</td>
            <td class="num">${r.wall_ms} ms</td>
            <td class="num"><strong>${tps}</strong></td>
          </tr>`;
        }).join("");
      }

      const pResp = await fetch("/gw/providers", { headers: authHeaders() });
      if (pResp.ok) {
        const pd = await pResp.json();
        const provs = pd.providers || {};
        $("provTbody").innerHTML = Object.entries(provs).map(([id, cfg]) => `<tr>
          <td class="mono">${id}</td>
          <td>${cfg.display_name || id}</td>
          <td class="mono">${cfg.default_model || "-"}</td>
          <td class="mono">${cfg.base_url || "-"}</td>
          <td><span class="badge ${cfg.via_cf ? "warn" : "ok"}">${cfg.via_cf ? "CF" : "Direct"}</span></td>
        </tr>`).join("");
      }
      $("lastUpdated").textContent = "更新于 " + new Date().toTimeString().slice(0, 8);
    } catch (e) {
      $("statusDot").className = "dot err";
      $("lastUpdated").textContent = "连接异常: " + e.message;
    }
  }

  $("toggleBtn").onclick = () => {
    paused = !paused;
    $("toggleBtn").textContent = paused ? "恢复刷新" : "暂停刷新";
  };
  $("refreshBtn").onclick = refresh;
  $("saveTokBtn").onclick = () => {
    sessionStorage.setItem("aegis_ui_token", $("tokInput").value.trim());
    refresh();
  };

  refresh();
  timer = setInterval(() => { if (!paused) refresh(); }, 3000);
})();
</script>
</body>
</html>
"""
