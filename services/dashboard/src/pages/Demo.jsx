// Live demo page: detection on a photo, scaling a function out and back, and a race between
// the keep-alive policies. Everything runs through the API; nothing needs a terminal.
import { useEffect, useMemo, useRef, useState } from 'react';
import thumbnailCode from '../../../../examples/thumbnail/handler.py?raw';
import { api } from '../api.js';
import { usePolling } from '../hooks.js';

const SAMPLE = { bucket: 'inputs', key: 'samples/dog.jpg' };
const sec = (msv) => `${(msv / 1000).toFixed(msv < 10000 ? 2 : 1)} s`;
const sleep = (msv) => new Promise((r) => setTimeout(r, msv));

/** One light per pod: green = ready, amber = starting, outline = none. */
export function PodLights({ replicas, max = 10, size = 'big' }) {
  const desired = replicas?.desired ?? 0;
  const ready = replicas?.ready ?? 0;
  const n = Math.min(max, Math.max(desired, ready));
  const lights = Array.from({ length: n }, (_, i) => (i < ready ? 'ready' : 'starting'));
  return (
    <div className={`pod-lights ${size}`} aria-label={`${ready} of ${desired} pods ready`}>
      {n === 0 ? <span className="pod none" /> : lights.map((s, i) => <span key={i} className={`pod ${s}`} />)}
      <span className="pod-text">
        {n === 0 ? 'no pods (scaled to zero)' : `${ready} ready${desired > ready ? `, ${desired - ready} starting` : ''}`}
      </span>
    </div>
  );
}

function idleTimeText(fn) {
  if (!fn) return '';
  if (fn.policy === 'warm-pool') return 'never scales to zero';
  const s = fn.policyState?.cooldownS ?? fn.cooldownS;
  return `${s} s`;
}

export default function Demo({ section }) {
  const tab = section || 'detect';
  const link = (id, label) => (
    <a href={`#/demo/${id}`} className={tab === id ? 'demo-tab active' : 'demo-tab'}>{label}</a>
  );
  return (
    <section>
      <div className="page-head">
        <div>
          <h1>Live demo</h1>
          <p className="muted">Scale-to-zero serverless functions for object detection: watch cold starts, autoscaling and keep-alive policies happen live.</p>
        </div>
      </div>
      <nav className="demo-tabs">
        {link('detect', '1 · Detect objects')}
        {link('scale', '2 · Scale out and back')}
        {link('race', '3 · Policy race')}
      </nav>
      {tab === 'detect' && <DetectDemo />}
      {tab === 'scale' && <ScaleDemo />}
      {tab === 'race' && <RaceDemo />}
    </section>
  );
}

