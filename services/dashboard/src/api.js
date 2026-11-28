// Thin wrappers around the VisionFaaS REST API.
async function call(path, options = {}) {
  const res = await fetch(path, options);
  if (res.status === 204) return null;
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    const err = new Error(body.error || `HTTP ${res.status}`);
    err.details = body.details || [];
    throw err;
  }
  return body;
}

const jsonBody = (method, data) => ({ method, headers: { 'content-type': 'application/json' }, body: JSON.stringify(data) });

export const api = {
  list: () => call('/api/functions'),
  get: (name) => call(`/api/functions/${encodeURIComponent(name)}`),
  create: (fn) => call('/api/functions', jsonBody('POST', fn)),
  update: (name, fn) => call(`/api/functions/${encodeURIComponent(name)}`, jsonBody('PUT', fn)),
  redeploy: (name) => call(`/api/functions/${encodeURIComponent(name)}/redeploy`, { method: 'POST' }),
  remove: (name) => call(`/api/functions/${encodeURIComponent(name)}`, { method: 'DELETE' }),
  invocations: (name, limit = 50) => call(`/api/functions/${encodeURIComponent(name)}/invocations?limit=${limit}`),
  upload: (bucket, key, file) =>
    call(`/api/upload?bucket=${encodeURIComponent(bucket)}&key=${encodeURIComponent(key)}`, {
      method: 'POST',
      headers: { 'content-type': file.type || 'application/octet-stream' },
      body: file,
    }),
  coldstarts: (name, limit = 10) => call(`/api/functions/${encodeURIComponent(name)}/coldstarts?limit=${limit}`),
  alerts: () => call('/api/alerts'),
  links: () => call('/api/links'),
  // live demo
  invoke: (name, blob, type) =>
    call(`/api/invoke/${encodeURIComponent(name)}?wait=true`, { method: 'POST', headers: { 'content-type': type }, body: blob }),
  invokeRef: (name, ref) => call(`/api/invoke/${encodeURIComponent(name)}?wait=true`, jsonBody('POST', ref)),
  burst: (name, count) => call('/api/demo/burst', jsonBody('POST', { function: name, count })),
  resetHistory: (name) => call(`/api/functions/${encodeURIComponent(name)}/reset-history`, { method: 'POST' }),
  objectUrl: (bucket, key) => `/api/objects?bucket=${encodeURIComponent(bucket)}&key=${encodeURIComponent(key)}`,
};
