// O4 monitoring: cold-start breakdown, pod tracking, metrics from Redis, alert store, gateway metrics.
import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { Redis } from 'ioredis';
import { loadConfig } from '../src/config.js';
import { createGateway } from '../src/gateway.js';
import {
  coldStartBreakdown, createAlertStore, createMonitor, createPodTracker, parseGoDuration, pullSecondsFromEvents, STEPS,
} from '../src/monitor.js';
import { createQueue } from '../src/queue.js';
import { haveServers, startServers } from './helpers.js';

test('parse kubelet pull times', () => {
  assert.equal(parseGoDuration('1.357s'), 1.357);
  assert.equal(parseGoDuration('512ms'), 0.512);
  assert.equal(parseGoDuration('1m2.5s'), 62.5);
  assert.equal(parseGoDuration('soon'), null);
  const pulled = (message) => ({ reason: 'Pulled', message });
  assert.equal(pullSecondsFromEvents([pulled('Container image "x" already present on machine')]), 0);
  assert.equal(pullSecondsFromEvents([{ reason: 'Scheduled' }, pulled('Successfully pulled image "x:1" in 1.357s (1.357s including waiting). Image size: 1 bytes.')]), 1.357);
  assert.equal(pullSecondsFromEvents([{ reason: 'Created' }]), null);
});

const T0 = 1_800_000_000;
const coldResult = {
  job_id: 'j1', pod: 'fn-a-1', queue_wait_ms: 1700,
  startup: { process_start: T0 + 1.5, imports_done: T0 + 1.9, model_loaded: T0 + 1.95, ready: T0 + 2.0 },
  timings: { dequeued: T0 + 2.0, fetched: T0 + 2.01, handled: T0 + 2.11, stored: T0 + 2.13, done: T0 + 2.14 },
};

test('cold-start breakdown adds up to the total', () => {
  // job queued at T0+0.3, pod created T0+1.0, scheduled T0+1.01, no pull
  const b = coldStartBreakdown({ result: coldResult, pod: { created: T0 + 1.0, scheduled: T0 + 1.01 }, pullS: 0 });
  assert.equal(b.total, 1.84);
  assert.deepEqual(Object.keys(b.steps), STEPS);
  assert.equal(b.steps.activation, 0.7);
  assert.equal(b.steps.scheduling, 0.01);
  assert.equal(b.steps.image_pull, 0);
  assert.equal(b.steps.container_start, 0.89);
  assert.equal(b.steps.model_load, 0.05);
  assert.equal(b.steps.connect, 0.05);
  assert.equal(b.steps.inference, 0.1);
  const sum = Object.values(b.steps).reduce((x, y) => x + y, 0);
  assert.ok(Math.abs(sum - b.total) < 0.005, `${sum} vs ${b.total}`);
  // with a pull, container start shrinks by the pull time
  const p = coldStartBreakdown({ result: coldResult, pod: { created: T0 + 1.0, scheduled: T0 + 1.01 }, pullS: 0.5 });
  assert.equal(p.steps.image_pull, 0.5);
  assert.equal(p.steps.container_start, 0.39);
});

const podObj = (name, fn, { created, node, running, isReady, deleting } = {}) => ({
  metadata: {
    name, labels: { 'visionfaas.io/function': fn }, creationTimestamp: new Date(created * 1000).toISOString(),
    ...(deleting ? { deletionTimestamp: new Date().toISOString() } : {}),
  },
  spec: node ? { nodeName: 'n1' } : {},
  status: {
    conditions: isReady ? [{ type: 'Ready', status: 'True' }] : [],
    containerStatuses: running ? [{ state: { running: { startedAt: new Date(created * 1000).toISOString() } }, restartCount: 0 }] : [],
  },
});