// ---------------------------------------------------------------- 1. detection
function DetectDemo() {
  const { data: fns } = usePolling(() => api.list(), 5000);
  const detectFns = useMemo(() => (fns || []).filter((f) => f.runtime === 'python-onnx' && f.status === 'ready'), [fns]);
  const [name, setName] = useState('');
  useEffect(() => {
    if (!name && detectFns.length) setName((detectFns.find((f) => f.name === 'yolo-tiny') || detectFns[0]).name);
  }, [detectFns, name]);
  const { data: fn } = usePolling(() => (name ? api.get(name) : Promise.resolve(null)), 700, [name]);

  const [run, setRun] = useState(null); // {t0, preview, hadPod}
  const [now, setNow] = useState(0);
  const [last, setLast] = useState(null);
  const [history, setHistory] = useState([]);
  const [error, setError] = useState(null);
  const [camera, setCamera] = useState(false);

  useEffect(() => {
    if (!run) return undefined;
    const id = setInterval(() => setNow(performance.now()), 50);
    return () => clearInterval(id);
  }, [run]);

  async function send(blob) {
    if (!name || run) return;
    setError(null);
    const preview = URL.createObjectURL(blob);
    const hadPod = (fn?.replicas?.ready ?? 0) > 0;
    const t0 = performance.now();
    setRun({ t0, preview, hadPod });
    setNow(t0);
    try {
      const r = await api.invoke(name, blob, blob.type || 'image/jpeg');
      const ms = performance.now() - t0;
      const waited = r.startup?.ready && r.enqueuedAt ? r.startup.ready > r.enqueuedAt : Boolean(r.cold);
      const podWait = waited ? Math.max(0, (r.startup.ready - r.enqueuedAt) * 1000) : 0;
      const entry = { ms, waited, podWait, preview, value: r.value, queueMs: r.queue_wait_ms, runMs: r.duration_ms, fn: name };
      setLast(entry);
      setHistory((h) => [entry, ...h].slice(0, 12));
    } catch (e) {
      setError(e.message);
    } finally {
      setRun(null);
    }
  }

  async function sendSample() {
    const res = await fetch(api.objectUrl(SAMPLE.bucket, SAMPLE.key));
    if (!res.ok) return setError('sample image not found (run setup-local.sh once)');
    return send(await res.blob());
  }

  const onDrop = (e) => {
    e.preventDefault();
    const file = e.dataTransfer.files?.[0];
    if (file) send(file);
  };

  const phase = !run ? null : (fn?.replicas?.ready ?? 0) === 0 ? 'Starting a pod (cold start)…' : 'Running detection…';

  return (
    <div className="demo-grid">
      <div className="demo-panel">
        <div className="demo-controls">
          <label>Function
            <select value={name} onChange={(e) => setName(e.target.value)}>
              {detectFns.map((f) => <option key={f.name} value={f.name}>{f.name}</option>)}
            </select>
          </label>
          <PodLights replicas={fn?.replicas} />
        </div>
        <div className="drop" onDragOver={(e) => e.preventDefault()} onDrop={onDrop}>
          <p className="strong">Drop a photo here</p>
          <div className="actions center">
            <label className={`file-btn primary${run ? ' disabled' : ''}`}>Choose photo
              <input type="file" accept="image/jpeg,image/png" disabled={Boolean(run)}
                onChange={(e) => { const f = e.target.files?.[0]; if (f) send(f); e.target.value = ''; }} />
            </label>
            <button onClick={sendSample} disabled={Boolean(run) || !name}>Use sample photo</button>
            <button onClick={() => setCamera((c) => !c)} disabled={Boolean(run)}>{camera ? 'Close camera' : 'Use camera'}</button>
          </div>
        </div>
        {camera && <Camera onSnap={send} busy={Boolean(run)} />}
        {error && <div className="alert">{error}</div>}
        <div className="explain">
          <p><strong>What happens:</strong> the photo is stored in the object store and a job goes into the function's queue.
            If the function has no pod, KEDA starts one: that wait is the <strong>cold start</strong>. A second request right
            after finds the pod running (<strong>warm</strong>). After {idleTimeText(fn) || 'its idle time'} without requests
            the pod is removed again.</p>
        </div>
      </div>

      <div className="demo-panel">
        {run ? (
          <div className="timer-box">
            <div className="big-timer">{sec(now - run.t0)}</div>
            <div className="phase">{phase}</div>
            <img className="preview" src={run.preview} alt="sent" />
          </div>
        ) : last ? (
          <DetectResult entry={last} />
        ) : (
          <div className="empty"><p>Send a photo to see the detections and how long it took.</p></div>
        )}
        {history.length > 0 && (
          <>
            <h3>Recent requests</h3>
            <div className="history">
              {history.map((h, i) => (
                <div key={i} className="hist-row">
                  <span className={`badge ${h.waited ? 'bad' : 'good'}`}>{h.waited ? 'COLD' : 'WARM'}</span>
                  <span className="hist-bar"><span className={h.waited ? 'cold' : 'warm'} style={{ width: `${Math.min(100, (h.ms / 4000) * 100)}%` }} /></span>
                  <span className="num">{sec(h.ms)}</span>
                </div>
              ))}
            </div>
          </>
        )}
      </div>
    </div>
  );
}

