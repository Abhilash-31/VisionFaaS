// Redis: per-function job queues, results, invocation history and arrival times.
import { randomUUID } from 'node:crypto';
import { Redis } from 'ioredis';

export const ARRIVAL_WINDOW_S = 3600; // arrivals kept for the Policy C controller (O5)

export function createQueue(cfg) {
  const opts = { host: cfg.redis.host, port: cfg.redis.port, maxRetriesPerRequest: 3, lazyConnect: false };
  const r = new Redis(opts);
  return {
    redis: r,
    /** Put a job on the function's queue. Returns the job. */
    async enqueue(fnName, { bucket, key, trigger, receivedAt }) {
      const now = Date.now() / 1000;
      const job = {
        job_id: randomUUID(),
        function: fnName,
        bucket,
        key,
        trigger,
        received_at: receivedAt ?? now,
        enqueued_at: now,
      };
      await r
        .multi()
        .rpush(`fn:${fnName}`, JSON.stringify(job))
        .zadd(`arrivals:${fnName}`, now, job.job_id)
        .zremrangebyscore(`arrivals:${fnName}`, 0, now - ARRIVAL_WINDOW_S)
        .set(`job_by_object:${fnName}:${bucket}/${key}`, job.job_id, 'EX', 3600)
        .exec();
      return job;
    },
    /** True the first time an object event is seen within `ttl` seconds (drops duplicates). */
    async firstSeen(bucket, key, etag, ttl = 60) {
      const ok = await r.set(`seen:${bucket}/${key}:${etag || ''}`, '1', 'EX', ttl, 'NX');
      return ok === 'OK';
    },
    async result(jobId) {
      const raw = await r.get(`result:${jobId}`);
      return raw ? JSON.parse(raw) : null;
    },
    /** Wait for a job's result (uses its own connection, since BLPOP blocks it). */
    async waitResult(jobId, timeoutS) {
      const blocking = r.duplicate();
      try {
        const got = await blocking.blpop(`done:${jobId}`, timeoutS);
        if (!got) return null;
        await r.rpush(`done:${jobId}`, '1'); // leave the marker for any other waiter
        return this.result(jobId);
      } finally {
        blocking.disconnect();
      }
    },
    /** Requests that arrived for a function in the last `windowS` seconds. */
    async recentArrivals(fnName, windowS) {
      return r.zcount(`arrivals:${fnName}`, Date.now() / 1000 - windowS, '+inf');
    },
    async invocations(fnName, limit = 50) {
      const rows = await r.lrange(`invocations:${fnName}`, 0, limit - 1);
      return rows.map((x) => JSON.parse(x));
    },
    async queueLength(fnName) {
      return r.llen(`fn:${fnName}`);
    },
    async close() {
      r.disconnect();
    },
  };
}
