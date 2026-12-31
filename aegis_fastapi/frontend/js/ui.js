/**
 * Reusable DOM & formatting helpers for Aegis Bootstrap 5 Dashboard.
 */

export function byId(id) {
  return document.getElementById(id);
}

export function fmtNum(n) {
  return Number(n || 0).toLocaleString("en-US");
}

export function fmtTime(ts) {
  if (!ts) return "--";
  const d = new Date(ts * 1000);
  return d.toTimeString().slice(0, 8);
}

export function setAuthVisible(visible) {
  const box = byId("authBox");
  if (!box) return;
  box.classList.toggle("d-none", !visible);
  box.classList.toggle("d-flex", visible);
}

export function renderChips(containerId, items) {
  const el = byId(containerId);
  if (!el) return;
  el.textContent = "";
  for (const text of items) {
    if (!text) continue;
    const span = document.createElement("span");
    span.className = "aegis-chip";
    span.textContent = text;
    el.appendChild(span);
  }
}

export function renderRequestsTable(rows) {
  const tbody = byId("reqTbody");
  if (!tbody) return;
  tbody.textContent = "";
  if (!rows || rows.length === 0) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 8;
    td.className = "text-center aegis-muted py-4";
    td.textContent = "暂无请求记录（在 DSH 或客户端发一条消息即会实时显示）";
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }
  for (const r of rows) {
    const tr = document.createElement("tr");
    const isLive = r.status === "in_flight";
    const modeLabel = isLive ? "LIVE · SSE" : (r.stream ? "SSE" : "JSON");
    const elapsedVal = r.elapsed_s != null ? `${r.elapsed_s}s` : (r.wall_ms != null ? `${(r.wall_ms / 1000).toFixed(2)}s` : "-");
    const tpsVal = isLive ? "生成中…" : `${r.tps ?? 0} T/s`;
    const cells = [
      { text: fmtTime(r.ts), cls: "aegis-mono small text-nowrap" },
      { text: `${r.provider || "-"} / ${r.model || "-"}`, cls: "aegis-mono small text-nowrap" },
      { text: modeLabel, cls: isLive ? "small text-warning fw-semibold text-nowrap" : "small text-nowrap" },
      { text: fmtNum(r.prompt_tokens), cls: "text-end aegis-mono text-nowrap" },
      { text: `${fmtNum(r.cached_tokens)} (${r.cache_hit_pct ?? 0}%)`, cls: "text-end aegis-mono text-success text-nowrap" },
      { text: fmtNum(r.completion_tokens), cls: "text-end aegis-mono text-nowrap" },
      { text: elapsedVal, cls: "text-end aegis-mono text-nowrap" },
      { text: tpsVal, cls: isLive ? "text-end aegis-mono text-warning text-nowrap" : "text-end aegis-mono fw-semibold text-info text-nowrap" },
    ];
    for (const c of cells) {
      const td = document.createElement("td");
      td.className = c.cls;
      td.textContent = c.text;
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
  }
}

export function renderProvidersTable(providers) {
  const tbody = byId("provTbody");
  if (!tbody) return;
  tbody.textContent = "";
  const entries = Object.entries(providers || {});
  if (entries.length === 0) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 5;
    td.className = "text-center aegis-muted py-4";
    td.textContent = "无已配置供应商";
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }
  for (const [id, p] of entries) {
    const tr = document.createElement("tr");
    const vals = [
      { text: id, cls: "aegis-mono small fw-semibold text-nowrap" },
      { text: p.display_name || id, cls: "small" },
      { text: p.default_model || "-", cls: "aegis-mono small text-nowrap" },
      { text: p.base_url || "-", cls: "aegis-mono small aegis-muted text-nowrap" },
      { text: p.via_cf ? "ON" : "OFF", cls: p.via_cf ? "badge text-bg-warning" : "badge text-bg-secondary" },
    ];
    for (let i = 0; i < vals.length; i++) {
      const td = document.createElement("td");
      if (i === 4) {
        const span = document.createElement("span");
        span.className = vals[i].cls;
        span.textContent = vals[i].text;
        td.appendChild(span);
      } else {
        td.className = vals[i].cls;
        td.textContent = vals[i].text;
      }
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
  }
}
