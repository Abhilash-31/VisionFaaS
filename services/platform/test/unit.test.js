import assert from 'node:assert/strict';
import { test } from 'node:test';
import { loadConfig, portOf } from '../src/config.js';
import { decodeKey, objectCreatedRecords } from '../src/gateway.js';
import { renderResources, summarizePods } from '../src/k8s.js';
import { validateFunction } from '../src/validate.js';

const CODE = 'import io\n\ndef handle(data, event):\n    return data\n';
const cfg = loadConfig({});
const reservedBuckets = cfg.reservedBuckets;

test('validate: defaults fill in, good definition passes', () => {
  const { value, errors } = validateFunction({ name: 'thumbnail', code: CODE }, { reservedBuckets });
  assert.deepEqual(errors, []);
  assert.equal(value.memoryMb, 256);
  assert.equal(value.runtime, 'python');
  assert.match(validateFunction({ name: 'x1', code: CODE, runtime: 'java' }).errors.join(), /runtime must be/);
  assert.equal(value.policy, 'scale-to-zero');
  assert.deepEqual(value.trigger, { type: 'storage', bucket: 'uploads', prefix: '', suffix: '' });
});

test('validate: rejects bad names, code, numbers, policy, reserved buckets', () => {
  const bad = validateFunction({
    name: 'Bad_Name', code: 'print(1)', memoryMb: 64, timeoutS: 0, policy: 'magic',
    trigger: { type: 'storage', bucket: 'outputs' },
  }, { reservedBuckets });
  assert.equal(bad.value, null);
  const joined = bad.errors.join(' | ');
  for (const part of ['name must', 'def handle', 'memoryMb', 'timeoutS', 'policy', 'reserved']) assert.match(joined, new RegExp(part));
  assert.match(validateFunction({ name: 'detect-x', code: CODE }).errors.join(), /reserved/);
});

test('validate: http trigger clears storage fields; updates keep the name', () => {
  const { value } = validateFunction({ name: 'echo', code: CODE, trigger: { type: 'http', bucket: 'x', prefix: 'p/' } });
  assert.deepEqual(value.trigger, { type: 'http', bucket: null, prefix: '', suffix: '' });
  const upd = validateFunction({ name: 'other', memoryMb: 512 }, { existing: value });
  assert.match(upd.errors.join(), /cannot be changed/);
  const ok = validateFunction({ memoryMb: 512 }, { existing: value });
  assert.equal(ok.value.memoryMb, 512);
  assert.equal(ok.value.code, CODE);
});

test('render: objects, names, policy mapping and code hash', () => {
  const fn = { name: 'thumb', code: CODE, memoryMb: 512, timeoutS: 20, policy: 'scale-to-zero', cooldownS: 60, maxReplicas: 7, version: 1, trigger: { type: 'storage', bucket: 'uploads', prefix: '', suffix: '' } };
  const [cm, dep, so] = renderResources(fn, cfg);
  assert.equal(cm.metadata.name, 'fn-thumb-code');
  assert.equal(cm.data['handler.py'], CODE);
  assert.equal(dep.metadata.name, 'fn-thumb');
  assert.equal(dep.spec.replicas, undefined, 'KEDA owns replicas');
  const c = dep.spec.template.spec.containers[0];
  const env = Object.fromEntries(c.env.filter((e) => e.value !== undefined).map((e) => [e.name, e.value]));
  assert.equal(env.QUEUE, 'fn:thumb');
  assert.equal(env.FUNCTION_TIMEOUT, '20');
  assert.equal(c.resources.limits.memory, '512Mi');
  assert.equal(c.resources.requests.memory, '128Mi');
  assert.equal(so.spec.minReplicaCount, 0);
  assert.equal(so.spec.cooldownPeriod, 60);
  assert.equal(so.spec.maxReplicaCount, 7);
  assert.equal(so.spec.pollingInterval, 1);
  assert.equal(so.spec.triggers[0].metadata.listName, 'fn:thumb');
  const activity = so.spec.triggers[1];
  assert.equal(activity.type, 'metrics-api');
  assert.equal(activity.metadata.url, 'http://gateway.visionfaas.svc.cluster.local:8080/keda/activity/thumb?window=2');
  assert.equal(activity.metadata.valueLocation, 'arrivals');
  assert.equal(activity.metadata.activationTargetValue, '0');
  assert.deepEqual(dep.spec.selector.matchLabels, { 'visionfaas.io/function': 'thumb' });
  assert.equal(dep.spec.template.metadata.labels['visionfaas.io/function'], 'thumb');

  assert.match(c.image, /runtime-python:/);
  assert.match(renderResources({ ...fn, runtime: 'python-onnx' }, cfg)[1].spec.template.spec.containers[0].image, /runtime-python-onnx:/);
  const warm = renderResources({ ...fn, policy: 'warm-pool' }, cfg)[2];
  assert.equal(warm.spec.minReplicaCount, 1);
  const h1 = dep.spec.template.metadata.annotations['visionfaas.io/code-hash'];
  const h2 = renderResources({ ...fn, code: CODE + '# changed\n' }, cfg)[1].spec.template.metadata.annotations['visionfaas.io/code-hash'];
  assert.notEqual(h1, h2, 'code change must roll the pods');
});

