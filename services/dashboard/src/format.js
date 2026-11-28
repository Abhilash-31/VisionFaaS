export const POLICY_LABEL = {
  'scale-to-zero': 'A · Scale to zero',
  'warm-pool': 'B · Warm pool',
  adaptive: 'C · Adaptive keep-alive',
  'adaptive-pct': 'C2 · Adaptive, covers most gaps',
};

export function triggerText(t) {
  if (!t) return '';
  if (t.type === 'http') return 'HTTP';
  const filt = [t.prefix && `${t.prefix}*`, t.suffix && `*${t.suffix}`].filter(Boolean).join(' ');
  return `${t.bucket}${filt ? ` · ${filt}` : ''}`;
}

export function ago(tsSeconds) {
  const s = Math.max(0, Date.now() / 1000 - tsSeconds);
  if (s < 60) return `${Math.round(s)}s ago`;
  if (s < 3600) return `${Math.round(s / 60)}m ago`;
  return `${Math.round(s / 3600)}h ago`;
}

export const ms = (v) => (v === undefined || v === null ? '–' : v >= 1000 ? `${(v / 1000).toFixed(2)} s` : `${Math.round(v)} ms`);
