// Firing alerts from Alertmanager (O4), shown above every page.
import { api } from '../api.js';
import { usePolling } from '../hooks.js';

export default function AlertBanner({ links }) {
  const { data } = usePolling(() => api.alerts(), 5000);
  const firing = (data || []).filter((a) => a.status === 'firing');
  if (!firing.length) return null;
  return (
    <div className={`alert-banner ${firing.some((a) => a.severity === 'critical') ? 'critical' : ''}`}>
      <strong>{firing.length} alert{firing.length > 1 ? 's' : ''} firing</strong>
      <ul>
        {firing.map((a) => (
          <li key={a.id}>
            <span className="badge bad">{a.severity || 'alert'}</span> <span className="strong">{a.name}</span>
            {a.summary && <> · {a.summary}</>}
            <span className="muted"> · since {new Date(a.startsAt).toLocaleTimeString()}</span>
          </li>
        ))}
      </ul>
      {links?.alertmanager && <a href={links.alertmanager} target="_blank" rel="noreferrer">Open Alertmanager</a>}
    </div>
  );
}