function DetectResult({ entry }) {
  const v = entry.value || {};
  const w = v.image?.width || 1;
  const h = v.image?.height || 1;
  const dets = v.detections || [];
  return (
    <div>
      <div className="result-head">
        <span className={`big-badge ${entry.waited ? 'cold' : 'warm'}`}>{entry.waited ? 'COLD START' : 'WARM'}</span>
        <span className="big-timer small">{sec(entry.ms)}</span>
      </div>
      <p className="muted">
        {entry.waited ? `Waited ${sec(entry.podWait)} for a pod to start, then ` : 'A pod was already running; '}
        detection took {sec(entry.runMs || 0)}{v.inference_ms ? ` (model: ${Math.round(v.inference_ms)} ms)` : ''}.
      </p>
      <div className="det-stage">
        <img src={entry.preview} alt="result" />
        <svg viewBox={`0 0 ${w} ${h}`} preserveAspectRatio="none">
          {dets.map((d, i) => {
            const [x1, y1, x2, y2] = d.box;
            const fs = Math.max(12, w / 40);
            return (
              <g key={i}>
                <rect x={x1} y={y1} width={x2 - x1} height={y2 - y1} className="det-box" strokeWidth={Math.max(2, w / 300)} />
                <rect x={x1} y={Math.max(0, y1 - fs * 1.3)} width={fs * (d.label.length * 0.62 + 3)} height={fs * 1.3} className="det-label-bg" />
                <text x={x1 + fs * 0.3} y={Math.max(fs, y1 - fs * 0.3)} fontSize={fs} className="det-label">{`${d.label} ${Math.round(d.score * 100)}%`}</text>
              </g>
            );
          })}
        </svg>
      </div>
      <p className="muted">{dets.length ? `Found ${dets.length}: ${dets.map((d) => d.label).join(', ')}` : 'No objects found.'}</p>
    </div>
  );
}

function Camera({ onSnap, busy }) {
  const video = useRef(null);
  const [err, setErr] = useState(null);
  useEffect(() => {
    let stream;
    navigator.mediaDevices?.getUserMedia({ video: true })
      .then((s) => { stream = s; if (video.current) video.current.srcObject = s; })
      .catch((e) => setErr(e.message));
    return () => stream?.getTracks().forEach((t) => t.stop());
  }, []);
  function snap() {
    const v = video.current;
    if (!v?.videoWidth) return;
    const c = document.createElement('canvas');
    c.width = v.videoWidth;
    c.height = v.videoHeight;
    c.getContext('2d').drawImage(v, 0, 0);
    c.toBlob((b) => b && onSnap(b), 'image/jpeg', 0.9);
  }
  if (err) return <div className="alert">Camera not available: {err}</div>;
  return (
    <div className="camera">
      <video ref={video} autoPlay playsInline muted />
      <button className="primary" onClick={snap} disabled={busy}>Take photo and detect</button>
    </div>
  );
}

