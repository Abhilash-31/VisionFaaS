// API + gateway against real PostgreSQL, Redis and an S3 emulator; Kubernetes is faked.
import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { Redis } from 'ioredis';
import { createApi } from '../src/api.js';
import { loadConfig } from '../src/config.js';
import { createDb } from '../src/db.js';
import { createGateway } from '../src/gateway.js';
import { createQueue } from '../src/queue.js';
import { createRegistry } from '../src/registry.js';
import { createStorage } from '../src/storage.js';
import { fakeKube, haveServers, startServers } from './helpers.js';

const skip = !haveServers() && 'needs postgres, redis-server and moto_server';
const CODE = 'def handle(data, event):\n    return data[:10]\n';
const quiet = { info() {}, warn() {}, error() {} };
let servers, db, queue, kube, redis, api, gw, apiUrl, gwUrl;

async function listen(app) {
  return new Promise((resolve) => {
    const s = app.listen(0, '127.0.0.1', () => resolve(s));
  });
}

before(async () => {
  if (skip) return;
  servers = await startServers();
  const cfg = loadConfig({
    POSTGRES_HOST: '127.0.0.1', POSTGRES_PORT: String(servers.pgPort), POSTGRES_USER: 'visionfaas',
    REDIS_HOST: '127.0.0.1', REDIS_PORT: String(servers.redisPort),
    S3_ENDPOINT: `http://127.0.0.1:${servers.s3Port}`, AWS_ACCESS_KEY_ID: 't', AWS_SECRET_ACCESS_KEY: 't',
    WEBHOOK_TOKEN: 'secret', REGISTRY_CACHE_MS: '0',
  });
  db = createDb(cfg);
  await db.migrate();
  queue = createQueue(cfg);
  kube = fakeKube();
  redis = new Redis({ host: '127.0.0.1', port: servers.redisPort });
  const storage = createStorage(cfg);
  const registry = createRegistry(db, { cacheMs: 0 });
  gw = await listen(createGateway({ registry, queue, storage, cfg, log: quiet }));
  gwUrl = `http://127.0.0.1:${gw.address().port}`;
  cfg.gatewayUrl = gwUrl;
  api = await listen(createApi({ db, kube, storage, queue, cfg, log: quiet }));
  apiUrl = `http://127.0.0.1:${api.address().port}`;
});

after(async () => {
  if (skip) return;
  api.close();
  gw.close();
  redis.disconnect();
  await queue.close();
  await db.close();
  await servers.stop();
});

const post = (url, body, headers = { 'content-type': 'application/json' }) =>
  fetch(url, { method: 'POST', headers, body: typeof body === 'string' || body instanceof Uint8Array ? body : JSON.stringify(body) });

/** Pretend to be the function runtime: take one job and answer it. */
async function fakeWorker(fn, extra = {}) {
  const [, raw] = await redis.blpop(`fn:${fn}`, 10);
  const job = JSON.parse(raw);
  const summary = { job_id: job.job_id, function: fn, key: job.key, status: 'ok', cold: true, duration_ms: 12.5, ...extra };
  await redis.multi()
    .set(`result:${job.job_id}`, JSON.stringify(summary))
    .rpush(`done:${job.job_id}`, '1')
    .lpush(`invocations:${fn}`, JSON.stringify(summary))
    .exec();
  return job;
}

