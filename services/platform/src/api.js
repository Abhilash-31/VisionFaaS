// Control-plane REST API (and the dashboard's static files).
import { randomUUID } from 'node:crypto';
import path from 'node:path';
import { Readable } from 'node:stream';
import express from 'express';
import { renderResources } from './k8s.js';
import { isAdaptive, policyState } from './policy.js';
import { validateFunction } from './validate.js';

const httpError = (status, message, extra = {}) => Object.assign(new Error(message), { status, ...extra });

export function createApi({ db, kube, storage, queue, cfg, registry, monitor, alerts, log = console, fetchImpl = fetch }) {
  const app = express();
  app.disable('x-powered-by');
  const json = express.json({ limit: '1mb' });

  /** Create or update everything a function needs, then record the outcome. */
  async function deploy(fn) {
    const notes = [];
    try {
      await storage.ensureBucket(cfg.outputBucket);
      if (fn.trigger.type === 'storage') {
        await storage.ensureBucket(fn.trigger.bucket);
        const n = await storage.enableNotifications(fn.trigger.bucket);
        if (!n.ok) notes.push(`bucket notifications could not be enabled (${n.error}); dashboard uploads still work`);
      }
      await kube.apply(renderResources(fn, cfg));
      registry?.invalidate();
      return await db.setStatus(fn.name, 'ready', notes.join('; '));
    } catch (e) {
      log.error?.(e);
      registry?.invalidate();
      return await db.setStatus(fn.name, 'failed', `deploy failed: ${e.message || e}`);
    }
  }

  async function mustGet(name) {
    const fn = await db.get(name);
    if (!fn) throw httpError(404, `no function named ${name}`);
    return fn;
  }

  app.get('/api/health', (req, res) => res.json({ ok: true }));

  // ---- O4 monitoring
  app.get('/metrics', async (req, res) => {
    if (!monitor) return res.status(404).end();
    res.set('content-type', monitor.register.contentType);
    res.send(await monitor.register.metrics());
  });
  app.get('/api/functions/:name/coldstarts', async (req, res) => {
    await mustGet(req.params.name);
    const limit = Math.min(100, Math.max(1, Number.parseInt(req.query.limit, 10) || 20));
    res.json(monitor ? await monitor.coldstarts(req.params.name, limit) : []);
  });
  // Alertmanager webhook receiver, and the list the dashboard shows.
  app.post('/api/alerts', json, async (req, res) => {
    if (!alerts) return res.status(404).end();
    res.json({ received: await alerts.receive(req.body) });
  });
  app.get('/api/alerts', async (req, res) => {
    res.json(alerts ? await alerts.list() : []);
  });
  app.get('/api/links', (req, res) => res.json(cfg.links || {}));

  app.get('/api/functions', async (req, res) => {
    const [fns, replicas] = await Promise.all([db.list(), kube.replicas().catch(() => ({}))]);
    const out = await Promise.all(
      fns.map(async (f) => ({
        ...f,
        code: undefined,
        replicas: replicas[f.name] || { desired: 0, ready: 0 },
        queued: await queue.queueLength(f.name),
      })),
    );
    res.json(out);
  });

  app.get('/api/functions/:name', async (req, res) => {
    const fn = await mustGet(req.params.name);
    const [replicas, pods, queued] = await Promise.all([
      kube.replicas().catch(() => ({})),
      kube.pods(fn.name).catch((e) => ({ error: e.message })),
      queue.queueLength(fn.name),
    ]);
    const policy = isAdaptive(fn.policy) ? await policyState(queue.redis, fn.name) : null;
    res.json({ ...fn, replicas: replicas[fn.name] || { desired: 0, ready: 0 }, pods, queued, policyState: policy });
  });

  app.post('/api/functions', json, async (req, res) => {
    const { value, errors } = validateFunction(req.body, { reservedBuckets: cfg.reservedBuckets });
    if (errors.length) throw httpError(400, 'invalid function definition', { details: errors });
    const created = await db.insert(value);
    if (!created) throw httpError(409, `a function named ${value.name} already exists`);
    res.status(201).json(await deploy(created));
  });

  app.put('/api/functions/:name', json, async (req, res) => {
    const existing = await mustGet(req.params.name);
    const { value, errors } = validateFunction(req.body, { reservedBuckets: cfg.reservedBuckets, existing });
    if (errors.length) throw httpError(400, 'invalid function definition', { details: errors });
    const updated = await db.update(value);
    res.json(await deploy(updated));
  });

  app.post('/api/functions/:name/redeploy', async (req, res) => {
    const fn = await mustGet(req.params.name);
    res.json(await deploy(fn));
  });

  app.delete('/api/functions/:name', async (req, res) => {
    const fn = await mustGet(req.params.name);
    await kube.remove(fn.name);
    await db.remove(fn.name);
    registry?.invalidate();
    res.status(204).end();
  });

  app.get('/api/functions/:name/invocations', async (req, res) => {
    await mustGet(req.params.name);
    const limit = Math.min(200, Math.max(1, Number.parseInt(req.query.limit, 10) || 50));
    res.json(await queue.invocations(req.params.name, limit));
  });

  // Upload an image into a bucket, like any S3 client would. The object store then notifies
  // the gateway; with DIRECT_NOTIFY the API also tells the gateway itself (deduplicated).
  app.post('/api/upload', express.raw({ type: () => true, limit: '50mb' }), async (req, res) => {
    const { bucket, key } = req.query;
    if (!bucket || !key) throw httpError(400, 'query parameters "bucket" and "key" are required');
    if (cfg.reservedBuckets.includes(bucket)) throw httpError(400, `cannot upload into reserved bucket ${bucket}`);
    if (!req.body?.length) throw httpError(400, 'empty body');
    await storage.ensureBucket(bucket);
    const ctype = req.get('content-type') || 'application/octet-stream';
    const { etag } = await storage.putObject(bucket, key, req.body, ctype);
    let notified = false;
    if (cfg.directNotify) {
      try {
        const r = await fetchImpl(`${cfg.gatewayUrl}/events/storage`, {
          method: 'POST',
          headers: {
            'content-type': 'application/json',
            ...(cfg.webhookToken ? { authorization: `Bearer ${cfg.webhookToken}` } : {}),
          },
          body: JSON.stringify({
            EventName: 's3:ObjectCreated:Put',
            Records: [{ eventName: 's3:ObjectCreated:Put', s3: { bucket: { name: bucket }, object: { key: encodeURIComponent(key), eTag: etag } } }],
          }),
        });
        notified = r.ok;
      } catch (e) {
        log.warn?.(`direct notify failed: ${e.message}`);
      }
    }
    res.status(201).json({ bucket, key, etag, bytes: req.body.length, notified });
  });

  // Read an object back (thumbnails, JSON results) for the dashboard.
  app.get('/api/objects', async (req, res) => {
    const { bucket, key } = req.query;
    if (!bucket || !key) throw httpError(400, 'query parameters "bucket" and "key" are required');
    if (bucket === 'models') throw httpError(403, 'not allowed');
    let obj;
    try {
      obj = await storage.getObject(bucket, key);
    } catch (e) {
      if (e?.name === 'NoSuchKey' || e?.$metadata?.httpStatusCode === 404) throw httpError(404, 'no such object');
      throw e;
    }
    if (obj.contentType) res.type(obj.contentType);
    res.set('cache-control', 'no-store');
    Readable.from(obj.body).pipe(res);
  });

  // ---- Live demo page
  // Call a function from the dashboard (same as the gateway's HTTP trigger, on the API's port so
  // the browser needs no cross-origin access). Body: an image, or JSON {bucket, key}.
  app.post('/api/invoke/:name', express.raw({ type: () => true, limit: '50mb' }), async (req, res) => {
    const fn = await mustGet(req.params.name);
    if (fn.status !== 'ready') throw httpError(409, `function is ${fn.status}`);
    const receivedAt = Date.now() / 1000;
    const ctype = (req.get('content-type') || '').split(';')[0].trim();
    let bucket;
    let key;
    if (ctype === 'application/json') {
      let body;
      try {
        body = JSON.parse(req.body.toString('utf8') || '{}');
      } catch {
        throw httpError(400, 'invalid JSON');
      }
      ({ bucket, key } = body);
      if (!bucket || !key) throw httpError(400, 'JSON body needs "bucket" and "key"');
    } else {
      if (!req.body?.length) throw httpError(400, 'empty body; send an image or JSON {bucket, key}');
      bucket = cfg.httpBucket;
      key = `demo/${randomUUID()}${ctype === 'image/png' ? '.png' : '.jpg'}`;
      await storage.ensureBucket(bucket);
      await storage.putObject(bucket, key, req.body, ctype || 'application/octet-stream');
    }
    const job = await queue.enqueue(fn.name, { bucket, key, trigger: 'http', receivedAt });
    if (req.query.wait !== 'true') return res.status(202).json({ jobId: job.job_id, bucket, key });
    const result = await queue.waitResult(job.job_id, fn.timeoutS + 120);
    if (!result) throw httpError(504, 'timed out waiting for the result');
    res.status(result.status === 'error' ? 500 : 200).json({ ...result, enqueuedAt: job.enqueued_at });
  });

  // Queue many jobs at once for one function (the demo's "burst" button).
  app.post('/api/demo/burst', json, async (req, res) => {
    const { function: name, count = 100, bucket = 'inputs', key = 'samples/dog.jpg' } = req.body || {};
    const fn = await mustGet(name);
    if (fn.status !== 'ready') throw httpError(409, `function is ${fn.status}`);
    const n = Math.min(500, Math.max(1, Number.parseInt(count, 10) || 0));
    for (let i = 0; i < n; i += 1) await queue.enqueue(fn.name, { bucket, key, trigger: 'http' });
    res.status(202).json({ function: fn.name, queued: n });
  });

  // Forget a function's request history, so an adaptive policy starts again from its start value.
  app.post('/api/functions/:name/reset-history', async (req, res) => {
    const fn = await mustGet(req.params.name);
    await queue.redis.del(`arrivals:${fn.name}`, `policy:${fn.name}`);
    res.json({ function: fn.name, reset: true });
  });

  // Dashboard (built React app) with client-side routing fallback.
  if (cfg.dashboardDir) {
    app.use(express.static(cfg.dashboardDir));
    app.get(/^\/(?!api\/).*/, (req, res) => res.sendFile(path.join(cfg.dashboardDir, 'index.html')));
  }

  app.use((req, res) => res.status(404).json({ error: 'not found' }));
  app.use((err, req, res, next) => { // eslint-disable-line no-unused-vars
    const status = err.status || (err.type === 'entity.parse.failed' ? 400 : 500);
    if (status >= 500) log.error?.(err);
    res.status(status).json({ error: err.message || 'internal error', ...(err.details ? { details: err.details } : {}) });
  });
  return app;
}
