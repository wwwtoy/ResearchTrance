// Central place for backend URLs.
//   • Unset (local `vite dev`)        → talk to the backend on :8000.
//   • VITE_API_URL="http://host:8000" → explicit cross-origin (docker-compose).
//   • VITE_API_URL="" (single-service)→ same origin: the FastAPI backend serves
//                                        this bundle, so use relative URLs.
const _configured = import.meta.env.VITE_API_URL;
export const API_BASE =
  _configured !== undefined ? _configured : "http://localhost:8000";

export const WS_BASE = API_BASE
  ? API_BASE.replace(/^http/, "ws")
  : `${window.location.protocol === "https:" ? "wss" : "ws"}://${window.location.host}`;

// Read the JWT the auth layer stored, so authenticated requests can replay it.
function authHeaders(extra = {}) {
  const token = localStorage.getItem("deepfield_token");
  return token ? { ...extra, Authorization: `Bearer ${token}` } : extra;
}

// Bring-your-own-key: keys live only in this browser's localStorage and ride
// along as request headers so the run bills the user, not the server. Never sent
// anywhere but the report endpoint.
const BYOK_KEY = "deepfield_byok";

export function getByokKeys() {
  try {
    return JSON.parse(localStorage.getItem(BYOK_KEY)) || {};
  } catch {
    return {};
  }
}

export function saveByokKeys(keys) {
  const clean = {
    anthropic: (keys.anthropic || "").trim(),
    tavily: (keys.tavily || "").trim(),
    voyage: (keys.voyage || "").trim(),
  };
  if (clean.anthropic || clean.tavily || clean.voyage) {
    localStorage.setItem(BYOK_KEY, JSON.stringify(clean));
  } else {
    localStorage.removeItem(BYOK_KEY);
  }
}

// True once both required keys are present — the point at which caps are skipped.
export function hasByok() {
  const k = getByokKeys();
  return Boolean(k.anthropic && k.tavily);
}

function byokHeaders() {
  const k = getByokKeys();
  const h = {};
  if (k.anthropic) h["X-Anthropic-Key"] = k.anthropic;
  if (k.tavily) h["X-Tavily-Key"] = k.tavily;
  if (k.voyage) h["X-Voyage-Key"] = k.voyage;
  return h;
}

export async function createReport(query, opts = {}) {
  const res = await fetch(`${API_BASE}/reports`, {
    method: "POST",
    headers: authHeaders({ "Content-Type": "application/json", ...byokHeaders() }),
    body: JSON.stringify({
      query,
      mode: opts.mode ?? "deep",
      source_scope: opts.sourceScope ?? "web",
      thread_id: opts.threadId ?? null,
      parent_report_id: opts.parentReportId ?? null,
      context: opts.context ?? null,
      year_min: opts.yearMin ?? null,
      include_domains: opts.includeDomains ?? null,
      exclude_domains: opts.excludeDomains ?? null,
    }),
  });
  if (res.status === 401) {
    const err = new Error("请登录后提交研究。");
    err.code = 401;
    throw err;
  }
  if (res.status === 429) {
    // Usage cap reached (per-user monthly or global daily). Surface the
    // backend's message and flag it so the UI shows a neutral notice.
    let detail = "已达深度研究额度，请稍后重试。";
    try {
      const body = await res.json();
      if (typeof body?.detail === "string") detail = body.detail;
    } catch {
      /* ignore */
    }
    const err = new Error(detail);
    err.code = 429;
    err.limited = true;
    throw err;
  }
  if (!res.ok) throw new Error(`提交研究失败：${res.status}`);
  return res.json();
}

export async function getUsage() {
  const res = await fetch(`${API_BASE}/usage`, { headers: authHeaders() });
  if (!res.ok) throw new Error(`getUsage failed: ${res.status}`);
  return res.json();
}

export async function listThreads() {
  // History is per-account, so this is an authenticated request.
  const res = await fetch(`${API_BASE}/threads`, { headers: authHeaders() });
  if (!res.ok) throw new Error(`listThreads failed: ${res.status}`);
  return res.json();
}

export async function getThread(id, signal) {
  const res = await fetch(`${API_BASE}/threads/${id}`, { headers: authHeaders(), signal });
  if (!res.ok) {
    const error = new Error(`getThread failed: ${res.status}`);
    error.code = res.status;
    throw error;
  }
  return res.json();
}

export async function getReport(id) {
  const res = await fetch(`${API_BASE}/reports/${id}`, { headers: authHeaders() });
  if (!res.ok) throw new Error(`读取报告失败：${res.status}`);
  return res.json();
}

export async function getReportProgress(id, afterId = 0, signal) {
  const res = await fetch(`${API_BASE}/reports/${id}/progress?after_id=${afterId}`, {
    headers: authHeaders(),
    cache: "no-store",
    signal,
  });
  if (!res.ok) {
    const error = new Error(
      res.status === 401 ? "Sign in to view this report."
        : res.status === 404 ? "报告不可用。"
        : "Report progress is temporarily unavailable."
    );
    error.code = res.status;
    throw error;
  }
  return res.json();
}

