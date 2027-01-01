/**
 * Main ES Module bootstrap for Aegis Gateway Bootstrap 5 Dashboard.
 */
import { apiGet, saveToken } from "./api.js";
import { byId, fmtNum, renderChips, renderLedgerCard, renderProvidersTable, renderRequestsTable, setAuthVisible } from "./ui.js";

let autoRefresh = true;
let pollTimer = null;

async function refresh() {
  try {
    const healthRes = await apiGet("/health");
    if (!healthRes.ok || !healthRes.data) {
      byId("statusDot").className = "aegis-dot err";
      renderChips("hostChips", ["无法连接网关 /health"]);
      return;
    }
    const h = healthRes.data;
    byId("statusDot").className = h.status === "ok" ? "aegis-dot" : "aegis-dot err";
    byId("verBadge").textContent = `v${h.version || "1.2"}`;

    const prof = String(h.profile || "local").toUpperCase();
    byId("profileBadge").textContent = prof;
    byId("profileBadge").className = prof === "SANDBOX" ? "badge text-bg-warning" : (prof === "CLOUD" ? "badge text-bg-primary" : "badge text-bg-success");

    byId("cmdModeBadge").textContent = h.open_cmd_mode ? "OPEN-NONDESTRUCTIVE" : "STRICT-RO";
    const rf = h.runtime_feel || {};
    renderChips("hostChips", [
      `${rf.system || "?"} ${rf.release || ""} (${rf.machine || ""})`,
      `默认: ${h.default_provider || "-"}`,
      `CF_Trans: ${h.cf_relay_enabled ? "ON" : "OFF"}`,
      `BYOK: ${h.byok_only ? "ON" : "OFF"}`,
    ]);

    const gc = h.gc || {};
    const hr = h.host_resources || {};
    byId("kpiRss").textContent = `${gc.rss_mb != null ? gc.rss_mb : "--"} MB`;
    renderChips("kpiGcMeta", [
      `FD ${gc.open_fds ?? "--"}`,
      `GC [${(gc.thresholds || []).join(",")}]`,
      `宿主机可用 ${hr.mem_avail_mb ?? "--"} MB`,
    ]);

    const pl = h.post_lifespan || {};
    const ps = pl.stats || {};
    byId("kpiLease").textContent = `${pl.active_leases ?? 0} / ${pl.max_concurrency ?? 10}`;
    renderChips("kpiRateMeta", [
      `429拦截 ${(ps.blocks_429_rate || 0) + (ps.blocks_429_concurrency || 0)}`,
      `追踪会话 ${pl.tracked_sessions ?? 0}`,
    ]);

    const rd = h.rules_dispatch || {};
    byId("kpiRules").textContent = `${rd.requests_total ?? 0} 次`;
    const lastDisc = rd.recent_discomforts && rd.recent_discomforts.length
      ? rd.recent_discomforts[rd.recent_discomforts.length - 1].discomfort
      : "无";
    renderChips("kpiRulesMeta", [
      `规则包 ${rd.packs_dispatched ?? 0}`,
      `不适上报 ${rd.discomfort_reports ?? 0}`,
      `最近: ${String(lastDisc).slice(0, 22)}`,
    ]);

    const telRes = await apiGet("/gw/telemetry", { auth: true });
    if (telRes.status === 401) {
      setAuthVisible(true);
      return;
    }
    setAuthVisible(false);

    if (telRes.ok && telRes.data) {
      const tel = telRes.data;
      byId("h2Badge").textContent = tel.http2_upstream ? "HTTP/2: ON" : "HTTP/1.1";
      byId("h2Badge").className = tel.http2_upstream ? "badge text-bg-success" : "badge text-bg-secondary";
      byId("paceBadge").textContent = tel.sse_pace_ms > 0 ? `Pacer: ${tel.sse_pace_ms}ms` : "Pacer: Raw 0ms";

      byId("kpiHit").textContent = `${tel.cache_hit_pct ?? 0}%`;
      renderChips("kpiTokMeta", [
        `请求 ${fmtNum(tel.requests)}`,
        `输入 ${fmtNum(tel.prompt_tokens)}`,
        `输出 ${fmtNum(tel.completion_tokens)}`,
      ]);

      const tc = tel.temp_cache || {};
      byId("kpiCache").textContent = `${tc.entries ?? 0} 条`;
      renderChips("kpiCacheMeta", [
        `${tc.used_kb ?? 0} KB / ${tc.max_mb ?? 12} MB`,
        `命中 ${tc.hits ?? 0}`,
        `二次激活 ${tc.reactivations ?? 0}`,
      ]);

      renderRequestsTable(tel.recent || []);
    }

    const [cfgRes, provRes, ledgerRes] = await Promise.all([
      apiGet("/gw/config", { auth: true }),
      apiGet("/gw/providers", { auth: true }),
      apiGet("/gw/ledger/summary?days=7", { auth: true }),
    ]);

    if (cfgRes.ok && cfgRes.data) {
      const c = cfgRes.data;
      byId("cfgCliHint").textContent = (c.cli_commands && c.cli_commands.doctor) || "python3 -m aegis_fastapi.config doctor --json";
      renderChips("cfgMeta", [
        `槽位 ${c.cmd_frame?.max_slots ?? 8} × ${c.cmd_frame?.max_slot_length ?? 28} chars`,
        `账本: ${c.ledger?.mode ?? "off"}`,
        `开放端点 ${Object.keys(c.agent_entry_endpoints || {}).length} 个`,
      ]);
    }

    if (ledgerRes.ok && ledgerRes.data) {
      renderLedgerCard(ledgerRes.data);
    }

    if (provRes.ok && provRes.data) {
      renderProvidersTable(provRes.data.providers);
    }

    byId("lastUpdated").textContent = `更新于 ${new Date().toTimeString().slice(0, 8)}`;
  } catch (err) {
    byId("statusDot").className = "aegis-dot err";
    renderChips("hostChips", [`刷新异常: ${String(err)}`]);
  }
}

function bindEvents() {
  byId("refreshBtn")?.addEventListener("click", () => refresh());
  byId("toggleAutoBtn")?.addEventListener("click", () => {
    autoRefresh = !autoRefresh;
    byId("toggleAutoBtn").textContent = `自动刷新: ${autoRefresh ? "开" : "关"}`;
  });
  byId("saveTokBtn")?.addEventListener("click", () => {
    const val = byId("tokInput")?.value || "";
    if (val.trim()) {
      saveToken(val.trim());
      refresh();
    }
  });
}

bindEvents();
refresh();
pollTimer = setInterval(() => {
  if (autoRefresh) refresh();
}, 4000);
