// Event gateway (data plane): turns object-store events and HTTP requests into jobs on the
// right function's Redis queue.
import { randomUUID } from 'node:crypto';
import express from 'express';
import client from 'prom-client';

/** S3 event keys are URL-encoded, with '+' for spaces. */
export function decodeKey(key) {
  const raw = String(key).replace(/\+/g, ' ');
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw; // not valid percent-encoding; use as is
  }
}

/** Pull (bucket, key, etag) out of an S3/RustFS/MinIO notification body. */
export function objectCreatedRecords(body) {
  const records = Array.isArray(body?.Records) ? body.Records : [];
  return records
    .filter((r) => String(r?.eventName || '').includes('ObjectCreated'))
    .map((r) => ({
      bucket: r.s3?.bucket?.name,
      key: r.s3?.object?.key !== undefined ? decodeKey(r.s3.object.key) : undefined,
      etag: r.s3?.object?.eTag || r.s3?.object?.etag || '',
    }))
    .filter((r) => r.bucket && r.key !== undefined);
}

const EXT = { 'image/jpeg': '.jpg', 'image/png': '.png', 'image/webp': '.webp', 'image/gif': '.gif' };

export function createGateway({ registry, queue, storage, cfg, log = console, register = new client.Registry() }) {
  const app = express();
  app.disable('x-powered-by');

  // Prometheus metrics (O4).
  const events = new client.Counter({
    name: 'visionfaas_gateway_storage_events_total',
    help: 'Object-store notifications by outcome: queued (one per matching function), duplicate, unmatched, unauthorized',
    labelNames: ['outcome'], registers: [register],
  });
  const invokes = new client.Counter({
    name: 'visionfaas_gateway_invoke_requests_total', help: 'HTTP trigger requests by function and response code',
    labelNames: ['function', 'code'], registers: [register],
  });
  const invokeTime = new client.Histogram({
    name: 'visionfaas_gateway_invoke_wait_seconds', help: 'HTTP trigger with ?wait=true: request received until the result was returned',
    labelNames: ['function'], buckets: [0.05, 0.1, 0.25, 0.5, 1, 2, 3, 5, 10, 30, 60, 120], registers: [register],
  });
  app.use('/invoke/:name', (req, res, next) => {
    const t0 = process.hrtime.bigint();
    res.on('finish', () => {
      invokes.inc({ function: req.params.name, code: String(res.statusCode) });
      if (req.query.wait === 'true' && res.statusCode < 300) {
        invokeTime.observe({ function: req.params.name }, Number(process.hrtime.bigint() - t0) / 1e9);
      }
    });
    next();
  });
  app.get('/metrics', async (req, res) => {
    res.set('content-type', register.contentType);
    res.send(await register.metrics());
  });

  // RustFS checks that the webhook target is alive with HEAD/GET on the root path.
  app.head('/', (req, res) => res.sendStatus(200));
  app.get('/', (req, res) => res.json({ service: 'visionfaas-gateway' }));
  app.get('/healthz', (req, res) => res.json({ ok: true }));

  app.post('/events/storage', express.json({ limit: '1mb' }), async (req, res) => {
    const auth = req.get('authorization') || '';
    if (cfg.webhookToken && auth !== `Bearer ${cfg.webhookToken}` && auth !== cfg.webhookToken) {
      events.inc({ outcome: 'unauthorized' });
      return res.status(401).json({ error: 'bad or missing token' });
    }
    const receivedAt = Date.now() / 1000;
    const queued = [];
    for (const rec of objectCreatedRecords(req.body)) {
      if (!(await queue.firstSeen(rec.bucket, rec.key, rec.etag))) { // duplicate delivery
        events.inc({ outcome: 'duplicate' });
        continue;
      }
      const matching = await registry.matching(rec.bucket, rec.key);
      if (!matching.length) events.inc({ outcome: 'unmatched' });
      for (const fn of matching) {
        const job = await queue.enqueue(fn.name, { bucket: rec.bucket, key: rec.key, trigger: 'storage', receivedAt });
        events.inc({ outcome: 'queued' });
        queued.push({ function: fn.name, jobId: job.job_id, key: rec.key });
      }
    }
    if (queued.length) log.info?.(JSON.stringify({ event: 'queued', jobs: queued }));
    res.json({ queued });
  });

  // HTTP trigger: POST a raw image (or JSON {bucket, key}) to /invoke/<function>.
  // Add ?wait=true to block until the result is ready.
  app.post('/invoke/:name', express.raw({ type: () => true, limit: '50mb' }), async (req, res) => {
    const fn = await registry.get(req.params.name);
    if (!fn) return res.status(404).json({ error: `no function named ${req.params.name}` });
    if (fn.status !== 'ready') return res.status(409).json({ error: `function is ${fn.status}` });
    const receivedAt = Date.now() / 1000;
    let bucket;
    let key;
    const ctype = (req.get('content-type') || '').split(';')[0].trim();
    if (ctype === 'application/json') {
      let body;
      try {
        body = JSON.parse(req.body.toString('utf8') || '{}');
      } catch {
        return res.status(400).json({ error: 'invalid JSON' });
      }
      ({ bucket, key } = body);
      if (!bucket || !key) return res.status(400).json({ error: 'JSON body needs "bucket" and "key"' });
    } else {
      if (!req.body?.length) return res.status(400).json({ error: 'empty body; send an image or JSON {bucket, key}' });
      bucket = cfg.httpBucket;
      key = `invoke/${randomUUID()}${EXT[ctype] || ''}`;
      await storage.ensureBucket(bucket);
      await storage.putObject(bucket, key, req.body, ctype || 'application/octet-stream');
    }
    const job = await queue.enqueue(fn.name, { bucket, key, trigger: 'http', receivedAt });
    if (req.query.wait !== 'true') return res.status(202).json({ jobId: job.job_id, bucket, key });
    const result = await queue.waitResult(job.job_id, fn.timeoutS + 120);
    if (!result) return res.status(504).json({ jobId: job.job_id, error: 'timed out waiting for the result' });
    res.status(result.status === 'error' ? 500 : 200).json(result);
  });

  // Polled by KEDA's metrics-api trigger: how many requests arrived recently (activation only).
  app.get('/keda/activity/:name', async (req, res) => {
    const windowS = Math.min(3600, Math.max(1, Number.parseFloat(req.query.window) || 2));
    res.json({ arrivals: await queue.recentArrivals(req.params.name, windowS), window: windowS });
  });

  app.get('/results/:jobId', async (req, res) => {
    const result = await queue.result(req.params.jobId);
    if (!result) return res.status(404).json({ error: 'no result (yet)' });
    res.json(result);
  });

  app.use((err, req, res, next) => { // eslint-disable-line no-unused-vars
    log.error?.(err);
    res.status(err.status || 500).json({ error: err.message || 'internal error' });
  });
  return app;
}
