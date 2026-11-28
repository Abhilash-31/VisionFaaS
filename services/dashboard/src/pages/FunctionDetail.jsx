import { useState } from 'react';
import { api } from '../api.js';
import { POLICY_LABEL, triggerText } from '../format.js';
import { go, usePolling } from '../hooks.js';
import ColdStarts from './ColdStarts.jsx';
import Invocations from './Invocations.jsx';
import StatusBadge from './StatusBadge.jsx';

export default function FunctionDetail({ name }) {
  const { data: fn, error, refresh } = usePolling(() => api.get(name), 2000, [name]);
  const { data: inv } = usePolling(() => api.invocations(name, 50), 2000, [name]);
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState(null);

  async function act(fnc) {
    setBusy(true);
    setActionError(null);
    try {
      await fnc();
      await refresh();
    } catch (e) {
      setActionError(e);
    } finally {
      setBusy(false);
    }
  }

  if (error && !fn) return <section><div className="alert">{error.message}</div></section>;
  if (!fn) return <section><p className="muted">Loading…</p></section>;
  const okRuns = inv?.filter((r) => r.status === 'ok') || [];
  const avg = (rows) => (rows.length ? rows.reduce((s, r) => s + r.duration_ms, 0) / rows.length : null);
  const cold = okRuns.filter((r) => r.cold);
  const warm = okRuns.filter((r) => !r.cold);

  return (
    <section>
      <div className="page-head">
        <div>
          <h1 className="mono">{fn.name} <StatusBadge fn={fn} /></h1>
          <p className="muted">version {fn.version} · updated {new Date(fn.updatedAt).toLocaleString()}</p>
        </div>
        <div className="actions">
          <button onClick={() => go('upload', fn.name)} disabled={fn.trigger.type !== 'storage'}>Upload & test</button>
          <button onClick={() => go('fn', fn.name, 'edit')}>Edit</button>
          <button disabled={busy} onClick={() => act(() => api.redeploy(fn.name))}>Redeploy</button>
          <button className="danger" disabled={busy} onClick={() => window.confirm(`Delete ${fn.name}? Its pods and settings are removed.`) && act(async () => { await api.remove(fn.name); go(); })}>Delete</button>
        </div>
      </div>
      {actionError && <div className="alert">{actionError.message}</div>}
      {fn.statusMessage && <div className={fn.status === 'failed' ? 'alert' : 'note'}>{fn.statusMessage}</div>}
      {fn.pods?.problems?.map((p) => (
        <div className="alert" key={p.pod}><strong>{p.reason}</strong> in {p.pod} ({p.restarts} restarts){p.message && <pre>{p.message}</pre>}</div>
      ))}

      <div className="cards">
        <Card label="Pods ready / desired" value={`${fn.replicas.ready} / ${fn.replicas.desired}`} hint={fn.replicas.desired === 0 ? 'scaled to zero' : ''} />
        <Card label="Jobs waiting" value={fn.queued} />
        <Card label="Avg cold run" value={avg(cold) ? `${Math.round(avg(cold))} ms` : '–'} hint={`${cold.length} cold of last ${okRuns.length}`} />
        <Card label="Avg warm run" value={avg(warm) ? `${Math.round(avg(warm))} ms` : '–'} hint="time inside the pod" />
      </div>

      <dl className="facts">
        <dt>Trigger</dt><dd>{fn.trigger.type === 'storage' ? `upload to ${triggerText(fn.trigger)}` : 'HTTP'}</dd>
        <dt>Policy</dt><dd>{POLICY_LABEL[fn.policy]}{fn.policy === 'scale-to-zero' && ` · cooldown ${fn.cooldownS} s`}{fn.policy === 'warm-pool' && ' · at least 1 pod'} · up to {fn.maxReplicas} pods</dd>
        {(fn.policy === 'adaptive' || fn.policy === 'adaptive-pct') && <><dt>Idle time now</dt><dd>{policyText(fn)}</dd></>}
        <dt>Limits</dt><dd>{fn.runtime || 'python'} runtime · {fn.memoryMb} MB memory · {fn.timeoutS} s timeout</dd>
        <dt>HTTP invoke</dt><dd><code>curl -X POST --data-binary @photo.jpg -H 'content-type: image/jpeg' 'http://localhost:18081/invoke/{fn.name}?wait=true'</code></dd>
      </dl>

      <h2>Cold starts</h2>
      <ColdStarts name={fn.name} />

      <h2>Recent invocations</h2>
      <Invocations rows={inv} />

      <details className="code-view">
        <summary>handler.py</summary>
        <pre className="code">{fn.code}</pre>
      </details>
    </section>
  );
}

const REASON = {
  'follows-traffic': (p) => `1.5 × the expected gap of ${p.expectedGapS.toFixed(1)} s between requests`,
  sparse: (p) => `requests are ${Math.round(p.expectedGapS)} s apart, too far to keep a pod waiting`,
  'covers-gaps': (p) => `1.1 × the 95th percentile of the recent gaps, ${p.expectedGapS.toFixed(1)} s`,
  'few-requests': (p) => `only ${p.arrivals} request${p.arrivals === 1 ? '' : 's'} in the last hour, so the start value`,
};

function policyText(fn) {
  const p = fn.policyState;
  if (!p) return `${fn.cooldownS} s (start value; the controller has not run yet)`;
  return `${p.cooldownS} s · ${(REASON[p.reason] || (() => p.reason))(p)} · ${p.arrivals} requests in the last hour`;
}

function Card({ label, value, hint }) {
  return (
    <div className="card">
      <div className="card-label">{label}</div>
      <div className="card-value">{value}</div>
      {hint && <div className="card-hint">{hint}</div>}
    </div>
  );
}