test('pod tracker: live times, ready intervals, problems', () => {
  let clock = T0 + 10.25;
  const tr = createPodTracker({ now: () => clock });
  tr.event('ADDED', podObj('p1', 'a', { created: T0 + 10 }));
  clock += 0.01;
  tr.event('MODIFIED', podObj('p1', 'a', { created: T0 + 10, node: true }));
  clock += 0.5;
  tr.event('MODIFIED', podObj('p1', 'a', { created: T0 + 10, node: true, running: true }));
  clock += 0.6;
  tr.event('MODIFIED', podObj('p1', 'a', { created: T0 + 10, node: true, running: true, isReady: true }));
  const p = tr.get('p1');
  assert.ok(p.live);
  assert.equal(p.created, T0 + 10.25);
  assert.equal(Math.round((p.scheduled - p.created) * 1000), 10);
  assert.ok(p.ready > p.started);
  assert.equal(tr.readyPodAt('a', T0 + 9, 'other'), false, 'not ready yet');
  assert.equal(tr.readyPodAt('a', T0 + 12, 'other'), true);
  assert.equal(tr.readyPodAt('a', T0 + 12, 'p1'), false, 'the pod itself does not count');
  assert.deepEqual(tr.current('a'), { total: 1, ready: 1, problems: 0 });
  // a pod that existed before the watch started uses the API timestamps
  tr.event('ADDED', podObj('old', 'a', { created: T0 - 500, node: true, running: true, isReady: true }));
  assert.equal(tr.get('old').live, false);
  assert.equal(tr.get('old').created, T0 - 500);
  clock += 5;
  tr.event('DELETED', podObj('p1', 'a', { created: T0 + 10, deleting: true }));
  assert.equal(tr.readyPodAt('a', clock + 1, 'old'), false, 'deleted pods do not count');
  // a crash-looping pod is a problem
  const crash = podObj('p2', 'b', { created: clock });
  crash.status.containerStatuses = [{ state: { waiting: { reason: 'CrashLoopBackOff' } }, restartCount: 3 }];
  tr.event('ADDED', crash);
  assert.equal(tr.current('b').problems, 1);
});

// ---------------------------------------------------------------- with Redis
const skip = !haveServers() && 'needs redis-server (and postgres, moto_server for the helper)';
let servers, redis, queue;
before(async () => {
  if (skip) return;
  servers = await startServers();
  redis = new Redis({ host: '127.0.0.1', port: servers.redisPort });
  queue = createQueue(loadConfig({ REDIS_HOST: '127.0.0.1', REDIS_PORT: String(servers.redisPort) }));
});
after(async () => {
  if (skip) return;
  redis.disconnect();
  await queue.close();
  await servers.stop();
});

test('monitor: counts invocations, classifies cold starts, records the breakdown', { skip }, async () => {
  const fns = [{ name: 'a', policy: 'scale-to-zero', runtime: 'python', trigger: { type: 'storage' }, status: 'ready', cooldownS: 60, maxReplicas: 10 }];
  const kube = {
    async replicas() { return { a: { desired: 1, ready: 1 } }; },
    async podEvents() { return [{ reason: 'Pulled', message: 'Container image "x" already present on machine' }]; },
  };
  let clock = T0 + 1.0;
  const mon = createMonitor({ db: { list: async () => fns }, queue, kube, now: () => clock, log: { warn() {} } });
  // history from before the monitor started is not counted
  await redis.lpush('invocations:a', JSON.stringify({ job_id: 'old', status: 'ok', cold: false, duration_ms: 5, ts: T0 - 100 }));
  assert.equal(await mon.poll(), 0);

  // pod fn-a-1 is created at T0+1.0 (live), scheduled at +1.01, ready at +2.0
  mon.tracker.event('ADDED', podObj('fn-a-1', 'a', { created: T0 + 1 }));
  clock = T0 + 1.01;
  mon.tracker.event('MODIFIED', podObj('fn-a-1', 'a', { created: T0 + 1, node: true }));
  clock = T0 + 2.0;
  mon.tracker.event('MODIFIED', podObj('fn-a-1', 'a', { created: T0 + 1, node: true, running: true, isReady: true }));

  await redis.set('result:j1', JSON.stringify(coldResult));
  const cold = { job_id: 'j1', pod: 'fn-a-1', status: 'ok', cold: true, trigger: 'storage', duration_ms: 140, queue_wait_ms: 1700, ts: T0 + 2.14 };
  const warm = { job_id: 'j2', pod: 'fn-a-1', status: 'ok', cold: false, trigger: 'http', duration_ms: 90, queue_wait_ms: 2, ts: T0 + 3 };
  const failed = { job_id: 'j3', pod: 'fn-a-1', status: 'error', cold: false, trigger: 'http', duration_ms: 3, queue_wait_ms: 1, ts: T0 + 4 };
  await redis.lpush('invocations:a', JSON.stringify(cold), JSON.stringify(warm), JSON.stringify(failed));
  assert.equal(await mon.poll(), 3);
  assert.equal(await mon.poll(), 0, 'nothing is counted twice');

  // first job on a pod added while fn-a-1 was ready = scale-out, not a cold start
  clock = T0 + 5;
  mon.tracker.event('ADDED', podObj('fn-a-2', 'a', { created: T0 + 5 }));
  await redis.lpush('invocations:a', JSON.stringify({ job_id: 'j4', pod: 'fn-a-2', status: 'ok', cold: true, trigger: 'storage', duration_ms: 100, queue_wait_ms: 3000, ts: T0 + 6 }));
  assert.equal(await mon.poll(), 1);

  await redis.rpush('fn:a', 'x', 'y');
  const text = await mon.register.metrics();
  assert.match(text, /visionfaas_invocations_total\{function="a",trigger="storage",status="ok",start="cold"\} 1/);
  assert.match(text, /visionfaas_invocations_total\{function="a",trigger="http",status="ok",start="warm"\} 1/);
  assert.match(text, /visionfaas_invocations_total\{function="a",trigger="http",status="error",start="warm"\} 1/);
  assert.match(text, /visionfaas_invocations_total\{function="a",trigger="storage",status="ok",start="new_pod"\} 1/);
  assert.match(text, /visionfaas_coldstart_seconds_count\{function="a"\} 1/);
  assert.match(text, /visionfaas_coldstart_step_seconds_sum\{function="a",step="activation"\} 0\.7/);
  assert.match(text, /visionfaas_queue_length\{function="a"\} 2/);
  assert.match(text, /visionfaas_function_replicas\{function="a",state="desired"\} 1/);
  assert.match(text, /visionfaas_function_cooldown_seconds\{function="a"\} 60/);
  assert.match(text, /visionfaas_function_info\{function="a",policy="scale-to-zero",runtime="python",trigger="storage",status="ready"\} 1/);

  const [b] = await mon.coldstarts('a');
  assert.equal(b.job_id, 'j1');
  assert.equal(b.steps.activation, 0.7);
  assert.equal(b.pull_known, true);
});

