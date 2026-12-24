import { defineConfig, type ProxyOptions } from 'vite';
import react from '@vitejs/plugin-react';

// swarmd accepts browser requests only from its own address, so the dev server forwards them as its own:
// `swarm ui --url http://127.0.0.1:5180` signs this page in.
const swarmd: ProxyOptions = {
  target: process.env.SWARM_API_URL ?? 'http://127.0.0.1:8700',
  changeOrigin: true,
  configure: (proxy) => proxy.on('proxyReq', (req) => req.removeHeader('origin')),
};

export default defineConfig({
  plugins: [react()],
  server: { host: '127.0.0.1', port: 5180, proxy: { '/jobs': swarmd, '/world': swarmd, '/chats': swarmd, '/experiments': swarmd, '/sources': swarmd, '/local-models': swarmd, '/tasks': swarmd, '/ui/': swarmd, '/healthz': swarmd } },
  build: { chunkSizeWarningLimit: 1500 },
});