test('gateway: S3 event parsing and key decoding', () => {
  assert.equal(decodeKey('photos%2Fmy+cat.jpg'), 'photos/my cat.jpg');
  assert.equal(decodeKey('100%'), '100%');
  const recs = objectCreatedRecords({
    EventName: 's3:ObjectCreated:Put',
    Records: [
      { eventName: 's3:ObjectCreated:Put', s3: { bucket: { name: 'uploads' }, object: { key: 'photos%2Fa.jpg', eTag: 'e1' } } },
      { eventName: 's3:ObjectRemoved:Delete', s3: { bucket: { name: 'uploads' }, object: { key: 'b.jpg' } } },
      { eventName: 's3:ObjectCreated:Put', s3: { bucket: {}, object: { key: 'c.jpg' } } },
    ],
  });
  assert.deepEqual(recs, [{ bucket: 'uploads', key: 'photos/a.jpg', etag: 'e1' }]);
  assert.deepEqual(objectCreatedRecords(null), []);
});

test('config: ports survive Kubernetes service-link variables', () => {
  assert.equal(portOf('6379', 1), 6379);
  assert.equal(portOf('tcp://10.96.0.12:6379', 1), 6379);
  assert.equal(portOf(undefined, 5432), 5432);
  assert.equal(portOf('garbage', 5432), 5432);
  const cfg2 = loadConfig({ REDIS_PORT: 'tcp://10.96.0.12:6379', POSTGRES_PORT: 'tcp://10.96.0.13:5432' });
  assert.equal(cfg2.redis.port, 6379);
  assert.equal(cfg2.postgres.port, 5432);
});

test('render: function pods do not get service-link variables', () => {
  const fn = { name: 'f', code: CODE, memoryMb: 256, timeoutS: 30, policy: 'scale-to-zero', cooldownS: 60, maxReplicas: 10, version: 1, trigger: { type: 'http' } };
  assert.equal(renderResources(fn, cfg)[1].spec.template.spec.enableServiceLinks, false);
});

test('pods summary reports crash loops with the last error', () => {
  const s = summarizePods([
    { metadata: { name: 'a' }, status: { conditions: [{ type: 'Ready', status: 'True' }], containerStatuses: [{ state: { running: {} } }] } },
    { metadata: { name: 'b' }, status: { containerStatuses: [{ restartCount: 3, state: { waiting: { reason: 'CrashLoopBackOff' } }, lastState: { terminated: { message: 'RuntimeError: no handle' } } }] } },
  ]);
  assert.equal(s.ready, 1);
  assert.deepEqual(s.problems, [{ pod: 'b', reason: 'CrashLoopBackOff', message: 'RuntimeError: no handle', restarts: 3 }]);
});
