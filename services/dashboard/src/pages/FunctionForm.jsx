import { useEffect, useState } from 'react';
import thumbnailCode from '../../../../examples/thumbnail/handler.py?raw';
import detectCode from '../../../../examples/detect/handler.py?raw';
import { api } from '../api.js';
import { POLICY_LABEL } from '../format.js';
import { go } from '../hooks.js';

const EMPTY = {
  name: '',
  code: 'def handle(data: bytes, event: dict):\n    """data = the uploaded file, event = bucket/key/job_id.\n    Return bytes (stored as a file), a dict (stored as JSON) or None."""\n    return {"size": len(data)}\n',
  runtime: 'python',
  memoryMb: 256,
  timeoutS: 30,
  policy: 'scale-to-zero',
  cooldownS: 60,
  maxReplicas: 10,
  trigger: { type: 'storage', bucket: 'uploads', prefix: '', suffix: '' },
};

const RUNTIMES = {
  python: 'Python 3.12 (Pillow, NumPy, boto3)',
  'python-onnx': 'Python 3.12 + ONNX Runtime (YOLOX models in /models)',
};

const POLICY_HELP = {
  'scale-to-zero': 'No pods while idle. The pod is removed after the cooldown; the next request pays a cold start.',
  'warm-pool': 'One pod always stays running: no cold starts, but it uses resources while idle.',
  adaptive: 'Scales to zero, but the idle time follows the traffic: 1.5 × the expected gap between requests (10 to 300 s). The cooldown below is the start value.',
  'adaptive-pct': 'Scales to zero, but the idle time covers 95% of the recent gaps between requests (+10%, 10 to 300 s). Fewer cold starts than C, more idle time. The cooldown below is the start value.',
};

