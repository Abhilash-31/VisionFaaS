// Kubernetes side of a registered function: rendering its objects (pure, unit-tested)
// and applying/removing them with server-side apply.
import { createHash } from 'node:crypto';

export const FIELD_MANAGER = 'visionfaas-api';
export const MANAGED_BY = 'visionfaas-api';
export const objectName = (fnName) => `fn-${fnName}`;
export const queueName = (fnName) => `fn:${fnName}`;

/** How far back the gateway's activity endpoint looks. It must cover at least one KEDA poll,
 *  otherwise a request between two polls could go unnoticed. */
export const activityWindow = (pollingInterval) => pollingInterval + 1;

/** Policy -> KEDA ScaledObject settings. Policies C and C2 (adaptive, adaptive-pct) start like A;
 *  the policy controller (O5, O6) adjusts its cooldownPeriod at runtime. */
export function scalingFor(fn) {
  switch (fn.policy) {
    case 'warm-pool':
      return { minReplicaCount: 1, cooldownPeriod: fn.cooldownS };
    case 'adaptive':
    case 'adaptive-pct':
    case 'scale-to-zero':
    default:
      return { minReplicaCount: 0, cooldownPeriod: fn.cooldownS };
  }
}

export function renderResources(fn, cfg) {
  const name = objectName(fn.name);
  const ns = cfg.namespace;
  const labels = {
    'app.kubernetes.io/name': name,
    'app.kubernetes.io/part-of': 'visionfaas',
    'app.kubernetes.io/managed-by': MANAGED_BY,
    'visionfaas.io/function': fn.name,
  };
  // Changing the code (or any setting) changes this hash, which rolls the pods.
  const codeHash = createHash('sha256')
    .update(JSON.stringify([fn.code, fn.memoryMb, fn.timeoutS, fn.version, fn.runtime]))
    .digest('hex')
    .slice(0, 16);
  const memLimit = `${fn.memoryMb}Mi`;
  const memRequest = `${Math.max(64, Math.floor(fn.memoryMb / 4))}Mi`;

  const configMap = {
    apiVersion: 'v1',
    kind: 'ConfigMap',
    metadata: { name: `${name}-code`, namespace: ns, labels },
    data: { 'handler.py': fn.code },
  };

  const deployment = {
    apiVersion: 'apps/v1',
    kind: 'Deployment',
    metadata: { name, namespace: ns, labels },
    spec: {
      // replicas is left out on purpose: KEDA owns it. A new function starts with one pod,
      // which also checks that the code loads, and scales to zero after its cooldown.
      selector: { matchLabels: { 'visionfaas.io/function': fn.name } },
      template: {
        metadata: { labels, annotations: { 'visionfaas.io/code-hash': codeHash } },
        spec: {
          terminationGracePeriodSeconds: 10,
          enableServiceLinks: false, // keep Kubernetes from injecting REDIS_PORT=tcp://... etc.
          securityContext: { runAsNonRoot: true },
          containers: [
            {
              name: 'function',
              image: cfg.runtimeImages[fn.runtime] || cfg.runtimeImages.python,
              imagePullPolicy: 'IfNotPresent',
              env: [
                { name: 'FUNCTION_NAME', value: fn.name },
                { name: 'QUEUE', value: queueName(fn.name) },
                { name: 'FUNCTION_TIMEOUT', value: String(fn.timeoutS) },
                { name: 'OUTPUT_BUCKET', value: cfg.outputBucket },
                { name: 'HANDLER_FILE', value: '/code/handler.py' },
                ...Object.entries(cfg.functionEnv).map(([k, value]) => ({ name: k, value })),
                { name: 'POD_NAME', valueFrom: { fieldRef: { fieldPath: 'metadata.name' } } },
              ],
              envFrom: [{ secretRef: { name: cfg.functionS3Secret } }],
              volumeMounts: [{ name: 'code', mountPath: '/code', readOnly: true }],
              readinessProbe: {
                exec: { command: ['test', '-f', '/tmp/ready'] },
                periodSeconds: 1,
                failureThreshold: 120,
              },
              resources: {
                requests: { cpu: '100m', memory: memRequest },
                limits: { cpu: '1', memory: memLimit },
              },
            },
          ],
          volumes: [{ name: 'code', configMap: { name: `${name}-code` } }],
        },
      },
    },
  };

  const scaling = scalingFor(fn);
  const scaledObject = {
    apiVersion: 'keda.sh/v1alpha1',
    kind: 'ScaledObject',
    metadata: { name, namespace: ns, labels: { ...labels, 'visionfaas.io/policy': fn.policy } },
    spec: {
      scaleTargetRef: { name },
      minReplicaCount: scaling.minReplicaCount,
      maxReplicaCount: fn.maxReplicas,
      pollingInterval: cfg.pollingInterval,
      cooldownPeriod: scaling.cooldownPeriod,
      advanced: { horizontalPodAutoscalerConfig: { behavior: { scaleDown: { stabilizationWindowSeconds: 30 } } } },
      triggers: [
        // Backlog: wakes the function from zero and scales it out (5 waiting jobs per pod).
        {
          type: 'redis',
          name: 'backlog',
          metadata: {
            address: cfg.redisAddressForKeda,
            listName: queueName(fn.name),
            listLength: '5',
            activationListLength: '0',
          },
        },
        // Recent requests: keeps the function "active" while requests keep arriving, even when
        // a warm pod empties the queue before KEDA looks. Without it, cooldownPeriod would count
        // from the last time KEDA happened to see a backlog instead of from the last request,
        // and busy functions were scaled to zero (O1 results, finding 3). The target is huge so
        // this trigger never drives scale-out; it only affects activation.
        {
          type: 'metrics-api',
          name: 'recent-requests',
          metadata: {
            url: `${cfg.kedaGatewayUrl}/keda/activity/${fn.name}?window=${activityWindow(cfg.pollingInterval)}`,
            valueLocation: 'arrivals',
            targetValue: '1000000',
            activationTargetValue: '0',
            timeout: '2000',
          },
        },
      ],
    },
  };
  return [configMap, deployment, scaledObject];
}

