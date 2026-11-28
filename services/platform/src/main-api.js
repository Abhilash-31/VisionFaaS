import { createApi } from './api.js';
import { loadConfig } from './config.js';
import { createDb } from './db.js';
import client from 'prom-client';
import { createKube } from './k8s.js';
import { createAlertStore, createMonitor } from './monitor.js';
import { createPolicyController } from './policy.js';
import { createQueue } from './queue.js';
import { createStorage } from './storage.js';

const cfg = loadConfig();
const db = createDb(cfg);
for (let attempt = 1; ; attempt += 1) {
  try {
    await db.migrate();
    break;
  } catch (e) {
    if (attempt >= 30) throw e;
    console.warn(`database not ready (${e.message}); retrying`);
    await new Promise((r) => setTimeout(r, 2000));
  }
}
const kube = await createKube(cfg);
const queue = createQueue(cfg);
const monitor = createMonitor({ db, queue, kube });
client.collectDefaultMetrics({ register: monitor.register, prefix: 'visionfaas_api_' });
monitor.start().catch((e) => console.error('monitor failed to start', e));
const alerts = createAlertStore(queue.redis);
createPolicyController({ db, queue, kube }).start(); // Policy C (O5)
const app = createApi({ db, kube, storage: createStorage(cfg), queue, cfg, monitor, alerts });
const server = app.listen(cfg.port, () => console.log(JSON.stringify({ event: 'listening', service: 'api', port: cfg.port })));
process.on('SIGTERM', () => server.close(() => process.exit(0)));
