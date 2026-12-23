import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import { readFileSync, existsSync } from 'fs';
import { join } from 'path';
import { createRequire } from 'module';
var require = createRequire(import.meta.url);
// Auto-generate missing/expired self-signed certs (certs/localhost.crt +
// certs/localhost.key) so the HTTPS dev server starts even after a fresh
// clone or a deleted certs folder. Zero-dependency — no openssl needed.
var certFile = join(process.cwd(), '..', 'certs', 'localhost.crt');
var keyFile = join(process.cwd(), '..', 'certs', 'localhost.key');
if (!existsSync(certFile) || !existsSync(keyFile)) {
    var certGen = require('../certs/generate-certs.cjs');
    certGen.ensureCerts(certFile, keyFile);
}
// Detect backend protocol using a signal file created by start.bat --http
// This is reliable because file system operations work across process boundaries
// (unlike environment variables which don't propagate through `start` cmd)
var httpSignalFile = join(process.cwd(), '..', '.http-mode');
var backendProtocol = existsSync(httpSignalFile) ? 'http' : 'https';
var backendTarget = "".concat(backendProtocol, "://localhost:3001");
// Legal documents bundled with every build (browser, Android app, Electron) so
// the About dialog can show the license and third-party notices everywhere.
var repoRoot = join(process.cwd(), '..');
var legalFileNames = ['LICENSE', 'NOTICE', 'THIRD_PARTY_NOTICES.md'];
function legalDocsPlugin() {
    return {
        name: 'kasalix-legal-docs',
        configureServer: function (server) {
            server.middlewares.use(function (req, res, next) {
                var _a;
                var match = (_a = req.url) === null || _a === void 0 ? void 0 : _a.match(/^\/legal\/(LICENSE|NOTICE|THIRD_PARTY_NOTICES\.md)(?:\?.*)?$/);
                var name = match === null || match === void 0 ? void 0 : match[1];
                if (!name)
                    return next();
                var file = join(repoRoot, name);
                if (!existsSync(file))
                    return next();
                res.setHeader('Content-Type', 'text/plain; charset=utf-8');
                res.end(readFileSync(file));
            });
        },
        generateBundle: function () {
            for (var _i = 0, legalFileNames_1 = legalFileNames; _i < legalFileNames_1.length; _i++) {
                var name_1 = legalFileNames_1[_i];
                this.emitFile({ type: 'asset', fileName: "legal/".concat(name_1), source: readFileSync(join(repoRoot, name_1)) });
            }
        },
    };
}
export default defineConfig({
    plugins: [react(), legalDocsPlugin()],
    server: {
        host: '0.0.0.0', // listen on all network interfaces
        port: 5173,
        strictPort: true, // fail if 5173 is taken, so you know
        https: {
            cert: readFileSync('../certs/localhost.crt'),
            key: readFileSync('../certs/localhost.key'),
        },
        proxy: {
            '/api': {
                target: backendTarget,
                changeOrigin: true,
                secure: false, // allow self-signed certs locally
            },
            '/download': {
                target: backendTarget,
                changeOrigin: true,
                secure: false,
            },
        },
    },
});