/** Summarize the pods of a function for the dashboard. */
export function summarizePods(pods) {
  const out = { total: pods.length, ready: 0, problems: [] };
  for (const p of pods) {
    const conds = p.status?.conditions || [];
    if (conds.some((c) => c.type === 'Ready' && c.status === 'True')) out.ready += 1;
    for (const cs of p.status?.containerStatuses || []) {
      const waiting = cs.state?.waiting;
      if (waiting && waiting.reason && waiting.reason !== 'ContainerCreating') {
        const last = cs.lastState?.terminated;
        out.problems.push({
          pod: p.metadata?.name,
          reason: waiting.reason,
          message: (last?.message || waiting.message || '').slice(0, 500),
          restarts: cs.restartCount || 0,
        });
      }
    }
  }
  return out;
}

/** Real cluster access. Every method is also implemented by the fake used in tests. */
export async function createKube(cfg) {
  const k8s = await import('@kubernetes/client-node');
  const kc = new k8s.KubeConfig();
  kc.loadFromDefault(); // in-cluster service account, or ~/.kube/config when run locally
  const objects = k8s.KubernetesObjectApi.makeApiClient(kc);
  const apps = kc.makeApiClient(k8s.AppsV1Api);
  const core = kc.makeApiClient(k8s.CoreV1Api);
  const ns = cfg.namespace;
  const notFound = (e) => e?.code === 404 || e?.statusCode === 404 || e?.body?.code === 404;

  return {
    async apply(resources) {
      for (const obj of resources) {
        await objects.patch(obj, undefined, undefined, FIELD_MANAGER, true, k8s.PatchStrategy.ServerSideApply);
      }
    },
    async remove(fnName) {
      const name = objectName(fnName);
      const refs = [
        { apiVersion: 'keda.sh/v1alpha1', kind: 'ScaledObject', metadata: { name, namespace: ns } },
        { apiVersion: 'apps/v1', kind: 'Deployment', metadata: { name, namespace: ns } },
        { apiVersion: 'v1', kind: 'ConfigMap', metadata: { name: `${name}-code`, namespace: ns } },
      ];
      for (const ref of refs) {
        try {
          await objects.delete(ref, undefined, undefined, undefined, undefined, 'Background');
        } catch (e) {
          if (!notFound(e)) throw e;
        }
      }
    },
    /** name -> { desired, ready } for every function deployment the API manages. */
    async replicas() {
      const list = await apps.listNamespacedDeployment({
        namespace: ns,
        labelSelector: `app.kubernetes.io/managed-by=${MANAGED_BY}`,
      });
      const out = {};
      for (const d of list.items) {
        const fn = d.metadata?.labels?.['visionfaas.io/function'];
        if (fn) out[fn] = { desired: d.spec?.replicas ?? 0, ready: d.status?.readyReplicas ?? 0 };
      }
      return out;
    },
    async pods(fnName) {
      const list = await core.listNamespacedPod({ namespace: ns, labelSelector: `visionfaas.io/function=${fnName}` });
      return summarizePods(list.items);
    },
    /** Policy C: change a function's idle time (KEDA applies it without a restart). A merge
     *  patch under its own field manager; the next deploy (server-side apply) sets it back to
     *  the function's start value and the controller adjusts it again on its next tick. */
    async setCooldown(fnName, seconds) {
      await objects.patch(
        { apiVersion: 'keda.sh/v1alpha1', kind: 'ScaledObject', metadata: { name: objectName(fnName), namespace: ns }, spec: { cooldownPeriod: seconds } },
        undefined, undefined, 'visionfaas-policy-c', undefined, k8s.PatchStrategy.MergePatch,
      );
    },
    /** Events of one pod (the monitor reads the kubelet's "Pulled" event from them). */
    async podEvents(podName) {
      const list = await core.listNamespacedEvent({ namespace: ns, fieldSelector: `involvedObject.name=${podName}` });
      return list.items;
    },
    /** Calls onEvent(type, pod) for every change to a function pod; reconnects on its own.
     *  Returns a function that stops the watch. */
    async watchPods(onEvent) {
      const watch = new k8s.Watch(kc);
      let stopped = false;
      let ctrl = null;
      const begin = async () => {
        if (stopped) return;
        try {
          ctrl = await watch.watch(
            `/api/v1/namespaces/${ns}/pods`,
            { labelSelector: `app.kubernetes.io/managed-by=${MANAGED_BY}` },
            (type, obj) => onEvent(type, obj),
            () => setTimeout(begin, 1000), // the server ends watches every few minutes
          );
        } catch {
          setTimeout(begin, 2000);
        }
      };
      await begin();
      return () => {
        stopped = true;
        ctrl?.abort();
      };
    },
  };
}
