// O6: Policy C2 (adaptive-pct): idle time from a high percentile of the recent gaps.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { decideFor, decidePercentile, isAdaptive, POLICY_C_DEFAULTS, quantile } from '../src/policy.js';
import { scalingFor } from '../src/k8s.js';
import { validateFunction } from '../src/validate.js';

const cfg = POLICY_C_DEFAULTS;
const at = (gaps, t0 = 1000) => gaps.reduce((t, g) => [...t, t.at(-1) + g], [t0]);

test('quantile interpolates between the closest ranks', () => {
  assert.equal(quantile([], 0.5), null);
  assert.equal(quantile([7], 0.95), 7);
  assert.equal(quantile([1, 2, 3, 4, 5], 0.5), 3);
  assert.equal(quantile([5, 1, 4, 2, 3], 1), 5);
  assert.ok(Math.abs(quantile([0, 10], 0.95) - 9.5) < 1e-9);
});

test('too few gaps: the function own cooldown', () => {
  const d = decidePercentile(at([5, 5, 5]), 60, cfg);
  assert.deepEqual([d.cooldownS, d.reason], [60, 'few-requests']);
});

test('steady traffic: covers the long gaps, not the average', () => {
  // 17 gaps of 8 s and 3 of 30 s (15% long gaps): the 95th percentile is 30 s
  const gaps = [...Array(17).fill(8), 30, 30, 30];
  const d = decidePercentile(at(gaps), 60, cfg);
  const q = quantile(gaps, 0.95);
  assert.equal(d.reason, 'covers-gaps');
  assert.equal(d.cooldownS, Math.ceil(q * 1.1));
  assert.equal(d.cooldownS, 33);
  // with 1 long gap in 20, the 95th percentile stays near the short gaps
  assert.equal(decidePercentile(at([...Array(19).fill(8), 30]), 60, cfg).cooldownS, Math.ceil(quantile([...Array(19).fill(8), 30], 0.95) * 1.1));
});

test('bounded by the minimum and the maximum', () => {
  assert.equal(decidePercentile(at(Array(20).fill(1)), 60, cfg).cooldownS, cfg.minS);
  assert.equal(decidePercentile(at(Array(20).fill(900)), 60, cfg).cooldownS, cfg.maxS);
});

test('only the most recent gaps count', () => {
  const old = Array(200).fill(250);
  const d = decidePercentile(at([...old, ...Array(100).fill(4)]), 60, cfg);
  assert.equal(d.cooldownS, cfg.minS);
});

test('the controller picks the rule by policy; C2 is adaptive and scales to zero', () => {
  const times = at([...Array(19).fill(8), 30]);
  assert.equal(decideFor('adaptive', times, 60, cfg).reason, 'follows-traffic');
  assert.equal(decideFor('adaptive-pct', times, 60, cfg).reason, 'covers-gaps');
  assert.ok(isAdaptive('adaptive-pct') && isAdaptive('adaptive') && !isAdaptive('scale-to-zero'));
  assert.equal(scalingFor({ policy: 'adaptive-pct', cooldownS: 60 }).minReplicaCount, 0);
});

test('the API accepts adaptive-pct', () => {
  const { errors } = validateFunction({ name: 'x', code: 'def handle(e, c):\n  return 1\n', policy: 'adaptive-pct',
    trigger: { type: 'http' } });
  assert.deepEqual(errors.filter((e) => e.includes('policy')), []);
});
