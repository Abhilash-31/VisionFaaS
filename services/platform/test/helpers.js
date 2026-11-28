// Starts throwaway PostgreSQL, Redis and S3 (moto) servers for the integration tests.
import { spawn, execFileSync } from 'node:child_process';
import { mkdtempSync, rmSync, existsSync } from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';

const PG_BIN = ['/usr/lib/postgresql/16/bin', '/opt/homebrew/opt/postgresql@16/bin', '/usr/local/opt/postgresql@16/bin']
  .find((d) => existsSync(path.join(d, 'initdb')));

export const haveServers = () => {
  const has = (b) => { try { execFileSync('which', [b], { stdio: 'ignore' }); return true; } catch { return false; } };
  return Boolean(PG_BIN) && has('redis-server') && has('moto_server');
};

export function freePort() {
  return new Promise((resolve) => {
    const s = net.createServer().listen(0, '127.0.0.1', () => {
      const { port } = s.address();
      s.close(() => resolve(port));
    });
  });
}

async function waitPort(port, ms = 20000) {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    const ok = await new Promise((r) => {
      const c = net.connect(port, '127.0.0.1', () => { c.end(); r(true); });
      c.on('error', () => r(false));
    });
    if (ok) return;
    await new Promise((r) => setTimeout(r, 100));
  }
  throw new Error(`port ${port} never opened`);
}

export async function startServers() {
  const procs = [];
  const dir = mkdtempSync(path.join(os.tmpdir(), 'vf-pg-'));
  const asPostgres = process.getuid?.() === 0; // initdb refuses to run as root
  const run = (cmd, args, opts = {}) => {
    if (asPostgres) return spawn('runuser', ['-u', 'postgres', '--', cmd, ...args], opts);
    return spawn(cmd, args, opts);
  };
  if (asPostgres) execFileSync('chown', ['postgres', dir]);
  const pgPort = await freePort();
  await new Promise((res, rej) => {
    const p = run(path.join(PG_BIN, 'initdb'), ['-D', dir, '-U', 'visionfaas', '--auth=trust', '-E', 'UTF8'], { stdio: 'ignore' });
    p.on('exit', (c) => (c === 0 ? res() : rej(new Error(`initdb exited ${c}`))));
  });
  procs.push(run(path.join(PG_BIN, 'postgres'), ['-D', dir, '-p', String(pgPort), '-k', dir, '-h', '127.0.0.1'], { stdio: 'ignore' }));
  const redisPort = await freePort();
  procs.push(spawn('redis-server', ['--port', String(redisPort), '--save', ''], { stdio: 'ignore' }));
  const s3Port = await freePort();
  procs.push(spawn('moto_server', ['-p', String(s3Port)], { stdio: 'ignore' }));
  await Promise.all([waitPort(pgPort), waitPort(redisPort), waitPort(s3Port)]);
  await new Promise((r) => setTimeout(r, 300));
  execFileSync(asPostgres ? 'runuser' : path.join(PG_BIN, 'createdb'),
    asPostgres ? ['-u', 'postgres', '--', path.join(PG_BIN, 'createdb'), '-h', '127.0.0.1', '-p', String(pgPort), '-U', 'visionfaas', 'visionfaas']
      : ['-h', '127.0.0.1', '-p', String(pgPort), '-U', 'visionfaas', 'visionfaas']);
  return {
    pgPort, redisPort, s3Port,
    async stop() {
      for (const p of procs) p.kill('SIGTERM');
      await new Promise((r) => setTimeout(r, 500));
      rmSync(dir, { recursive: true, force: true });
    },
  };
}

/** In-memory stand-in for the Kubernetes client. */
export function fakeKube() {
  const applied = new Map();
  return {
    applied,
    calls: [],
    async apply(resources) {
      this.calls.push(['apply', resources.map((r) => `${r.kind}/${r.metadata.name}`)]);
      for (const r of resources) applied.set(`${r.kind}/${r.metadata.name}`, r);
    },
    async remove(fn) {
      this.calls.push(['remove', fn]);
      for (const k of [...applied.keys()]) if (k.endsWith(`fn-${fn}`) || k.endsWith(`fn-${fn}-code`)) applied.delete(k);
    },
    async replicas() {
      const out = {};
      for (const [k, r] of applied) if (r.kind === 'Deployment') out[r.metadata.labels['visionfaas.io/function']] = { desired: 1, ready: 0 };
      return out;
    },
    async pods() {
      return { total: 0, ready: 0, problems: [] };
    },
    async podEvents() {
      return [];
    },
    async setCooldown(fn, seconds) {
      this.calls.push(['setCooldown', fn, seconds]);
    },
  };
}