// ---------------------------------------------------------------- 2. scaling
function ScaleDemo() {
  const { data: fns } = usePolling(() => api.list(), 5000);
  const choices = useMemo(() => (fns || []).filter((f) => f.status === 'ready' && f.policy !== 'warm-pool'), [fns]);
  const [name, setName] = useState('');
  useEffect(() => {
    if (!name && choices.length) setName((choices.find((f) => f.name === 'yolo-m') || choices[0]).name);
  }, [choices, name]);
  const [count, setCount] = useState(150);
  const [series, setSeries] = useState([]); // {t, ready, desired, queued}
  const [sentAt, setSentAt] = useState(null);
  const [idleSince, setIdleSince] = useState(null);
  const [error, setError] = useState(null);

  const { data: fn } = usePolling(async () => {
    if (!name) return null;
    const f = await api.get(name);
    const t = Date.now() / 1000;
    setSeries((s) => [...s.filter((p) => p.t > t - 150), { t, ready: f.replicas.ready, desired: f.replicas.desired, queued: f.queued }]);
    return f;
  }, 1000, [name]);

  useEffect(() => { setSeries([]); setSentAt(null); }, [name]);
  const busy = (fn?.queued ?? 0) > 0;
  const ready = fn?.replicas?.ready ?? 0;
  useEffect(() => {
    if (!fn) return;
    if (busy || ready === 0) setIdleSince(null);
    else if (!idleSince) setIdleSince(Date.now());
  }, [fn, busy, ready, idleSince]);

  async function burst() {
    setError(null);
    try {
      await api.burst(name, count);
      setSentAt(Date.now() / 1000);
    } catch (e) {
      setError(e.message);
    }
  }

  const cooldown = fn ? (fn.policyState?.cooldownS ?? fn.cooldownS) : 0;
  const idleFor = idleSince ? Math.floor((Date.now() - idleSince) / 1000) : 0;
  const maxQ = Math.max(10, ...series.map((p) => p.queued));
  return (
    <div className="demo-grid">
      <div className="demo-panel">
        <div className="demo-controls">
          <label>Function
            <select value={name} onChange={(e) => setName(e.target.value)}>
              {choices.map((f) => <option key={f.name} value={f.name}>{f.name}</option>)}
            </select>
          </label>
          <label>Requests: <strong>{count}</strong>
            <input type="range" min="20" max="300" step="10" value={count} onChange={(e) => setCount(Number(e.target.value))} />
          </label>
          <button className="primary big" onClick={burst} disabled={!name || busy}>Send {count} requests</button>
        </div>
        {error && <div className="alert">{error}</div>}
        <div className="scale-status">
          <div>
            <div className="card-label">Pods</div>
            <PodLights replicas={fn?.replicas} max={fn?.maxReplicas || 10} />
          </div>
          <div>
            <div className="card-label">Jobs waiting in the queue</div>
            <div className="big-number">{fn?.queued ?? 0}</div>
            <div className="queue-bar"><span style={{ width: `${Math.min(100, ((fn?.queued ?? 0) / maxQ) * 100)}%` }} /></div>
          </div>
          <div>
            <div className="card-label">Back to zero</div>
            <div className="big-number">
              {ready === 0 ? '0 pods' : busy ? 'busy' : `in ${Math.max(0, cooldown - idleFor)} s`}
            </div>
            <div className="card-hint">{ready > 0 && !busy ? `idle for ${idleFor} s of ${cooldown} s` : `idle time ${cooldown} s`}</div>
          </div>
        </div>
        <div className="explain">
          <p><strong>What happens:</strong> the requests all go into the function's queue at once. KEDA asks for one pod per
            5 waiting jobs (up to {fn?.maxReplicas || 10}); Kubernetes adds them in steps of up to 4 every 15 s. When the queue is
            empty, the extra pods go first, and the last one is removed after the idle time.</p>
        </div>
      </div>
      <div className="demo-panel">
        <MiniChart title="Pods ready" series={series} field="ready" color="var(--accent)" step start={sentAt} />
        <MiniChart title="Jobs waiting" series={series} field="queued" color="var(--warn)" start={sentAt} />
        <p className="muted small">Last 2.5 minutes, one sample per second. The dashed line marks the burst.</p>
      </div>
    </div>
  );
}

function MiniChart({ title, series, field, color, step = false, start }) {
  const W = 520;
  const H = 120;
  const pad = 24;
  const t1 = Date.now() / 1000;
  const t0 = t1 - 150;
  const maxV = Math.max(field === 'ready' ? 2 : 10, ...series.map((p) => p[field]));
  const x = (t) => pad + ((t - t0) / (t1 - t0)) * (W - pad - 4);
  const y = (v) => H - 18 - (v / maxV) * (H - 30);
  let d = '';
  series.forEach((p, i) => {
    if (i === 0) d += `M${x(p.t)},${y(p[field])}`;
    else if (step) d += `H${x(p.t)}V${y(p[field])}`;
    else d += `L${x(p.t)},${y(p[field])}`;
  });
  const last = series.at(-1);
  return (
    <div className="mini-chart">
      <div className="mini-title">{title}<span className="num">{last ? last[field] : 0}</span></div>
      <svg viewBox={`0 0 ${W} ${H}`} role="img" aria-label={`${title} over the last 2.5 minutes`}>
        <line x1={pad} x2={W} y1={y(0)} y2={y(0)} className="axis" />
        <text x={pad - 6} y={y(maxV) + 4} className="tick" textAnchor="end">{maxV}</text>
        <text x={pad - 6} y={y(0) + 4} className="tick" textAnchor="end">0</text>
        {start && start > t0 && <line x1={x(start)} x2={x(start)} y1={8} y2={y(0)} className="marker" />}
        {d && <path d={d} fill="none" stroke={color} strokeWidth="2.5" />}
      </svg>
    </div>
  );
}

