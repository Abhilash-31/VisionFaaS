// PostgreSQL access for the function registry.
import pg from 'pg';

const SCHEMA = `
CREATE TABLE IF NOT EXISTS functions (
  name            TEXT PRIMARY KEY,
  code            TEXT NOT NULL,
  memory_mb       INTEGER NOT NULL,
  timeout_s       INTEGER NOT NULL,
  trigger_type    TEXT NOT NULL CHECK (trigger_type IN ('storage', 'http')),
  trigger_bucket  TEXT,
  trigger_prefix  TEXT NOT NULL DEFAULT '',
  trigger_suffix  TEXT NOT NULL DEFAULT '',
  policy          TEXT NOT NULL,
  cooldown_s      INTEGER NOT NULL,
  max_replicas    INTEGER NOT NULL,
  status          TEXT NOT NULL DEFAULT 'deploying',
  status_message  TEXT NOT NULL DEFAULT '',
  version         INTEGER NOT NULL DEFAULT 1,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE functions ADD COLUMN IF NOT EXISTS runtime TEXT NOT NULL DEFAULT 'python';
-- O6 added Policy C2 (adaptive-pct): replace the original list of allowed policies.
ALTER TABLE functions DROP CONSTRAINT IF EXISTS functions_policy_check;
ALTER TABLE functions ADD CONSTRAINT functions_policy_check
  CHECK (policy IN ('scale-to-zero', 'warm-pool', 'adaptive', 'adaptive-pct'));`;

export function rowToFunction(r) {
  return {
    name: r.name,
    code: r.code,
    runtime: r.runtime,
    memoryMb: r.memory_mb,
    timeoutS: r.timeout_s,
    trigger: { type: r.trigger_type, bucket: r.trigger_bucket, prefix: r.trigger_prefix, suffix: r.trigger_suffix },
    policy: r.policy,
    cooldownS: r.cooldown_s,
    maxReplicas: r.max_replicas,
    status: r.status,
    statusMessage: r.status_message,
    version: r.version,
    createdAt: r.created_at,
    updatedAt: r.updated_at,
  };
}

const COLS = (f) => [f.code, f.memoryMb, f.timeoutS, f.trigger.type, f.trigger.bucket, f.trigger.prefix,
  f.trigger.suffix, f.policy, f.cooldownS, f.maxReplicas, f.runtime];

export function createDb(cfg) {
  const pool = new pg.Pool({ ...cfg.postgres, max: 5 });
  return {
    pool,
    async migrate() {
      await pool.query(SCHEMA);
    },
    async list() {
      const { rows } = await pool.query('SELECT * FROM functions ORDER BY name');
      return rows.map(rowToFunction);
    },
    async get(name) {
      const { rows } = await pool.query('SELECT * FROM functions WHERE name = $1', [name]);
      return rows[0] ? rowToFunction(rows[0]) : null;
    },
    /** Returns the new function, or null if the name is taken. */
    async insert(f) {
      const { rows } = await pool.query(
        `INSERT INTO functions (name, code, memory_mb, timeout_s, trigger_type, trigger_bucket, trigger_prefix,
           trigger_suffix, policy, cooldown_s, max_replicas, runtime)
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
         ON CONFLICT (name) DO NOTHING RETURNING *`,
        [f.name, ...COLS(f)],
      );
      return rows[0] ? rowToFunction(rows[0]) : null;
    },
    async update(f) {
      const { rows } = await pool.query(
        `UPDATE functions SET code = $2, memory_mb = $3, timeout_s = $4, trigger_type = $5, trigger_bucket = $6,
           trigger_prefix = $7, trigger_suffix = $8, policy = $9, cooldown_s = $10, max_replicas = $11, runtime = $12,
           status = 'deploying', status_message = '', version = version + 1, updated_at = now()
         WHERE name = $1 RETURNING *`,
        [f.name, ...COLS(f)],
      );
      return rows[0] ? rowToFunction(rows[0]) : null;
    },
    async setStatus(name, status, message = '') {
      const { rows } = await pool.query(
        'UPDATE functions SET status = $2, status_message = $3, updated_at = now() WHERE name = $1 RETURNING *',
        [name, status, message],
      );
      return rows[0] ? rowToFunction(rows[0]) : null;
    },
    async remove(name) {
      const { rowCount } = await pool.query('DELETE FROM functions WHERE name = $1', [name]);
      return rowCount > 0;
    },
    async close() {
      await pool.end();
    },
  };
}