export async function getSources(id) {
  const res = await fetch(`${API_BASE}/reports/${id}/sources`, { headers: authHeaders() });
  if (!res.ok) throw new Error(`getSources failed: ${res.status}`);
  return res.json();
}

export async function getConflicts(id) {
  const res = await fetch(`${API_BASE}/reports/${id}/conflicts`, { headers: authHeaders() });
  if (!res.ok) throw new Error(`getConflicts failed: ${res.status}`);
  return res.json();
}

export async function getGaps(id) {
  const res = await fetch(`${API_BASE}/reports/${id}/gaps`, { headers: authHeaders() });
  if (!res.ok) throw new Error(`getGaps failed: ${res.status}`);
  return res.json();
}

// ---- Disagreement graph (read-only explorer) ----

export async function getGraphStats() {
  const res = await fetch(`${API_BASE}/graph/stats`);
  if (!res.ok) throw new Error(`getGraphStats failed: ${res.status}`);
  return res.json();
}

export async function getDisagreements(limit = 30) {
  const res = await fetch(`${API_BASE}/graph/disagreements?limit=${limit}`);
  if (!res.ok) throw new Error(`getDisagreements failed: ${res.status}`);
  return res.json();
}

export async function getClaim(id) {
  const res = await fetch(`${API_BASE}/graph/claims/${id}`);
  if (!res.ok) throw new Error(`getClaim failed: ${res.status}`);
  return res.json();
}

export async function searchGraph(q, limit = 20) {
  const res = await fetch(
    `${API_BASE}/graph/search?q=${encodeURIComponent(q)}&limit=${limit}`
  );
  if (!res.ok) throw new Error(`searchGraph failed: ${res.status}`);
  return res.json();
}

// ---- Citations, compare, comments, PDF upload ----

export async function getCitations(id, format = "apa") {
  const res = await fetch(`${API_BASE}/reports/${id}/citations?format=${format}`, { headers: authHeaders() });
  if (!res.ok) throw new Error(`getCitations failed: ${res.status}`);
  return res.json();
}

export async function compareSources(sourceAId, sourceBId) {
  const res = await fetch(`${API_BASE}/compare`, {
    method: "POST",
    headers: authHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify({ source_a_id: sourceAId, source_b_id: sourceBId }),
  });
  if (!res.ok) throw new Error(`compareSources failed: ${res.status}`);
  return res.json();
}

export async function getComments(id) {
  const res = await fetch(`${API_BASE}/reports/${id}/comments`, { headers: authHeaders() });
  if (!res.ok) throw new Error(`getComments failed: ${res.status}`);
  return res.json();
}

export async function addComment(id, { author, body, anchor, assignedTo } = {}) {
  const res = await fetch(`${API_BASE}/reports/${id}/comments`, {
    method: "POST",
    headers: authHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify({
      author: author || "Anonymous",
      body,
      anchor: anchor ?? null,
      assigned_to: assignedTo ?? null,
    }),
  });
  if (!res.ok) throw new Error(`addComment failed: ${res.status}`);
  return res.json();
}

export async function patchComment(commentId, patch = {}) {
  const res = await fetch(`${API_BASE}/comments/${commentId}`, {
    method: "PATCH",
    headers: authHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify({
      resolved: patch.resolved ?? null,
      assigned_to: patch.assignedTo ?? null,
    }),
  });
  if (!res.ok) throw new Error(`patchComment failed: ${res.status}`);
  return res.json();
}

export async function uploadPaper(id, file) {
  const form = new FormData();
  form.append("file", file);
  const res = await fetch(`${API_BASE}/reports/${id}/papers`, {
    method: "POST",
    headers: authHeaders(),
    body: form,
  });
  if (!res.ok) throw new Error(`uploadPaper failed: ${res.status}`);
  return res.json();
}

// ---- Auth ----

// Pull a friendly message out of FastAPI's {detail: "..."} error envelope.
async function _authError(res, fallback) {
  try {
    const body = await res.json();
    if (typeof body?.detail === "string") return new Error(body.detail);
    if (Array.isArray(body?.detail) && body.detail[0]?.msg)
      return new Error(body.detail[0].msg);
  } catch {
    /* non-JSON body */
  }
  return new Error(fallback);
}

export async function signup({ email, password, name } = {}) {
  const res = await fetch(`${API_BASE}/auth/signup`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ email, password, name: name || null }),
  });
  if (!res.ok) throw await _authError(res, "Could not create account");
  return res.json();
}

export async function login({ email, password } = {}) {
  const res = await fetch(`${API_BASE}/auth/login`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ email, password }),
  });
  if (!res.ok) throw await _authError(res, "Could not sign in");
  return res.json();
}

export async function getMe(token) {
  const res = await fetch(`${API_BASE}/auth/me`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!res.ok) {
    const error = await _authError(res, "Session temporarily unavailable");
    error.code = res.status;
    throw error;
  }
  return res.json();
}
