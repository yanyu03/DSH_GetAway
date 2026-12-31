/**
 * Single fetch wrapper with structured error handling & sessionStorage token support.
 */

const TOKEN_KEY = "aegis_ui_token";

export function getSavedToken() {
  return sessionStorage.getItem(TOKEN_KEY) || "";
}

export function saveToken(token) {
  sessionStorage.setItem(TOKEN_KEY, String(token || "").trim());
}

export async function apiGet(path, { auth = false } = {}) {
  const headers = {};
  if (auth) {
    const tok = getSavedToken();
    if (tok) {
      headers["X-Aegis-Token"] = tok;
      headers["Authorization"] = `Bearer ${tok}`;
    }
  }
  const resp = await fetch(path, { headers });
  let data = null;
  try {
    data = await resp.json();
  } catch {
    data = null;
  }
  return { ok: resp.ok, status: resp.status, data };
}
