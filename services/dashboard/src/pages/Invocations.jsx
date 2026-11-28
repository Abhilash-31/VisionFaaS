import { api } from '../api.js';
import { ago, ms } from '../format.js';

export default function Invocations({ rows, showFunction = false }) {
  if (!rows) return <p className="muted">Loading…</p>;
  if (rows.length === 0) return <p className="muted">No invocations yet. Upload an image to the trigger bucket to run the function.</p>;
  return (
    <table className="table small">
      <thead>
        <tr>
          <th>When</th>{showFunction && <th>Function</th>}<th>Input</th><th>Start</th><th className="num">Queue wait</th>
          <th className="num">Duration</th><th>Result</th><th>Pod</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((r) => (
          <tr key={r.job_id}>
            <td title={new Date(r.ts * 1000).toLocaleString()}>{ago(r.ts)}</td>
            {showFunction && <td className="mono">{r.function}</td>}
            <td className="mono ellipsis" title={`${r.bucket}/${r.key}`}>{r.key}</td>
            <td>{r.cold ? <span className="badge warn">cold</span> : <span className="badge good">warm</span>}</td>
            <td className="num">{ms(r.queue_wait_ms)}</td>
            <td className="num">{ms(r.duration_ms)}</td>
            <td>
              {r.status === 'ok' ? (
                r.output ? <a href={api.objectUrl(r.output.bucket, r.output.key)} target="_blank" rel="noreferrer">output</a> : 'ok'
              ) : (
                <span className="badge bad" title={r.error}>error</span>
              )}
            </td>
            <td className="mono muted ellipsis" title={r.pod}>{r.pod?.split('-').slice(-1)[0]}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
