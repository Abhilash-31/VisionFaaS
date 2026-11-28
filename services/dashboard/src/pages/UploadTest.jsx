import { useEffect, useMemo, useState } from 'react';
import { api } from '../api.js';
import { ms } from '../format.js';
import { usePolling } from '../hooks.js';

export default function UploadTest({ initial }) {
  const { data: fns } = usePolling(() => api.list(), 5000);
  const storageFns = useMemo(() => (fns || []).filter((f) => f.trigger.type === 'storage'), [fns]);
  const [selected, setSelected] = useState(initial || '');
  const [uploads, setUploads] = useState([]);
  const [busy, setBusy] = useState(false);
  const fn = storageFns.find((f) => f.name === selected) || storageFns[0];

  useEffect(() => {
    if (!selected && storageFns[0]) setSelected(storageFns[0].name);
  }, [selected, storageFns]);

  // Match uploads to their invocations by key.
  const { data: inv } = usePolling(() => (fn ? api.invocations(fn.name, 100) : Promise.resolve([])), 1500, [fn?.name]);
  const byKey = useMemo(() => {
    const m = new Map();
    for (const r of [...(inv || [])].reverse()) m.set(r.key, r);
    return m;
  }, [inv]);

  async function onFiles(e) {
    const files = [...(e.target.files || [])];
    if (!fn || files.length === 0) return;
    setBusy(true);
    const stamp = Date.now().toString(36);
    for (const file of files) {
      const safe = file.name.replace(/[^A-Za-z0-9._-]/g, '_');
      const key = `${fn.trigger.prefix || ''}${stamp}-${safe}${fn.trigger.suffix && !safe.endsWith(fn.trigger.suffix) ? fn.trigger.suffix : ''}`;
      const entry = { key, file: file.name, size: file.size, started: performance.now(), preview: URL.createObjectURL(file) };
      setUploads((u) => [entry, ...u]);
      try {
        await api.upload(fn.trigger.bucket, key, file);
        entry.uploaded = performance.now();
      } catch (err) {
        entry.error = err.message;
      }
      setUploads((u) => [...u]);
    }
    setBusy(false);
    e.target.value = '';
  }

  return (
    <section>
      <div className="page-head">
        <div>
          <h1>Upload & test</h1>
          <p className="muted">Uploads go into the function's trigger bucket, exactly like any S3 client upload. The object store notifies the gateway, which queues a job; KEDA starts a pod if none is running.</p>
        </div>
      </div>
      {storageFns.length === 0 ? (
        <div className="empty"><p>No function with an upload trigger yet.</p><a href="#/new">Register one</a></div>
      ) : (
        <>
          <div className="upload-bar">
            <label>Function
              <select value={fn?.name || ''} onChange={(e) => { setSelected(e.target.value); setUploads([]); }}>
                {storageFns.map((f) => <option key={f.name} value={f.name}>{f.name}</option>)}
              </select>
            </label>
            <div className="muted">uploads to <code>{fn?.trigger.bucket}/{fn?.trigger.prefix}…</code> · pods {fn?.replicas.ready}/{fn?.replicas.desired}</div>
            <label className={`file-btn primary ${busy ? 'disabled' : ''}`}>
              {busy ? 'Uploading…' : 'Choose images'}
              <input type="file" accept="image/*" multiple disabled={busy} onChange={onFiles} />
            </label>
          </div>

          <div className="results">
            {uploads.map((u) => {
              const r = byKey.get(u.key);
              return (
                <div className="result" key={u.key}>
                  <img src={u.preview} alt={u.file} />
                  <div className="result-body">
                    <div className="mono ellipsis strong" title={u.key}>{u.file}</div>
                    <div className="muted">{(u.size / 1024 / 1024).toFixed(2)} MB</div>
                    {u.error && <span className="badge bad">{u.error}</span>}
                    {!u.error && !r && <span className="badge warn">{u.uploaded ? 'waiting for function…' : 'uploading…'}</span>}
                    {r && r.status === 'error' && <span className="badge bad" title={r.error}>function error</span>}
                    {r && r.status === 'ok' && (
                      <div>
                        <span className={`badge ${r.cold ? 'warn' : 'good'}`}>{r.cold ? 'cold' : 'warm'}</span>{' '}
                        ran {ms(r.duration_ms)}, waited {ms(r.queue_wait_ms)} in queue
                      </div>
                    )}
                  </div>
                  {r?.output && /\.(jpe?g|png|gif|webp)$/i.test(r.output.key) && (
                    <a href={api.objectUrl(r.output.bucket, r.output.key)} target="_blank" rel="noreferrer" className="thumb">
                      <img src={api.objectUrl(r.output.bucket, r.output.key)} alt="output" />
                      <span>output</span>
                    </a>
                  )}
                  {r?.output && !/\.(jpe?g|png|gif|webp)$/i.test(r.output.key) && (
                    <a href={api.objectUrl(r.output.bucket, r.output.key)} target="_blank" rel="noreferrer">view output</a>
                  )}
                </div>
              );
            })}
          </div>
        </>
      )}
    </section>
  );
}
