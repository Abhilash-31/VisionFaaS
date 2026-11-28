// Policy C (adaptive keep-alive), O5.
//
// Policies A and B are fixed settings of each function's KEDA ScaledObject (k8s.js):
//   A  scale-to-zero  minReplicaCount 0, cooldownPeriod = the function's cooldown
//   B  warm-pool      minReplicaCount 1 (never scales to zero)
//   C  adaptive       minReplicaCount 0, cooldownPeriod set by this controller
//
// Every `intervalS` the controller reads each adaptive function's request arrival times
// (Redis zset arrivals:<fn>, kept for an hour by the gateway), predicts the gap to the next
// request with an exponentially weighted moving average (EWMA) of the gaps, and sets the idle
// time KEDA waits before scaling to zero:
//
//   expected gap g = EWMA of the inter-arrival gaps (alpha weights the newest gap)
//   a gap longer than maxS / margin (200 s) is an idle period, not part of a request rate:
//     the pod would have been released during it anyway, so the EWMA starts again after it
//     (otherwise one long pause would take some 15 requests to fade out of the average)
//   g known             -> keep the pod for margin * g (at least minS): the next request
//                          is expected while the pod is still warm
//   the latest gap was an idle period -> minS: requests are too far apart for keeping a pod
//                          to pay off, so give the resources back quickly
//   fewer than minArrivals requests in the window -> the function's own cooldown (start value)
//
// KEDA applies a changed cooldownPeriod without a restart (O0 cooldown check).
//
// Policy C2 (adaptive-pct, O6) is the same controller with a different rule: instead of
// predicting the next gap, it keeps the pod long enough to cover most gaps seen so far,
//   idle time = pctMargin * the pctile-th percentile of the recent gaps (10 to 300 s)
// (the idea of the "hybrid histogram" keep-alive of Shahrad et al., "Serverless in the Wild",
// USENIX ATC 2020, which uses a high percentile of each application's idle times). With random
// (Poisson) arrivals about 22% of gaps are longer than 1.5 x the mean, so Policy C releases the
// pod before roughly one request in five; C2 targets about one in twenty.

export const POLICY_C_DEFAULTS = {
  intervalS: 15, // how often the controller looks
  alpha: 0.3, // EWMA weight of the newest gap
  margin: 1.5, // keep the pod 50% longer than the expected gap
  minS: 10, // shortest idle time
  maxS: 300, // longest idle time worth paying for
  windowS: 3600, // arrivals considered (the gateway keeps one hour)
  minArrivals: 4, // fewer requests than this -> not enough to predict from
  minChange: 0.1, // only patch KEDA when the value moves by 10% (and at least 2 s)
  // Policy C2
  pctile: 0.95, // percentile of the recent gaps to cover
  pctMargin: 1.1, // keep the pod 10% longer than that gap
  pctMinGaps: 8, // fewer gaps than this -> the function's own cooldown
  pctMaxGaps: 100, // only the most recent gaps count
};

export const ADAPTIVE_POLICIES = ['adaptive', 'adaptive-pct'];
export const isAdaptive = (policy) => ADAPTIVE_POLICIES.includes(policy);

export function policyConfig(env = process.env) {
  const num = (k, d) => (env[k] !== undefined && env[k] !== '' ? Number(env[k]) : d);
  const d = POLICY_C_DEFAULTS;
  return {
    intervalS: num('POLICY_C_INTERVAL_S', d.intervalS),
    alpha: num('POLICY_C_ALPHA', d.alpha),
    margin: num('POLICY_C_MARGIN', d.margin),
    minS: num('POLICY_C_MIN_S', d.minS),
    maxS: num('POLICY_C_MAX_S', d.maxS),
    windowS: num('POLICY_C_WINDOW_S', d.windowS),
    minArrivals: num('POLICY_C_MIN_ARRIVALS', d.minArrivals),
    minChange: d.minChange,
    pctile: num('POLICY_C2_PERCENTILE', d.pctile),
    pctMargin: num('POLICY_C2_MARGIN', d.pctMargin),
    pctMinGaps: num('POLICY_C2_MIN_GAPS', d.pctMinGaps),
    pctMaxGaps: num('POLICY_C2_MAX_GAPS', d.pctMaxGaps),
  };
}

/** EWMA of the gaps between consecutive arrival times (seconds, ascending). A gap longer
 *  than `breakS` ends a burst and restarts the average; null when the latest gap was one. */
export function ewmaGap(times, alpha, breakS = Infinity) {
  let g = null;
  for (let i = 1; i < times.length; i += 1) {
    const gap = times.at(i) - times.at(i - 1);
    if (gap > breakS) g = null;
    else g = g === null ? gap : alpha * gap + (1 - alpha) * g;
  }
  return g;
}

/**
 * The idle time for one adaptive function.
 * @returns {{cooldownS:number, reason:string, expectedGapS:number|null, arrivals:number}}
 */
