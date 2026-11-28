// Runtime configuration, read from environment variables (see deploy/platform/platform.yaml).
const int = (v, d) => (v === undefined || v === '' ? d : Number.parseInt(v, 10));

/** A port from the environment. Kubernetes "service links" set variables such as
 *  REDIS_PORT=tcp://10.96.0.12:6379 for every Service in the namespace, which would
 *  otherwise turn into NaN; accept that form too and fall back to the default. */
export function portOf(v, d) {
  if (v === undefined || v === '') return d;
  if (/^\d+$/.test(String(v))) return Number.parseInt(v, 10);
  const m = /^[a-z]+:\/\/[^:]+:(\d+)$/.exec(String(v));
  return m ? Number.parseInt(m[1], 10) : d;
}

export function loadConfig(env = process.env) {
  return {
    port: portOf(env.PORT, 8080),
    namespace: env.NAMESPACE || 'visionfaas',
    postgres: {
      host: env.POSTGRES_HOST || 'localhost',
      port: portOf(env.POSTGRES_PORT, 5432),
      user: env.POSTGRES_USER || 'visionfaas',
      password: env.POSTGRES_PASSWORD || '',
      database: env.POSTGRES_DB || 'visionfaas',
    },
    redis: { host: env.REDIS_HOST || 'localhost', port: portOf(env.REDIS_PORT, 6379) },
    s3: {
      endpoint: env.S3_ENDPOINT || undefined,
      region: env.AWS_REGION || 'us-east-1',
      accessKeyId: env.AWS_ACCESS_KEY_ID,
      secretAccessKey: env.AWS_SECRET_ACCESS_KEY,
    },
    // Where functions run: one generic Python image, the code comes from a ConfigMap.
    runtimeImages: {
      python: env.RUNTIME_IMAGE || 'localhost:5001/visionfaas/runtime-python:0.1.0',
      'python-onnx': env.RUNTIME_ONNX_IMAGE || 'localhost:5001/visionfaas/runtime-python-onnx:0.1.0',
    },
    // Values handed to every function pod.
    functionEnv: {
      REDIS_HOST: env.FUNCTION_REDIS_HOST || 'redis',
      REDIS_PORT: String(env.FUNCTION_REDIS_PORT || 6379),
      S3_ENDPOINT: env.FUNCTION_S3_ENDPOINT || 'http://objectstore:9000',
    },
    functionS3Secret: env.FUNCTION_S3_SECRET || 'fn-s3-credentials',
    redisAddressForKeda: env.KEDA_REDIS_ADDRESS || 'redis.visionfaas.svc.cluster.local:6379',
    // KEDA polling interval for registered functions. O0 showed this is the biggest lever on
    // cold-start latency (5 s -> 1 s cut the median cold start by 57%), so default to 1 s.
    pollingInterval: int(env.DEFAULT_POLLING_INTERVAL, 1),
    outputBucket: env.OUTPUT_BUCKET || 'outputs',
    httpBucket: env.HTTP_BUCKET || 'http-inputs',
    reservedBuckets: ['outputs', 'http-inputs', 'models'],
    notifyQueueArn: env.NOTIFY_QUEUE_ARN || 'arn:rustfs:sqs:us-east-1:primary:webhook',
    webhookToken: env.WEBHOOK_TOKEN || '',
    gatewayUrl: env.GATEWAY_URL || 'http://gateway:8080',
    // How KEDA (running in the keda namespace) reaches the gateway's activity endpoint.
    kedaGatewayUrl: env.KEDA_GATEWAY_URL || 'http://gateway.visionfaas.svc.cluster.local:8080',
    // The API also tells the gateway about uploads made through the dashboard, so the
    // dashboard works even if the object store's own notifications are delayed or off.
    // The gateway drops duplicates, so both paths can be on together.
    directNotify: (env.DIRECT_NOTIFY || 'true') === 'true',
    dashboardDir: env.DASHBOARD_DIR || '',
    // Monitoring UIs as seen from the browser (shown as links in the dashboard).
    links: {
      grafana: env.GRAFANA_URL || 'http://localhost:13000',
      prometheus: env.PROMETHEUS_URL || 'http://localhost:19090',
      alertmanager: env.ALERTMANAGER_URL || 'http://localhost:19093',
    },
    registryCacheMs: int(env.REGISTRY_CACHE_MS, 2000),
  };
}
