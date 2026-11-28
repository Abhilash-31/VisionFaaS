// O4 monitoring: Prometheus metrics for registered functions, and the cold-start breakdown.
//
// Sources (nothing changes in the function pods):
//   * invocations:<fn> in Redis: one summary per finished job (written by the runtime). Polled
//     every second; each new entry updates the counters and histograms.
//   * result:<job_id>: for the first job on a pod, the runtime's startup timestamps
//     (process_start, imports_done, model_loaded, ready) and job timings.
//   * a watch on the function pods: when each pod was created, scheduled, started and ready,
//     taken on this process's clock as the watch events arrive (sub-second, unlike the
//     API's whole-second timestamps). The kind node, the API pod and the function pods share
//     one clock, so pod timestamps and these can be subtracted.
//   * the kubelet's "Pulled" event for the image pull time.
//
// A "cold start" here is a job that found no ready pod of its function when it was queued, so
// it waited for a scale from zero. The first job on a pod added during scale-out is counted
// as start="new_pod", and every other job as start="warm".
import client from 'prom-client';
import { isAdaptive, policyState } from './policy.js';

export const STEPS = ['activation', 'scheduling', 'image_pull', 'container_start', 'model_load', 'connect', 'inference', 'other'];
export const STEP_HELP = {
  activation: 'job queued until the pod exists (KEDA notices the queue and scales 0 -> 1)',
  scheduling: 'pod created until bound to the node',
  image_pull: 'image download (0 when the image is already on the node)',
  container_start: 'bound until the runtime is up: sandbox, container, Python start and runtime imports',
  model_load: "loading the function's code, including any model it loads at import",
  connect: 'creating the object-store (boto3) and Redis clients before taking the first job',
  inference: "the function's handle() call",
  other: 'the rest: waiting for the job, fetching the input, storing the output, Redis round trips',
};
const GO_UNITS = { h: 3600, m: 60, s: 1, ms: 1e-3, us: 1e-6, 'µs': 1e-6, ns: 1e-9 };

/** "1.357s", "512ms", "1m2.5s" -> seconds. */
export function parseGoDuration(text) {
  let total = 0;
  let matched = false;
  for (const m of String(text).matchAll(/([\d.]+)(h|ms|us|µs|ns|m|s)/g)) {
    total += Number.parseFloat(m[1]) * GO_UNITS[m[2]];
    matched = true;
  }
  return matched ? total : null;
}

/** Image pull time of a pod from its events: seconds, 0 if already present, null if unknown. */
export function pullSecondsFromEvents(events) {
  let seconds = null;
  for (const e of events) {
    if (e.reason !== 'Pulled') continue;
    const msg = e.message || '';
    if (/already present on machine/.test(msg)) seconds = Math.max(seconds ?? 0, 0);
    const m = /Successfully pulled image .*? in ([0-9.hmsuµn]+)/.exec(msg);
    if (m) seconds = Math.max(seconds ?? 0, parseGoDuration(m[1]) ?? 0);
  }
  return seconds;
}

/** Step durations of one cold start. `pod` holds the watch times, `result` is result:<job_id>. */
export function coldStartBreakdown({ result, pod, pullS }) {
  const t = result.timings || {};
  const s = result.startup || {};
  const enqueued = t.dequeued - (result.queue_wait_ms || 0) / 1000;
  const total = t.done - enqueued;
  const pull = pullS ?? 0;
  const steps = {
    activation: pod.created - enqueued,
    scheduling: pod.scheduled - pod.created,
    image_pull: pull,
    container_start: s.imports_done - pod.scheduled - pull,
    model_load: s.model_loaded - s.imports_done,
    connect: s.ready - s.model_loaded,
    inference: t.handled - t.fetched,
  };
  steps.other = total - Object.values(steps).reduce((a, b) => a + b, 0);
  const clean = {};
  for (const k of STEPS) clean[k] = Math.round(Math.max(0, steps[k]) * 1000) / 1000;
  return {
    job_id: result.job_id, pod: result.pod, function: result.function, at: t.done,
    total: Math.round(total * 1000) / 1000, steps: clean, pull_known: pullS !== null && pullS !== undefined,
    detail: {
      python_start_and_imports: Math.round((s.imports_done - s.process_start) * 1000) / 1000,
      container_until_python: Math.round((s.process_start - pod.scheduled - pull) * 1000) / 1000,
      fetch: Math.round((t.fetched - t.dequeued) * 1000) / 1000,
    },
  };
}

const ready = (pod) => (pod.status?.conditions || []).some((c) => c.type === 'Ready' && c.status === 'True');
const secs = (iso) => (iso ? Date.parse(iso) / 1000 : null);