export function decideCooldown(times, fallbackS, cfg = POLICY_C_DEFAULTS) {
  const arrivals = times.length;
  if (arrivals < cfg.minArrivals) {
    return { cooldownS: fallbackS, reason: 'few-requests', expectedGapS: null, arrivals };
  }
  const breakS = cfg.maxS / cfg.margin;
  const g = ewmaGap(times, cfg.alpha, breakS);
  if (g === null) {
    const last = times.at(-1) - times.at(-2);
    return { cooldownS: cfg.minS, reason: 'sparse', expectedGapS: last, arrivals };
  }
  return { cooldownS: Math.max(cfg.minS, Math.min(cfg.maxS, Math.ceil(g * cfg.margin))), reason: 'follows-traffic', expectedGapS: g, arrivals };
}

/** The q-quantile (0..1) of a list of numbers, interpolating between the closest ranks. */
export function quantile(values, q) {
  const v = [...values].sort((a, b) => a - b);
  if (v.length === 0) return null;
  const pos = (v.length - 1) * q;
  const lo = Math.floor(pos);
  const hi = Math.ceil(pos);
  return v.at(lo) + (v.at(hi) - v.at(lo)) * (pos - lo);
}

/**
 * Policy C2: the idle time for one adaptive-pct function.
 * @returns {{cooldownS:number, reason:string, expectedGapS:number|null, arrivals:number}}
 */
export function decidePercentile(times, fallbackS, cfg = POLICY_C_DEFAULTS) {
  const arrivals = times.length;
  const gaps = [];
  for (let i = 1; i < times.length; i += 1) gaps.push(times.at(i) - times.at(i - 1));
  const recent = gaps.slice(-cfg.pctMaxGaps);
  if (recent.length < cfg.pctMinGaps) {
    return { cooldownS: fallbackS, reason: 'few-requests', expectedGapS: null, arrivals };
  }
  const q = quantile(recent, cfg.pctile);
  const cooldownS = Math.max(cfg.minS, Math.min(cfg.maxS, Math.ceil(q * cfg.pctMargin)));
  return { cooldownS, reason: 'covers-gaps', expectedGapS: q, arrivals };
}

/** The rule for the function's policy. */
export const decideFor = (policy, times, fallbackS, cfg) =>
  (policy === 'adaptive-pct' ? decidePercentile : decideCooldown)(times, fallbackS, cfg);

const changedEnough = (current, next, cfg) =>
  current === null || current === undefined || Math.abs(next - current) >= Math.max(2, cfg.minChange * current);

/** The controller loop. `kube.setCooldown(fnName, seconds)` patches the ScaledObject. */
export function createPolicyController({ db, queue, kube, cfg = policyConfig(), log = console, now = () => Date.now() / 1000 }) {
  const r = queue.redis;
  let timer = null;

  async function tick() {
    const fns = (await db.list()).filter((f) => isAdaptive(f.policy) && f.status === 'ready');
    const out = [];
    for (const f of fns) {
      const t = now();
      const times = (await r.zrangebyscore(`arrivals:${f.name}`, t - cfg.windowS, '+inf', 'WITHSCORES'))
        .filter((_, i) => i % 2 === 1)
        .map(Number);
      const d = decideFor(f.policy, times, f.cooldownS, cfg);
      const prev = await r.hgetall(`policy:${f.name}`);
      const current = prev.cooldownS !== undefined ? Number(prev.cooldownS) : f.cooldownS;
      let applied = false;
      // Always apply the first decision after a (re)deploy: the deploy wrote the start value.
      const deployedAt = f.updatedAt ? new Date(f.updatedAt).getTime() / 1000 : 0;
      const stale = !prev.appliedAt || Number(prev.appliedAt) < deployedAt;
      if (stale || changedEnough(current, d.cooldownS, cfg)) {
        try {
          await kube.setCooldown(f.name, d.cooldownS);
          applied = true;
        } catch (e) {
          log.warn?.(`policy C: ${f.name}: ${e.message}`);
        }
      }
      const state = {
        cooldownS: applied ? d.cooldownS : current,
        decidedS: d.cooldownS,
        reason: d.reason,
        expectedGapS: d.expectedGapS === null ? '' : d.expectedGapS.toFixed(2),
        arrivals: d.arrivals,
        updatedAt: t,
        ...(applied ? { appliedAt: t } : {}),
      };
      await r.hset(`policy:${f.name}`, state);
      if (applied) log.info?.(JSON.stringify({ event: 'policy_c', function: f.name, ...state }));
      out.push({ function: f.name, applied, ...state });
    }
    return out;
  }

  return {
    tick,
    start() {
      const loop = async () => {
        try {
          await tick();
        } catch (e) {
          log.warn?.(`policy C: tick failed: ${e.message}`);
        }
        timer = setTimeout(loop, cfg.intervalS * 1000);
      };
      loop();
    },
    stop() {
      clearTimeout(timer);
    },
  };
}

/** Current Policy C state of a function (for the API and the metrics), or null. */
export async function policyState(redis, fnName) {
  const s = await redis.hgetall(`policy:${fnName}`);
  if (!s || s.cooldownS === undefined) return null;
  return {
    cooldownS: Number(s.cooldownS),
    decidedS: Number(s.decidedS),
    reason: s.reason,
    expectedGapS: s.expectedGapS === '' ? null : Number(s.expectedGapS),
    arrivals: Number(s.arrivals),
    updatedAt: Number(s.updatedAt),
  };
}
