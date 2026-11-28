import { api } from '../api.js';
import { POLICY_LABEL, triggerText } from '../format.js';
import { go, usePolling } from '../hooks.js';
import StatusBadge from './StatusBadge.jsx';

export default function FunctionList() {
  const { data, error } = usePolling(() => api.list(), 3000);
  return (
    <section>
      <div className="page-head">
        <div>
          <h1>Functions</h1>
          <p className="muted">Registered functions, their trigger and scaling policy, and how many pods are running right now.</p>
        </div>
        <button className="primary" onClick={() => go('new')}>New function</button>
      </div>
      {error && <div className="alert">API error: {error.message}</div>}
      {data && data.length === 0 && (
        <div className="empty">
          <p>No functions yet.</p>
          <button className="primary" onClick={() => go('new')}>Register the thumbnail example</button>
        </div>
      )}
      {data && data.length > 0 && (
        <table className="table clickable">
          <thead>
            <tr><th>Name</th><th>Status</th><th>Trigger</th><th>Policy</th><th className="num">Pods</th><th className="num">Queued</th><th className="num">Memory</th></tr>
          </thead>
          <tbody>
            {data.map((f) => (
              <tr key={f.name} onClick={() => go('fn', f.name)}>
                <td className="mono strong">{f.name}</td>
                <td><StatusBadge fn={f} /></td>
                <td>{triggerText(f.trigger)}</td>
                <td>{POLICY_LABEL[f.policy]}</td>
                <td className="num"><PodCount r={f.replicas} /></td>
                <td className="num">{f.queued}</td>
                <td className="num">{f.memoryMb} MB</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}

function PodCount({ r }) {
  if (!r) return '–';
  return <span className={r.desired === 0 ? 'muted' : ''}>{r.ready}/{r.desired}{r.desired === 0 ? ' (zero)' : ''}</span>;
}