/** Lifecycle times of the function pods, fed by watch events. */
export function createPodTracker({ now = () => Date.now() / 1000, keepS = 3600 } = {}) {
  const pods = new Map();
  return {
    pods,
    event(type, obj) {
      const name = obj.metadata?.name;
      const fn = obj.metadata?.labels?.['visionfaas.io/function'];
      if (!name || !fn) return;
      const t = now();
      let p = pods.get(name);
      if (!p) {
        const created = secs(obj.metadata.creationTimestamp);
        // Seen live (within 2 s of its whole-second creation time): use our sub-second clock.
        // Otherwise the pod existed before we started watching: use the API's timestamps.
        const live = created === null || t - created < 2;
        p = { name, fn, live, created: live ? t : created, scheduled: null, started: null, ready: null, deleted: null };
        pods.set(name, p);
      }
      const cond = (type_) => (obj.status?.conditions || []).find((c) => c.type === type_ && c.status === 'True');
      if (p.scheduled === null && obj.spec?.nodeName) p.scheduled = p.live ? t : secs(cond('PodScheduled')?.lastTransitionTime) ?? t;
      const running = obj.status?.containerStatuses?.[0]?.state?.running;
      if (p.started === null && running) p.started = p.live ? t : secs(running.startedAt) ?? t;
      if (p.ready === null && ready(obj)) p.ready = p.live ? t : secs(cond('Ready')?.lastTransitionTime) ?? t;
      if (p.deleted === null && (type === 'DELETED' || obj.metadata?.deletionTimestamp)) p.deleted = t;
      const cs = obj.status?.containerStatuses?.[0];
      p.problem = cs?.state?.waiting?.reason && cs.state.waiting.reason !== 'ContainerCreating' ? cs.state.waiting.reason : null;
      p.restarts = cs?.restartCount || 0;
      if (type === 'DELETED') p.gone = true;
      for (const [k, v] of pods) if (v.gone && t - v.deleted > keepS) pods.delete(k);
    },
    get(name) {
      return pods.get(name) || null;
    },
    /** Was another pod of this function ready (and not being removed) at time t? */
    readyPodAt(fn, t, except) {
      for (const p of pods.values()) {
        if (p.fn !== fn || p.name === except || p.ready === null) continue;
        if (p.ready <= t && (p.deleted === null || p.deleted > t)) return true;
      }
      return false;
    },
    current(fn) {
      const list = [...pods.values()].filter((p) => p.fn === fn && !p.gone && p.deleted === null);
      return { total: list.length, ready: list.filter((p) => p.ready !== null).length, problems: list.filter((p) => p.problem).length };
    },
  };
}

const BUCKETS = {
  step: [0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 3, 5, 10, 20, 30],
  cold: [0.5, 1, 1.5, 2, 3, 4, 5, 7.5, 10, 15, 20, 30, 60],
  duration: [0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 3, 5, 10, 30, 60],
  wait: [0.01, 0.05, 0.1, 0.5, 1, 2, 5, 10, 30, 60, 120, 300],
};

