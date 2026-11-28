// Validation of function definitions coming from the dashboard / REST API.
export const POLICIES = ['scale-to-zero', 'warm-pool', 'adaptive', 'adaptive-pct'];
/** python: Pillow, NumPy, boto3. python-onnx: + ONNX Runtime and YOLOX models in /models. */
export const RUNTIMES = ['python', 'python-onnx'];
const NAME_RE = /^[a-z]([a-z0-9-]{0,28}[a-z0-9])?$/;
const BUCKET_RE = /^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$/;
const MAX_CODE_BYTES = 512 * 1024; // the code travels in a ConfigMap (1 MiB limit)

export const DEFAULTS = {
  runtime: 'python',
  memoryMb: 256,
  timeoutS: 30,
  policy: 'scale-to-zero',
  cooldownS: 60,
  maxReplicas: 10,
  trigger: { type: 'storage', bucket: 'uploads', prefix: '', suffix: '' },
};

function intIn(errors, field, value, min, max) {
  if (!Number.isInteger(value) || value < min || value > max) {
    errors.push(`${field} must be a whole number between ${min} and ${max}`);
  }
}

/**
 * Validate a full function definition. `existing` (for updates) supplies values for any
 * field the request leaves out; the name can never change.
 * Returns { value, errors }.
 */
export function validateFunction(body, { reservedBuckets = [], existing = null } = {}) {
  const errors = [];
  if (body === null || typeof body !== 'object' || Array.isArray(body)) {
    return { value: null, errors: ['request body must be a JSON object'] };
  }
  const base = existing || { ...DEFAULTS, trigger: { ...DEFAULTS.trigger } };
  const trigger = { ...base.trigger, ...(body.trigger || {}) };
  const v = {
    name: existing ? existing.name : body.name,
    code: body.code ?? base.code,
    runtime: body.runtime ?? base.runtime ?? 'python',
    memoryMb: body.memoryMb ?? base.memoryMb,
    timeoutS: body.timeoutS ?? base.timeoutS,
    policy: body.policy ?? base.policy,
    cooldownS: body.cooldownS ?? base.cooldownS,
    maxReplicas: body.maxReplicas ?? base.maxReplicas,
    trigger: {
      type: trigger.type,
      bucket: trigger.type === 'storage' ? trigger.bucket : null,
      prefix: trigger.type === 'storage' ? (trigger.prefix || '') : '',
      suffix: trigger.type === 'storage' ? (trigger.suffix || '') : '',
    },
  };

  if (existing && body.name !== undefined && body.name !== existing.name) {
    errors.push('name cannot be changed; create a new function instead');
  }
  if (typeof v.name !== 'string' || !NAME_RE.test(v.name)) {
    errors.push('name must be 1-30 characters: lowercase letters, digits and dashes, starting with a letter');
  } else if (v.name.startsWith('detect')) {
    errors.push('names starting with "detect" are reserved for the built-in detection functions');
  }
  if (typeof v.code !== 'string' || v.code.trim() === '') {
    errors.push('code is required');
  } else {
    if (Buffer.byteLength(v.code) > MAX_CODE_BYTES) errors.push('code must be at most 512 KB');
    if (!/^\s*def\s+handle\s*\(/m.test(v.code)) errors.push('code must define a top-level function: def handle(data, event)');
  }
  if (!RUNTIMES.includes(v.runtime)) errors.push(`runtime must be one of: ${RUNTIMES.join(', ')}`);
  intIn(errors, 'memoryMb', v.memoryMb, 128, 4096);
  intIn(errors, 'timeoutS', v.timeoutS, 1, 900);
  intIn(errors, 'cooldownS', v.cooldownS, 5, 3600);
  intIn(errors, 'maxReplicas', v.maxReplicas, 1, 50);
  if (!POLICIES.includes(v.policy)) errors.push(`policy must be one of: ${POLICIES.join(', ')}`);
  if (!['storage', 'http'].includes(v.trigger.type)) {
    errors.push('trigger.type must be "storage" or "http"');
  } else if (v.trigger.type === 'storage') {
    if (typeof v.trigger.bucket !== 'string' || !BUCKET_RE.test(v.trigger.bucket)) {
      errors.push('trigger.bucket must be a valid bucket name (3-63 lowercase letters, digits, dots, dashes)');
    } else if (reservedBuckets.includes(v.trigger.bucket)) {
      errors.push(`trigger.bucket cannot be "${v.trigger.bucket}" (reserved; using it could trigger functions on their own output)`);
    }
    for (const f of ['prefix', 'suffix']) {
      if (typeof v.trigger[f] !== 'string' || v.trigger[f].length > 200) errors.push(`trigger.${f} must be a string of at most 200 characters`);
    }
  }
  return { value: errors.length ? null : v, errors };
}
