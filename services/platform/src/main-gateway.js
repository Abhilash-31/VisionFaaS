import client from 'prom-client';
import { loadConfig } from './config.js';
import { createDb } from './db.js';
import { createGateway } from './gateway.js';
import { createQueue } from './queue.js';
import { createRegistry } from './registry.js';
import { createStorage } from './storage.js';

const cfg = loadConfig();
const db = createDb(cfg);
const registry = createRegistry(db, { cacheMs: cfg.registryCacheMs });
const register = new client.Registry();
client.collectDefaultMetrics({ register, prefix: 'visionfaas_gateway_' });
const app = createGateway({ registry, queue: createQueue(cfg), storage: createStorage(cfg), cfg, register });
const server = app.listen(cfg.port, () => console.log(JSON.stringify({ event: 'listening', service: 'gateway', port: cfg.port })));
process.on('SIGTERM', () => server.close(() => process.exit(0)));