// ---------------------------------------------------------------- 3. policy race
const RACERS = [
  { name: 'demo-a', policy: 'scale-to-zero', title: 'A · Scale to zero', what: 'Removes the pod after a fixed idle time.' },
  { name: 'demo-b', policy: 'warm-pool', title: 'B · Warm pool', what: 'Always keeps one pod running.' },
  { name: 'demo-c', policy: 'adaptive', title: 'C · Adaptive', what: 'Learns the gap between requests and keeps the pod 1.5 × that long (at least 10 s).' },
];

function RaceDemo() {
  const [idle, setIdle] = useState(30);
  const [gap, setGap] = useState(5);
  const [total, setTotal] = useState(10);
  const [setup, setSetup] = useState(null); // null | 'working' | 'done' | error text
  const [phase, setPhase] = useState('idle'); // idle | running | cooling | done
  const [sent, setSent] = useState(0);
  const [stats, setStats] = useState({}); // name -> {reqs:[{waited, ms}], podSeconds, zeroAfter}
  const endRef = useRef(null);
  const statsRef = useRef({});
  statsRef.current = stats;

  const { data: live } = usePolling(async () => {
    const out = {};
    await Promise.all(RACERS.map(async (r) => {
      try { out[r.name] = await api.get(r.name); } catch { out[r.name] = null; }
    }));
    return out;
  }, 1000);

  // pod-seconds and "back to zero" while the race runs
  useEffect(() => {
    if (!live || (phase !== 'running' && phase !== 'cooling')) return;
    setStats((s) => {
      const n = { ...s };
      for (const r of RACERS) {
        const cur = { reqs: [], podSeconds: 0, zeroAfter: null, ...(n[r.name] || {}) };
        const ready = live[r.name]?.replicas?.ready ?? 0;
        cur.podSeconds += ready;
        if (phase === 'cooling' && endRef.current && cur.zeroAfter === null && (live[r.name]?.replicas?.desired ?? 1) === 0) {
          cur.zeroAfter = Math.round((Date.now() - endRef.current) / 1000);
        }
        n[r.name] = cur;
      }
      return n;
    });
    if (phase === 'cooling') {
      const all = RACERS.filter((r) => r.policy !== 'warm-pool').every((r) => statsRef.current[r.name]?.zeroAfter !== null && statsRef.current[r.name]?.zeroAfter !== undefined);
      if (all || Date.now() - endRef.current > (idle + 60) * 1000) setPhase('done');
    }
  }, [live]); // eslint-disable-line react-hooks/exhaustive-deps

  const missing = live && RACERS.some((r) => !live[r.name]);
  const readyToRace = live && !missing
    && live['demo-a'].replicas.desired === 0 && live['demo-c'].replicas.desired === 0
    && live['demo-b'].replicas.ready >= 1;

  async function prepare() {
    setSetup('working');
    try {
      for (const r of RACERS) {
        const body = { code: thumbnailCode, runtime: 'python', memoryMb: 256, timeoutS: 30, policy: r.policy,
          cooldownS: idle, maxReplicas: 3, trigger: { type: 'http' } };
        try {
          await api.create({ name: r.name, ...body });
        } catch (e) {
          if (!/exists/i.test(e.message)) throw e;
          await api.update(r.name, body);
        }
        await api.resetHistory(r.name);
      }
      setSetup('done');
      setPhase('idle');
      setStats({});
    } catch (e) {
      setSetup(e.message);
    }
  }

  async function start() {
    setStats(Object.fromEntries(RACERS.map((r) => [r.name, { reqs: [], podSeconds: 0, zeroAfter: null }])));
    setSent(0);
    setPhase('running');
    await Promise.all(RACERS.map((r) => api.resetHistory(r.name)));
    const t0 = Date.now();
    const pending = [];
    for (let i = 0; i < total; i += 1) {
      await sleep(Math.max(0, t0 + i * gap * 1000 - Date.now()));
      setSent(i + 1);
      for (const r of RACERS) {
        const t = performance.now();
        pending.push(api.invokeRef(r.name, SAMPLE).then((res) => {
          const waited = res.startup?.ready && res.enqueuedAt ? res.startup.ready > res.enqueuedAt : Boolean(res.cold);
          setStats((s) => {
            const cur = s[r.name] || { reqs: [], podSeconds: 0, zeroAfter: null };
            return { ...s, [r.name]: { ...cur, reqs: [...cur.reqs, { i, waited, ms: performance.now() - t }] } };
          });
        }).catch(() => {}));
      }
    }
    await Promise.all(pending);
    endRef.current = Date.now();
    setPhase('cooling');
  }

  const banner = {
    idle: readyToRace ? 'Ready: A and C have no pods, B has its warm pod.' : 'Prepare the race first, then wait until A and C are at 0 pods and B has 1 pod.',
    running: `Sending request ${sent} of ${total} to all three (one every ${gap} s)…`,
    cooling: 'Traffic stopped. Who frees their pod first?',
    done: 'Done. Compare cold starts and machine time (pod-seconds).',
  }[phase];

  return (
    <div>
      <div className="demo-panel">
        <div className="demo-controls">
          <label>A's idle time
            <select value={idle} onChange={(e) => setIdle(Number(e.target.value))} disabled={phase === 'running'}>
              {[20, 30, 60].map((v) => <option key={v} value={v}>{v} s</option>)}
            </select>
          </label>
          <label>One request every
            <select value={gap} onChange={(e) => setGap(Number(e.target.value))} disabled={phase === 'running'}>
              {[3, 5, 8].map((v) => <option key={v} value={v}>{v} s</option>)}
            </select>
          </label>
          <label>Requests
            <select value={total} onChange={(e) => setTotal(Number(e.target.value))} disabled={phase === 'running'}>
              {[6, 10, 15].map((v) => <option key={v} value={v}>{v}</option>)}
            </select>
          </label>
          <button onClick={prepare} disabled={setup === 'working' || phase === 'running'}>
            {setup === 'working' ? 'Preparing…' : '1. Prepare race'}
          </button>
          <button className="primary big" onClick={start} disabled={!readyToRace || phase === 'running' || phase === 'cooling'}>
            2. Start race
          </button>
        </div>
        {setup && setup !== 'working' && setup !== 'done' && <div className="alert">{setup}</div>}
        {missing && setup !== 'working' && <p className="muted">The race uses three copies of the thumbnail function (demo-a, demo-b, demo-c). Press "Prepare race" to create them.</p>}
        <div className={`race-banner ${phase}`}>{banner}</div>
      </div>
      <div className="race">
        {RACERS.map((r) => {
          const f = live?.[r.name];
          const s = stats[r.name] || { reqs: [], podSeconds: 0, zeroAfter: null };
          const colds = s.reqs.filter((q) => q.waited).length;
          const lastMs = s.reqs.at(-1)?.ms;
          return (
            <div key={r.name} className="race-card">
              <div className="race-title">{r.title}</div>
              <div className="muted small">{r.what}</div>
              <PodLights replicas={f?.replicas} max={3} />
              <dl className="race-facts">
                <dt>Idle time now</dt><dd>{f ? idleTimeText(f) : '–'}</dd>
                <dt>Requests</dt><dd>{s.reqs.length}</dd>
                <dt>Cold starts</dt><dd className={colds ? 'bad-text' : 'good-text'}>{colds}</dd>
                <dt>Last request</dt><dd>{lastMs ? sec(lastMs) : '–'}</dd>
                <dt>Machine time</dt><dd>{s.podSeconds} pod-seconds</dd>
                <dt>Back to 0 pods</dt>
                <dd>{r.policy === 'warm-pool' ? 'never' : s.zeroAfter !== null ? `${s.zeroAfter} s after the last request` : phase === 'cooling' ? 'waiting…' : '–'}</dd>
              </dl>
              <div className="dots" aria-label="requests: red = cold start, green = warm">
                {s.reqs.map((q, i) => <span key={i} className={q.waited ? 'dot cold' : 'dot warm'} title={sec(q.ms)} />)}
              </div>
            </div>
          );
        })}
      </div>
      <div className="explain">
        <p><strong>What to look for:</strong> B never has a cold start but keeps paying for its pod. A and C each start a pod
          once (the first request). After the last request, C removes its pod much sooner than A, because it learned that
          requests come every {gap} s. Policy C2 and longer experiments are in our results (O6).</p>
        <p className="muted small">The race functions (demo-a, demo-b, demo-c) stay registered; delete them in the <a href="#/">function list</a> after the demo if you like.</p>
      </div>
    </div>
  );
}

