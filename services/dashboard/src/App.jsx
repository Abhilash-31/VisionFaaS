import { useEffect, useState } from 'react';
import { api } from './api.js';
import { useRoute } from './hooks.js';
import AlertBanner from './pages/AlertBanner.jsx';
import Demo from './pages/Demo.jsx';
import FunctionDetail from './pages/FunctionDetail.jsx';
import FunctionForm from './pages/FunctionForm.jsx';
import FunctionList from './pages/FunctionList.jsx';
import UploadTest from './pages/UploadTest.jsx';

export default function App() {
  const route = useRoute();
  const [links, setLinks] = useState(null);
  useEffect(() => { api.links().then(setLinks).catch(() => {}); }, []);
  const [page, name, sub] = route;
  let content;
  if (page === 'new') content = <FunctionForm />;
  else if (page === 'fn' && name && sub === 'edit') content = <FunctionForm name={name} />;
  else if (page === 'fn' && name) content = <FunctionDetail name={name} />;
  else if (page === 'upload') content = <UploadTest initial={name} />;
  else if (page === 'demo') content = <Demo section={name} />;
  else content = <FunctionList />;

  const tab = (href, label, active) => (
    <a href={href} className={active ? 'tab active' : 'tab'}>{label}</a>
  );
  return (
    <div className="shell">
      <header className="topbar">
        <a href="#/" className="brand">Vision<span>FaaS</span></a>
        <nav>
          {tab('#/', 'Functions', !page || page === 'fn')}
          {tab('#/new', 'New function', page === 'new')}
          {tab('#/upload', 'Upload & test', page === 'upload')}
          {tab('#/demo', 'Live demo', page === 'demo')}
        </nav>
        {links && (
          <nav className="ext">
            <a className="tab" href={links.grafana} target="_blank" rel="noreferrer">Grafana ↗</a>
            <a className="tab" href={links.prometheus} target="_blank" rel="noreferrer">Prometheus ↗</a>
            <a className="tab" href={links.alertmanager} target="_blank" rel="noreferrer">Alerts ↗</a>
          </nav>
        )}
      </header>
      <AlertBanner links={links} />
      <main>{content}</main>
    </div>
  );
}
