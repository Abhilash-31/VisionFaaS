// O5: Policy C (adaptive keep-alive) decision and controller.
import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { loadConfig } from '../src/config.js';
import { createPolicyController, decideCooldown, ewmaGap, POLICY_C_DEFAULTS, policyConfig, policyState } from '../src/policy.js';
import { createQueue } from '../src/queue.js';
import { haveServers, startServers } from './helpers.js';

const cfg = POLICY_C_DEFAULTS;
const every = (gap, n, t0 = 1000) => Array.from({ length: n }, (_, i) => t0 + i * gap);

test('EWMA of the gaps weights the newest gap by alpha', () => {
  assert.equal(ewmaGap([0], 0.3), null);
  assert.equal(ewmaGap([0, 10], 0.3), 10);
  assert.equal(ewmaGap([0, 10, 500], 0.3, 200), null, 'a gap over the break restarts it');
  assert.equal(ewmaGap([0, 500, 510, 530], 0.3, 200), 13);
  // gaps 10, 20: 0.3 * 20 + 0.7 * 10 = 13
  assert.ok(Math.abs(ewmaGap([0, 10, 30], 0.3) - 13) < 1e-9);
});

test('steady traffic: keep the pod 1.5x the gap', () => {
  const d = decideCooldown(every(8, 20), 60, cfg);
  assert.equal(d.reason, 'follows-traffic');
  assert.equal(d.expectedGapS, 8);
  assert.equal(d.cooldownS, 12);
});

test('very frequent traffic never goes below the minimum', () => {
  assert.equal(decideCooldown(every(1, 50), 60, cfg).cooldownS, cfg.minS);
});

test('sparse traffic: release the pod quickly', () => {
  const d = decideCooldown(every(400, 6), 60, cfg); // 1.5 * 400 = 600 > 300
  assert.equal(d.reason, 'sparse');
  assert.equal(d.cooldownS, cfg.minS);
});

test('a long pause restarts the average: a new burst is followed at once', () => {
  // two requests 20 minutes ago, then a burst every 8 s
  const times = [0, 30, ...every(8, 4, 1230)];
  const d = decideCooldown(times, 60, cfg);
  assert.equal(d.reason, 'follows-traffic');
  assert.equal(d.expectedGapS, 8);
  assert.equal(d.cooldownS, 12);
  // the first request after the pause: no rate yet, release quickly
  const first = decideCooldown([0, 8, 16, 1230], 60, cfg);
  assert.equal(first.reason, 'sparse');
  assert.equal(first.cooldownS, cfg.minS);
});

test('too few requests: keep the function\'s own cooldown', () => {
  const d = decideCooldown(every(5, 3), 60, cfg);
  assert.equal(d.reason, 'few-requests');
  assert.equal(d.cooldownS, 60);
});

test('a slowdown is followed within a few requests', () => {
  // 20 requests 5 s apart, then the gap grows to 60 s
  const times = [...every(5, 20), 1095 + 60, 1095 + 120, 1095 + 180];
  const d = decideCooldown(times, 60, cfg);
  assert.ok(d.expectedGapS > 30, `expected gap ${d.expectedGapS}`);
  assert.ok(d.cooldownS > 45 && d.cooldownS <= cfg.maxS, `cooldown ${d.cooldownS}`);
});

test('settings come from the environment', () => {
  const c = policyConfig({ POLICY_C_MIN_S: '5', POLICY_C_MARGIN: '2' });
  assert.equal(c.minS, 5);
  assert.equal(c.margin, 2);
  assert.equal(c.maxS, cfg.maxS);
});

// ---------------------------------------------------------------- with Redis
const skip = !haveServers() && 'needs redis-server (and postgres, moto_server for the helper)';
let servers, queue;
before(async () => {
  if (skip) return;
  servers = await startServers();
  queue = createQueue(loadConfig({ REDIS_HOST: '127.0.0.1', REDIS_PORT: String(servers.redisPort) }));
});
after(async () => {
  if (skip) return;
  await queue.close();
  await servers.stop();
});

test('controller: patches only adaptive functions, and only when the value moves', { skip }, async () => {
  const deployed = new Date(Date.UTC(2026, 9, 27, 10, 0, 0));
  const fns = [
    { name: 'c1', policy: 'adaptive', status: 'ready', cooldownS: 60, updatedAt: deployed },
    { name: 'a1', policy: 'scale-to-zero', status: 'ready', cooldownS: 60, updatedAt: deployed },
  ];
  const calls = [];
  const kube = { async setCooldown(fn, s) { calls.push([fn, s]); } };
  let clock = deployed.getTime() / 1000 + 300;
  const ctl = createPolicyController({ db: { list: async () => fns }, queue, kube, cfg, now: () => clock, log: {} });
  const r = queue.redis;
  // a1 gets traffic too, but is not adaptive
  for (const fn of ['c1', 'a1']) {
    for (const [i, t] of every(8, 20, clock - 200).entries()) await r.zadd(`arrivals:${fn}`, t, `${fn}-${i}`);
  }
  let out = await ctl.tick();
  assert.deepEqual(calls, [['c1', 12]], 'first decision after a deploy is applied');
  assert.equal(out.length, 1);
  assert.deepEqual(await policyState(r, 'c1'), { cooldownS: 12, decidedS: 12, reason: 'follows-traffic', expectedGapS: 8, arrivals: 20, updatedAt: clock });

  clock += 15;
  out = await ctl.tick();
  assert.equal(calls.length, 1, 'same traffic, no new patch');
  assert.equal(out[0].applied, false);

  // a redeploy resets KEDA to the start value, so the next tick applies again
  fns[0].updatedAt = new Date(clock * 1000);
  clock += 15;
  await ctl.tick();
  assert.deepEqual(calls.at(-1), ['c1', 12]);

  // the traffic stops being regular: 3 requests 400 s apart, older ones age out of the window
  await r.del('arrivals:c1');
  for (const [i, t] of every(400, 6, clock - 2000).entries()) await r.zadd('arrivals:c1', t, `s-${i}`);
  await ctl.tick();
  assert.deepEqual(calls.at(-1), ['c1', cfg.minS]);
  assert.equal((await policyState(r, 'c1')).reason, 'sparse');
});
