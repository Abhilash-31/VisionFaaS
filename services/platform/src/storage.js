// S3-compatible object storage (RustFS locally, Amazon S3 on AWS).
import {
  CreateBucketCommand,
  GetObjectCommand,
  HeadBucketCommand,
  PutBucketNotificationConfigurationCommand,
  PutObjectCommand,
  S3Client,
} from '@aws-sdk/client-s3';

export function createStorage(cfg) {
  const client = new S3Client({
    endpoint: cfg.s3.endpoint,
    region: cfg.s3.region,
    forcePathStyle: true,
    credentials: cfg.s3.accessKeyId
      ? { accessKeyId: cfg.s3.accessKeyId, secretAccessKey: cfg.s3.secretAccessKey }
      : undefined,
  });
  const known = new Set();

  return {
    client,
    async ensureBucket(bucket) {
      if (known.has(bucket)) return;
      try {
        await client.send(new HeadBucketCommand({ Bucket: bucket }));
      } catch {
        try {
          await client.send(new CreateBucketCommand({ Bucket: bucket }));
        } catch (e) {
          if (!['BucketAlreadyOwnedByYou', 'BucketAlreadyExists'].includes(e?.name)) throw e;
        }
      }
      known.add(bucket);
    },
    /** Send every new object in `bucket` to the gateway. Matching against function
     *  prefixes/suffixes happens in the gateway, so one rule per bucket is enough (S3 does
     *  not allow overlapping prefix rules, which several functions on one bucket would need). */
    async enableNotifications(bucket) {
      try {
        await client.send(new PutBucketNotificationConfigurationCommand({
          Bucket: bucket,
          NotificationConfiguration: {
            QueueConfigurations: [{ Id: 'visionfaas-gateway', QueueArn: cfg.notifyQueueArn, Events: ['s3:ObjectCreated:*'] }],
          },
        }));
        return { ok: true };
      } catch (e) {
        return { ok: false, error: `${e?.name || 'Error'}: ${e?.message || e}` };
      }
    },
    async putObject(bucket, key, body, contentType) {
      const res = await client.send(new PutObjectCommand({ Bucket: bucket, Key: key, Body: body, ContentType: contentType }));
      return { etag: (res.ETag || '').replaceAll('"', '') };
    },
    async getObject(bucket, key) {
      const res = await client.send(new GetObjectCommand({ Bucket: bucket, Key: key }));
      return { body: res.Body, contentType: res.ContentType, contentLength: res.ContentLength };
    },
  };
}
