// The cold-start view (O4): every recent cold start of a function as one bar split into its
// steps, plus the median of each step. Data: /api/functions/<name>/coldstarts.
import { api } from '../api.js';
import { usePolling } from '../hooks.js';

export const STEPS = [
  ['activation', 'Activation', 'job queued until the pod exists (KEDA scales 0 → 1)'],
  ['scheduling', 'Scheduling', 'pod created until bound to the node'],
  ['image_pull', 'Image pull', 'image download; 0 when already on the node'],
  ['container_start', 'Container start', 'sandbox, container, Python start and runtime imports'],
  ['model_load', 'Model load', "loading the function's code and any model it loads"],
  ['connect', 'Connect', 'creating the object-store and Redis clients'],
  ['inference', 'Inference', "the function's handle() call"],
  ['other', 'Other', 'fetching the input, storing the output, Redis'],
];

const median = (xs) => {
  if (!xs.length) return 0;
  const s = [...xs].sort((a, b) => a - b);
  const m = Math.floor(s.length / 2);
  return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2;
};
const fmt = (s) => (s >= 1 ? `${s.toFixed(2)} s` : `${Math.round(s * 1000)} ms`);

function Bar({ steps, total, scale }) {
  return (
    <div className="cs-bar" style={{ width: `${Math.max(2, (total / scale) * 100)}%` }}>
      {STEPS.map(([key, label], i) => steps[key] > 0 && (
        <span key={key} className={`cs-seg cs-s${i + 1}`} style={{ flexGrow: steps[key] }} title={`${label}: ${fmt(steps[key])}`} />
      ))}
    </div>
  );
}

export default function ColdStarts({ name }) {
  const { data, error } = usePolling(() => api.coldstarts(name, 10), 5000, [name]);
  if (error) return <p className="muted">Cold-start data unavailable: {error.message}</p>;
  if (!data) return <p className="muted">Loading…</p>;
  if (!data.length) {
    return <p className="muted">No cold start recorded yet. The next request after the function has scaled to zero will show up here.</p>;
  }
  const med = Object.fromEntries(STEPS.map(([k]) => [k, median(data.map((d) => d.steps[k]))]));
  const medTotal = median(data.map((d) => d.total));
  const scale = Math.max(...data.map((d) => d.total), medTotal);
  return (
    <div className="cs">
      <div className="cs-legend">
        {STEPS.map(([key, label, help], i) => (
          <span key={key} title={help}><i className={`cs-swatch cs-s${i + 1}`} />{label}</span>
        ))}
      </div>
      <table className="table small cs-table">
        <thead>
          <tr><th>When</th><th className="num">Total</th><th className="cs-col">Steps (hover a segment for its time)</th></tr>
        </thead>
        <tbody>
          {data.map((d) => (
            <tr key={d.job_id}>
              <td className="mono" title={d.pod}>{new Date(d.at * 1000).toLocaleTimeString()}</td>
              <td className="num">{fmt(d.total)}</td>
              <td className="cs-col"><Bar steps={d.steps} total={d.total} scale={scale} /></td>
            </tr>
          ))}
        </tbody>
      </table>
      <table className="table small cs-medians">
        <thead>
          <tr><th>Median of the last {data.length}</th>{STEPS.map(([k, label]) => <th key={k} className="num">{label}</th>)}<th className="num">Total</th></tr>
        </thead>
        <tbody>
          <tr><td className="muted">seconds</td>{STEPS.map(([k]) => <td key={k} className="num">{med[k].toFixed(3)}</td>)}<td className="num strong">{medTotal.toFixed(3)}</td></tr>
        </tbody>
      </table>
    </div>
  );
}
