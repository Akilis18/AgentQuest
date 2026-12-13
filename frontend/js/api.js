export class ApiError extends Error {
  constructor(status, message, code) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

async function request(path, { method = "GET", body, timeout = 8000, prefix = "/api/games" } = {}) {
  const response = await fetch(`${prefix}${path}`, {
    method,
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
    cache: "no-store",
    signal: AbortSignal.timeout(timeout),
  });
  const data = await response.json().catch(() => null);
  if (response.status === 409 && data?.status === "rejected") return data;
  if (!response.ok || data === null) {
    const message = response.status === 422 ? "The server rejected the action format." : `Request failed (HTTP ${response.status}).`;
    throw new ApiError(response.ok ? 502 : response.status, message, data?.detail);
  }
  return data;
}

export const api = {
  create: () => request("", { method: "POST" }),
  observe: (id) => request(`/${encodeURIComponent(id)}`),
  act: (id, body) => request(`/${encodeURIComponent(id)}/actions`, { method: "POST", body }),
  agentStep: (id, body) => request(`/${encodeURIComponent(id)}/agent/step`, { method: "POST", body, timeout: 45000 }),
  restart: (id) => request(`/${encodeURIComponent(id)}/restart`, { method: "POST" }),
  startBaseline: () => request("", { prefix: "/api/baseline/runs", method: "POST" }),
  baselineProgress: (id) => request(`/${encodeURIComponent(id)}`, { prefix: "/api/baseline/runs" }),
  finishBaseline: (id, reason) => request(`/${encodeURIComponent(id)}/finish?reason=${encodeURIComponent(reason)}`, {
    prefix: "/api/baseline/runs", method: "POST", timeout: 45000,
  }),
};