test('function lifecycle, storage trigger, HTTP trigger', { skip }, async () => {
  // register
  let res = await post(`${apiUrl}/api/functions`, { name: 'thumb', code: CODE, trigger: { type: 'storage', bucket: 'uploads', prefix: 'photos/' } });
  assert.equal(res.status, 201);
  let fn = await res.json();
  assert.equal(fn.status, 'ready', fn.statusMessage);
  assert.deepEqual(kube.calls.at(-1), ['apply', ['ConfigMap/fn-thumb-code', 'Deployment/fn-thumb', 'ScaledObject/fn-thumb']]);

  res = await post(`${apiUrl}/api/functions`, { name: 'thumb', code: CODE });
  assert.equal(res.status, 409);
  res = await post(`${apiUrl}/api/functions`, { name: 'x', code: 'nope' });
  assert.equal(res.status, 400);
  assert.ok((await res.json()).details.length >= 1);
  res = await post(`${apiUrl}/api/functions`, '{bad json');
  assert.equal(res.status, 400);

  res = await fetch(`${apiUrl}/api/functions`);
  const list = await res.json();
  assert.equal(list.length, 1);
  assert.equal(list[0].code, undefined);
  assert.deepEqual(list[0].replicas, { desired: 1, ready: 0 });

  // upload through the API -> gateway -> queue (prefix matches)
  const img = new Uint8Array([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]);
  res = await post(`${apiUrl}/api/upload?bucket=uploads&key=photos/a.jpg`, img, { 'content-type': 'image/jpeg' });
  assert.equal(res.status, 201);
  assert.equal((await res.json()).notified, true);
  const job = await fakeWorker('thumb');
  assert.equal(job.key, 'photos/a.jpg');
  assert.equal(job.trigger, 'storage');
  assert.ok(job.enqueued_at >= job.received_at);
  assert.ok(await redis.zscore('arrivals:thumb', job.job_id), 'arrival recorded for Policy C');
  let act = await (await fetch(`${gwUrl}/keda/activity/thumb?window=2`)).json();
  assert.deepEqual(act, { arrivals: 1, window: 2 }, 'KEDA sees the recent request');
  await redis.zadd('arrivals:thumb', Date.now() / 1000 - 10, 'old-job');
  act = await (await fetch(`${gwUrl}/keda/activity/thumb?window=2`)).json();
  assert.equal(act.arrivals, 1, 'arrivals older than the window are not counted');
  assert.equal((await (await fetch(`${gwUrl}/keda/activity/nobody`)).json()).arrivals, 0);

  // prefix does not match -> nothing queued
  await post(`${apiUrl}/api/upload?bucket=uploads&key=other/b.jpg`, img, { 'content-type': 'image/jpeg' });
  assert.equal(await redis.llen('fn:thumb'), 0);

  // webhook auth + duplicate deliveries
  const event = { Records: [{ eventName: 's3:ObjectCreated:Put', s3: { bucket: { name: 'uploads' }, object: { key: 'photos%2Fc.jpg', eTag: 'abc' } } }] };
  res = await post(`${gwUrl}/events/storage`, event);
  assert.equal(res.status, 401);
  const auth = { 'content-type': 'application/json', authorization: 'Bearer secret' };
  assert.equal((await (await post(`${gwUrl}/events/storage`, event, auth)).json()).queued.length, 1);
  assert.equal((await (await post(`${gwUrl}/events/storage`, event, auth)).json()).queued.length, 0, 'duplicate dropped');
  await fakeWorker('thumb');

  // invocation history
  res = await fetch(`${apiUrl}/api/functions/thumb/invocations`);
  const inv = await res.json();
  assert.equal(inv.length, 2);
  assert.equal(inv[0].key, 'photos/c.jpg');

  // read the uploaded object back
  res = await fetch(`${apiUrl}/api/objects?bucket=uploads&key=photos/a.jpg`);
  assert.equal(res.status, 200);
  assert.deepEqual(new Uint8Array(await res.arrayBuffer()), img);
  assert.equal((await fetch(`${apiUrl}/api/objects?bucket=uploads&key=nope.jpg`)).status, 404);

  // HTTP trigger with wait=true
  const pending = post(`${gwUrl}/invoke/thumb?wait=true`, img, { 'content-type': 'image/png' });
  const httpJob = await fakeWorker('thumb', { output: { bucket: 'outputs', key: 'thumb/x.png' } });
  res = await pending;
  assert.equal(res.status, 200);
  const result = await res.json();
  assert.equal(result.job_id, httpJob.job_id);
  assert.equal(httpJob.bucket, 'http-inputs');
  assert.match(httpJob.key, /^invoke\/.+\.png$/);
  assert.equal((await post(`${gwUrl}/invoke/nobody`, img, { 'content-type': 'image/png' })).status, 404);

  // update rolls the pods (new code hash) and bumps the version
  const hash1 = kube.applied.get('Deployment/fn-thumb').spec.template.metadata.annotations['visionfaas.io/code-hash'];
  res = await fetch(`${apiUrl}/api/functions/thumb`, { method: 'PUT', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ memoryMb: 512, policy: 'warm-pool' }) });
  fn = await res.json();
  assert.equal(fn.version, 2);
  assert.equal(fn.runtime, 'python', 'runtime kept on update');
  assert.equal(fn.memoryMb, 512);
  assert.equal(kube.applied.get('ScaledObject/fn-thumb').spec.minReplicaCount, 1);
  assert.notEqual(kube.applied.get('Deployment/fn-thumb').spec.template.metadata.annotations['visionfaas.io/code-hash'], hash1);

  // delete
  res = await fetch(`${apiUrl}/api/functions/thumb`, { method: 'DELETE' });
  assert.equal(res.status, 204);
  assert.deepEqual(kube.calls.at(-1), ['remove', 'thumb']);
  assert.equal((await fetch(`${apiUrl}/api/functions/thumb`)).status, 404);
});