export default function FunctionForm({ name }) {
  const editing = Boolean(name);
  const [fn, setFn] = useState(editing ? null : EMPTY);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);

  useEffect(() => {
    if (editing) api.get(name).then(setFn).catch(setError);
  }, [editing, name]);

  if (!fn) return <section>{error ? <div className="alert">{error.message}</div> : <p className="muted">Loading…</p>}</section>;

  const set = (field, value) => setFn({ ...fn, [field]: value });
  const setTrigger = (field, value) => setFn({ ...fn, trigger: { ...fn.trigger, [field]: value } });
  const num = (field) => (e) => set(field, Number.parseInt(e.target.value, 10) || 0);

  const loadExample = () =>
    setFn({ ...fn, name: fn.name || 'thumbnail', runtime: 'python', memoryMb: 256, code: thumbnailCode,
      trigger: { type: 'storage', bucket: 'uploads', prefix: 'photos/', suffix: '' } });
  const loadDetect = () =>
    setFn({ ...fn, name: fn.name || 'yolo-tiny', runtime: 'python-onnx', memoryMb: 1024, code: detectCode,
      trigger: { type: 'storage', bucket: 'uploads', prefix: 'detect/', suffix: '' } });
  const loadFile = (e) => {
    const file = e.target.files?.[0];
    if (file) file.text().then((code) => set('code', code));
  };

  async function submit(e) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    const body = {
      code: fn.code, runtime: fn.runtime, memoryMb: fn.memoryMb, timeoutS: fn.timeoutS, policy: fn.policy,
      cooldownS: fn.cooldownS, maxReplicas: fn.maxReplicas, trigger: fn.trigger,
    };
    try {
      const saved = editing ? await api.update(name, body) : await api.create({ ...body, name: fn.name });
      go('fn', saved.name);
    } catch (err) {
      setError(err);
      window.scrollTo({ top: 0, behavior: 'smooth' });
    } finally {
      setBusy(false);
    }
  }

  return (
    <section>
      <div className="page-head">
        <div>
          <h1>{editing ? `Edit ${name}` : 'New function'}</h1>
          <p className="muted">The code is mounted into a pod of the chosen runtime image, so saving needs no image build.</p>
        </div>
        {!editing && (
          <div className="actions">
            <button type="button" onClick={loadExample}>Load thumbnail example</button>
            <button type="button" onClick={loadDetect}>Load detection example</button>
          </div>
        )}
      </div>
      {error && (
        <div className="alert">
          {error.message}
          {error.details?.length > 0 && <ul>{error.details.map((d) => <li key={d}>{d}</li>)}</ul>}
        </div>
      )}
      <form onSubmit={submit} className="form">
        <div className="grid2">
          <label>Name
            <input value={fn.name} disabled={editing} onChange={(e) => set('name', e.target.value.toLowerCase())} placeholder="thumbnail" required />
            <small>Lowercase letters, digits and dashes.</small>
          </label>
          <label>Scaling policy
            <select value={fn.policy} onChange={(e) => set('policy', e.target.value)}>
              {Object.entries(POLICY_LABEL).map(([v, l]) => <option key={v} value={v}>{l}</option>)}
            </select>
            <small>{POLICY_HELP[fn.policy]}</small>
          </label>
        </div>

        <label>Runtime
          <select value={fn.runtime || 'python'} onChange={(e) => set('runtime', e.target.value)}>
            {Object.entries(RUNTIMES).map(([v, l]) => <option key={v} value={v}>{l}</option>)}
          </select>
        </label>

        <fieldset>
          <legend>Trigger</legend>
          <div className="radio-row">
            <label className="inline"><input type="radio" checked={fn.trigger.type === 'storage'} onChange={() => setTrigger('type', 'storage')} /> Upload to a bucket</label>
            <label className="inline"><input type="radio" checked={fn.trigger.type === 'http'} onChange={() => setTrigger('type', 'http')} /> HTTP request</label>
          </div>
          {fn.trigger.type === 'storage' ? (
            <div className="grid3">
              <label>Bucket<input value={fn.trigger.bucket || ''} onChange={(e) => setTrigger('bucket', e.target.value)} placeholder="uploads" /></label>
              <label>Key prefix (optional)<input value={fn.trigger.prefix} onChange={(e) => setTrigger('prefix', e.target.value)} placeholder="photos/" /></label>
              <label>Key suffix (optional)<input value={fn.trigger.suffix} onChange={(e) => setTrigger('suffix', e.target.value)} placeholder=".jpg" /></label>
            </div>
          ) : (
            <p className="muted">Invoke with <code>POST http://localhost:18081/invoke/{fn.name || '<name>'}?wait=true</code> and the image as the request body.</p>
          )}
        </fieldset>

        <div className="grid4">
          <label>Memory (MB)<input type="number" min="128" max="4096" value={fn.memoryMb} onChange={num('memoryMb')} /></label>
          <label>Timeout (s)<input type="number" min="1" max="900" value={fn.timeoutS} onChange={num('timeoutS')} /></label>
          <label>Cooldown (s)<input type="number" min="5" max="3600" value={fn.cooldownS} onChange={num('cooldownS')} disabled={fn.policy === 'warm-pool'} /></label>
          <label>Max pods<input type="number" min="1" max="50" value={fn.maxReplicas} onChange={num('maxReplicas')} /></label>
        </div>

        <label><span>Handler code <code>handler.py</code></span>
          <textarea className="code" rows={18} spellCheck={false} value={fn.code} onChange={(e) => set('code', e.target.value)} />
        </label>
        <div className="actions">
          <label className="file-btn">Load .py file<input type="file" accept=".py,text/x-python" onChange={loadFile} /></label>
          <span className="spacer" />
          <button type="button" onClick={() => (editing ? go('fn', name) : go())}>Cancel</button>
          <button className="primary" disabled={busy}>{busy ? 'Deploying…' : editing ? 'Save and redeploy' : 'Register and deploy'}</button>
        </div>
      </form>
    </section>
  );
}
