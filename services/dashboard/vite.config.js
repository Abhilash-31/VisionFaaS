import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';

// `npm run dev` proxies API calls to the API running in the kind cluster (localhost:18080).
export default defineConfig({
  plugins: [react()],
  server: { proxy: { '/api': 'http://localhost:18080' } },
  build: { outDir: 'dist', emptyOutDir: true },
});