test('alert store: firing first, resolved kept for a while', { skip }, async () => {
  const store = createAlertStore(redis);
  const alert = (status, name, startsAt) => ({
    status, fingerprint: name, labels: { alertname: name, severity: 'warning', function: 'a' },
    annotations: { summary: `${name} summary` }, startsAt, endsAt: status === 'resolved' ? new Date().toISOString() : '0001-01-01T00:00:00Z',
  });
  assert.equal(await store.receive({ alerts: [alert('firing', 'A', '2026-10-26T10:00:00Z'), alert('firing', 'B', '2026-10-26T11:00:00Z')] }), 2);
  await store.receive({ alerts: [alert('resolved', 'A', '2026-10-26T10:00:00Z')] });
  const list = await store.list();
  assert.deepEqual(list.map((a) => [a.name, a.status]), [['B', 'firing'], ['A', 'resolved']]);
  assert.equal(list[0].summary, 'B summary');
  assert.equal(await store.receive({}), 0);
});

test('gateway exposes request and event metrics', { skip }, async () => {
  const cfg = loadConfig({ WEBHOOK_TOKEN: 'tok' });
  const registry = { async get() { return null; }, async matching() { return []; } };
  const app = createGateway({ registry, queue, storage: {}, cfg, log: { info() {} } });
  const server = await new Promise((resolve) => { const s = app.listen(0, '127.0.0.1', () => resolve(s)); });
  const url = `http://127.0.0.1:${server.address().port}`;
  try {
    const ev = { Records: [{ eventName: 's3:ObjectCreated:Put', s3: { bucket: { name: 'u' }, object: { key: 'k', eTag: 'e' } } }] };
    const post = (path, body, headers) => fetch(url + path, { method: 'POST', headers: { 'content-type': 'application/json', ...headers }, body: JSON.stringify(body) });
    await post('/events/storage', ev, {});
    await post('/events/storage', ev, { authorization: 'Bearer tok' });
    await post('/events/storage', ev, { authorization: 'Bearer tok' });
    await post('/invoke/nobody', {}, {});
    const text = await (await fetch(`${url}/metrics`)).text();
    assert.match(text, /visionfaas_gateway_storage_events_total\{outcome="unauthorized"\} 1/);
    assert.match(text, /visionfaas_gateway_storage_events_total\{outcome="unmatched"\} 1/);
    assert.match(text, /visionfaas_gateway_storage_events_total\{outcome="duplicate"\} 1/);
    assert.match(text, /visionfaas_gateway_invoke_requests_total\{function="nobody",code="404"\} 1/);
  } finally {
    server.close();
  }
});
