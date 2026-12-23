import { defineConfig, type Plugin } from 'vite';
import react from '@vitejs/plugin-react';

import { readFileSync, existsSync } from 'fs';
import { join } from 'path';
import { createRequire } from 'module';
const require = createRequire(import.meta.url);

// Auto-generate missing/expired self-signed certs (certs/localhost.crt +
// certs/localhost.key) so the HTTPS dev server starts even after a fresh
// clone or a deleted certs folder. Zero-dependency — no openssl needed.
const certFile = join(process.cwd(), '..', 'certs', 'localhost.crt');
const keyFile = join(process.cwd(), '..', 'certs', 'localhost.key');
if (!existsSync(certFile) || !existsSync(keyFile)) {
  const certGen = require('../certs/generate-certs.cjs');
  certGen.ensureCerts(certFile, keyFile);
}

// Detect backend protocol using a signal file created by start.bat --http
// This is reliable because file system operations work across process boundaries
// (unlike environment variables which don't propagate through `start` cmd)
const httpSignalFile = join(process.cwd(), '..', '.http-mode');
const backendProtocol = existsSync(httpSignalFile) ? 'http' : 'https';
const backendTarget = `${backendProtocol}://localhost:3001`;

// Legal documents bundled with every build (browser, Android app, Electron) so
// the About dialog can show the license and third-party notices everywhere.
const repoRoot = join(process.cwd(), '..');
const legalFileNames = ['LICENSE', 'NOTICE', 'THIRD_PARTY_NOTICES.md'];

function legalDocsPlugin(): Plugin {
  return {
    name: 'kasalix-legal-docs',
    configureServer(server) {
      server.middlewares.use((req, res, next) => {
        const match = req.url?.match(/^\/legal\/(LICENSE|NOTICE|THIRD_PARTY_NOTICES\.md)(?:\?.*)?$/);
        const name = match?.[1];
        if (!name) return next();
        const file = join(repoRoot, name);
        if (!existsSync(file)) return next();
        res.setHeader('Content-Type', 'text/plain; charset=utf-8');
        res.end(readFileSync(file));
      });
    },
    generateBundle() {
      for (const name of legalFileNames) {
        this.emitFile({ type: 'asset', fileName: `legal/${name}`, source: readFileSync(join(repoRoot, name)) });
      }
    },
  };
}

export default defineConfig({
  plugins: [react(), legalDocsPlugin()],
  server: {
    host: '0.0.0.0',      // listen on all network interfaces
    port: 5173,
    strictPort: true,     // fail if 5173 is taken, so you know
    https: {
      cert: readFileSync('../certs/localhost.crt'),
      key: readFileSync('../certs/localhost.key'),
    },
    proxy: {
      '/api': {
        target: backendTarget,
        changeOrigin: true,
        secure: false,    // allow self-signed certs locally
      },
      '/download': {
        target: backendTarget,
        changeOrigin: true,
        secure: false,
      },
    },
  },
});