test('reserved buckets are refused for uploads', { skip }, async () => {
  const res = await post(`${apiUrl}/api/upload?bucket=outputs&key=x.jpg`, new Uint8Array([1]), { 'content-type': 'image/jpeg' });
  assert.equal(res.status, 400);
});

test('live demo endpoints: invoke from the dashboard, burst, reset history', { skip }, async () => {
  let res = await post(`${apiUrl}/api/functions`, { name: 'demo-x', code: CODE, policy: 'adaptive', trigger: { type: 'http' } });
  assert.equal(res.status, 201);
  const img = new Uint8Array([9, 8, 7, 6, 5, 4, 3, 2, 1]);

  // an image, waiting for the result (the runtime's result comes back with the enqueue time)
  const pending = post(`${apiUrl}/api/invoke/demo-x?wait=true`, img, { 'content-type': 'image/jpeg' });
  const job = await fakeWorker('demo-x', { value: { detections: [] } });
  res = await pending;
  assert.equal(res.status, 200);
  const result = await res.json();
  assert.equal(result.job_id, job.job_id);
  assert.deepEqual(result.value, { detections: [] });
  assert.ok(result.enqueuedAt > 0);
  assert.equal(job.bucket, 'http-inputs');
  assert.match(job.key, /^demo\/.+\.jpg$/);
  assert.ok(await redis.zscore('arrivals:demo-x', job.job_id), 'counts as an arrival (KEDA, Policy C)');

  // by reference, without waiting
  res = await post(`${apiUrl}/api/invoke/demo-x`, { bucket: 'inputs', key: 'samples/dog.jpg' });
  assert.equal(res.status, 202);
  assert.equal(JSON.parse(await redis.lpop('fn:demo-x')).key, 'samples/dog.jpg');
  assert.equal((await post(`${apiUrl}/api/invoke/demo-x`, { bucket: 'inputs' })).status, 400);
  assert.equal((await post(`${apiUrl}/api/invoke/nobody`, img, { 'content-type': 'image/jpeg' })).status, 404);

  // burst: many jobs at once, capped at 500
  res = await post(`${apiUrl}/api/demo/burst`, { function: 'demo-x', count: 25 });
  assert.equal(res.status, 202);
  assert.equal((await res.json()).queued, 25);
  assert.equal(await redis.llen('fn:demo-x'), 25);
  assert.equal((await (await post(`${apiUrl}/api/demo/burst`, { function: 'demo-x', count: 9999 })).json()).queued, 500);
  await redis.del('fn:demo-x');

  // reset history: the adaptive policy forgets the arrivals and its state
  await redis.hset('policy:demo-x', { cooldownS: 12 });
  res = await post(`${apiUrl}/api/functions/demo-x/reset-history`, {});
  assert.equal(res.status, 200);
  assert.equal(await redis.exists('arrivals:demo-x', 'policy:demo-x'), 0);

  await fetch(`${apiUrl}/api/functions/demo-x`, { method: 'DELETE' });
});
