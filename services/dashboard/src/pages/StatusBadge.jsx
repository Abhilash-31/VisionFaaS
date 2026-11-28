export default function StatusBadge({ fn }) {
  const problems = fn.pods?.problems?.length;
  const cls = fn.status === 'failed' || problems ? 'bad' : fn.status === 'ready' ? 'good' : 'warn';
  const label = problems ? 'error in pod' : fn.status;
  return <span className={`badge ${cls}`} title={fn.statusMessage || ''}>{label}</span>;
}