export function createMonitor({ db, queue, kube, log = console, now = () => Date.now() / 1000, pollMs = 1000 }) {
  const register = new client.Registry();
  const tracker = createPodTracker({ now });
  const r = queue.redis;
  const seen = new Set(); // job ids already counted
  const seenOrder = [];
  let fnCache = { at: 0, list: [] };
  let primed = false;
  let timer = null;
  let stopWatch = null;

  const invocations = new client.Counter({
    name: 'visionfaas_invocations_total', help: 'Finished jobs by function, trigger, status and start type (cold, new_pod, warm)',
    labelNames: ['function', 'trigger', 'status', 'start'], registers: [register],
  });
  const duration = new client.Histogram({
    name: 'visionfaas_invocation_duration_seconds', help: 'Time a job spent in the pod (fetch, handle, store)',
    labelNames: ['function', 'start'], buckets: BUCKETS.duration, registers: [register],
  });
  const queueWait = new client.Histogram({
    name: 'visionfaas_queue_wait_seconds', help: 'Time a job waited in the queue before a pod took it',
    labelNames: ['function', 'start'], buckets: BUCKETS.wait, registers: [register],
  });
  const coldTotal = new client.Histogram({
    name: 'visionfaas_coldstart_seconds', help: 'Cold start, job queued until its result is stored (scale from zero)',
    labelNames: ['function'], buckets: BUCKETS.cold, registers: [register],
  });
  const coldStep = new client.Histogram({
    name: 'visionfaas_coldstart_step_seconds', help: 'Cold start broken into steps (see the step label)',
    labelNames: ['function', 'step'], buckets: BUCKETS.step, registers: [register],
  });

  // Create every series at 0 as soon as a function is known: rate() and increase() only see
  // changes between two samples, so a series born with its first event would hide that event.
  const initialized = new Set();
  function initSeries(fn) {
    if (initialized.has(fn)) return;
    initialized.add(fn);
    for (const start of ['cold', 'new_pod', 'warm']) {
      for (const trigger of ['storage', 'http']) {
        for (const status of ['ok', 'error']) invocations.inc({ function: fn, trigger, status, start }, 0);
      }
      duration.zero({ function: fn, start });
      queueWait.zero({ function: fn, start });
    }
    coldTotal.zero({ function: fn });
    for (const step of STEPS) coldStep.zero({ function: fn, step });
  }

  async function functions() {
    if (now() - fnCache.at > 10) {
      try {
        fnCache = { at: now(), list: await db.list() };
        for (const f of fnCache.list) initSeries(f.name);
      } catch (e) {
        log.warn?.(`monitor: function list failed: ${e.message}`);
      }
    }
    return fnCache.list;
  }

  // Scrape-time gauges.
  new client.Gauge({
    name: 'visionfaas_queue_length', help: 'Jobs waiting in the function queue', labelNames: ['function'], registers: [register],
    async collect() {
      this.reset();
      const fns = await functions();
      if (!fns.length) return;
      const lens = await Promise.all(fns.map((f) => r.llen(`fn:${f.name}`)));
      fns.forEach((f, i) => this.set({ function: f.name }, Number(lens[i])));
    },
  });
  new client.Gauge({
    name: 'visionfaas_function_replicas', help: 'Pods per function: desired (set by KEDA/HPA), ready, existing, failing',
    labelNames: ['function', 'state'], registers: [register],
    async collect() {
      this.reset();
      const fns = await functions();
      let desired = {};
      try {
        desired = await kube.replicas();
      } catch (e) {
        log.warn?.(`monitor: replicas failed: ${e.message}`);
      }
      for (const f of fns) {
        const c = tracker.current(f.name);
        this.set({ function: f.name, state: 'desired' }, desired[f.name]?.desired ?? 0);
        this.set({ function: f.name, state: 'ready' }, desired[f.name]?.ready ?? c.ready);
        this.set({ function: f.name, state: 'pods' }, c.total);
        this.set({ function: f.name, state: 'failing' }, c.problems);
      }
    },
  });
  new client.Gauge({
    name: 'visionfaas_function_info', help: 'Settings of each registered function (value 1)',
    labelNames: ['function', 'policy', 'runtime', 'trigger', 'status'], registers: [register],
    async collect() {
      this.reset();
      for (const f of await functions()) {
        this.set({ function: f.name, policy: f.policy, runtime: f.runtime || 'python', trigger: f.trigger.type, status: f.status }, 1);
      }
    },
  });
  new client.Gauge({
    name: 'visionfaas_function_cooldown_seconds', help: 'Idle time before the function scales to zero (KEDA cooldownPeriod)',
    labelNames: ['function'], registers: [register],
    async collect() {
      this.reset();
      // Policy C changes the idle time at run time; report the value KEDA is using.
      for (const f of await functions()) {
        const s = isAdaptive(f.policy) ? await policyState(r, f.name) : null;
        this.set({ function: f.name }, s ? s.cooldownS : f.cooldownS);
      }
    },
  });
  new client.Gauge({
    name: 'visionfaas_policy_expected_gap_seconds',
    help: 'Policy C: predicted time to the next request (EWMA of the gaps between requests)',
    labelNames: ['function'], registers: [register],
    async collect() {
      this.reset();
      for (const f of await functions()) {
        if (!isAdaptive(f.policy)) continue;
        const s = await policyState(r, f.name);
        if (s && s.expectedGapS !== null) this.set({ function: f.name }, s.expectedGapS);
      }
    },
  });
  new client.Gauge({
    name: 'visionfaas_function_max_replicas', help: 'Most pods the function may scale to',
    labelNames: ['function'], registers: [register],
    async collect() {
      this.reset();
      for (const f of await functions()) this.set({ function: f.name }, f.maxReplicas);
    },
  });

  function remember(id) {
    seen.add(id);
    seenOrder.push(id);
    if (seenOrder.length > 20000) seen.delete(seenOrder.shift());
  }

  async function handleCold(fn, summary) {
    const raw = await r.get(`result:${summary.job_id}`);
    if (!raw) return null;
    const result = JSON.parse(raw);
    const pod = tracker.get(result.pod);
    if (!pod || pod.created === null || pod.scheduled === null || !result.startup?.imports_done) return null;
    let pullS = null;
    try {
      pullS = pullSecondsFromEvents(await kube.podEvents(result.pod));
    } catch (e) {
      log.warn?.(`monitor: events for ${result.pod}: ${e.message}`);
    }
    const b = coldStartBreakdown({ result: { ...result, function: fn }, pod, pullS });
    coldTotal.observe({ function: fn }, b.total);
    for (const step of STEPS) coldStep.observe({ function: fn, step }, b.steps[step]);
    await r.multi().lpush(`coldstarts:${fn}`, JSON.stringify(b)).ltrim(`coldstarts:${fn}`, 0, 99).exec();
    return b;
  }

  /** One pass over every function's recent invocations. */
  async function poll() {
    const fns = await functions();
    const lists = await Promise.all(fns.map((f) => r.lrange(`invocations:${f.name}`, 0, 199)));
    const fresh = [];
    fns.forEach((f, i) => {
      for (const rawRow of lists[i].slice().reverse()) {
        let row;
        try {
          row = JSON.parse(rawRow);
        } catch {
          continue;
        }
        if (!row.job_id || seen.has(row.job_id)) continue;
        remember(row.job_id);
        if (primed) fresh.push([f.name, row]);
      }
    });
    primed = true; // history from before this process started is not counted
    for (const [fn, row] of fresh) {
      let start = 'warm';
      if (row.cold) {
        const enqueued = (row.ts ?? now()) - ((row.duration_ms || 0) + (row.queue_wait_ms || 0)) / 1000;
        start = tracker.readyPodAt(fn, enqueued, row.pod) ? 'new_pod' : 'cold';
      }
      invocations.inc({ function: fn, trigger: row.trigger || 'unknown', status: row.status || 'unknown', start });
      if (row.duration_ms != null) duration.observe({ function: fn, start }, row.duration_ms / 1000);
      if (row.queue_wait_ms != null) queueWait.observe({ function: fn, start }, Math.max(0, row.queue_wait_ms) / 1000);
      if (start === 'cold') {
        try {
          await handleCold(fn, row);
        } catch (e) {
          log.warn?.(`monitor: cold start ${row.job_id}: ${e.message}`);
        }
      }
    }
    return fresh.length;
  }

  return {
    register,
    tracker,
    poll,
    async start() {
      if (kube.watchPods) stopWatch = await kube.watchPods((type, obj) => tracker.event(type, obj));
      const loop = async () => {
        try {
          await poll();
        } catch (e) {
          log.warn?.(`monitor: poll failed: ${e.message}`);
        }
        timer = setTimeout(loop, pollMs);
      };
      await loop();
    },
    stop() {
      clearTimeout(timer);
      stopWatch?.();
    },
    async coldstarts(fn, limit = 20) {
      return (await r.lrange(`coldstarts:${fn}`, 0, limit - 1)).map((x) => JSON.parse(x));
    },
  };
}

/** Alerts from Alertmanager (webhook receiver), kept in Redis for the dashboard. */
export function createAlertStore(redis, { keepResolvedS = 3600 } = {}) {
  return {
    async receive(payload) {
      const alerts = Array.isArray(payload?.alerts) ? payload.alerts : [];
      const m = redis.multi();
      for (const a of alerts) {
        const id = a.fingerprint || `${a.labels?.alertname}:${JSON.stringify(a.labels || {})}`;
        m.hset('alerts', id, JSON.stringify({
          id, status: a.status, name: a.labels?.alertname, severity: a.labels?.severity, function: a.labels?.function,
          summary: a.annotations?.summary, description: a.annotations?.description,
          startsAt: a.startsAt, endsAt: a.status === 'resolved' ? a.endsAt : null, receivedAt: new Date().toISOString(),
        }));
      }
      await m.exec();
      return alerts.length;
    },
    async list() {
      const all = Object.values(await redis.hgetall('alerts')).map((x) => JSON.parse(x));
      const cutoff = Date.now() - keepResolvedS * 1000;
      const stale = all.filter((a) => a.status === 'resolved' && Date.parse(a.endsAt || a.receivedAt) < cutoff);
      if (stale.length) await redis.hdel('alerts', ...stale.map((a) => a.id));
      return all
        .filter((a) => !stale.includes(a))
        .sort((a, b) => (a.status === b.status ? Date.parse(b.startsAt) - Date.parse(a.startsAt) : a.status === 'firing' ? -1 : 1));
    },
  };
}
