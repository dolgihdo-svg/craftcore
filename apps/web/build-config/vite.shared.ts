import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import tsconfig from '../tsconfig.base.json';

// A string bypasses Vite's implicit nearest-tsconfig lookup. In particular,
// public transpilation must never read the legacy private tsconfig.json.
const tsconfigRaw = JSON.stringify({ compilerOptions: tsconfig.compilerOptions });

const apiTarget = process.env.VITE_API_TARGET ?? 'http://127.0.0.1:8000';
const wsTarget = apiTarget.replace(/^http/, 'ws');
const disableHmr = ['1', 'true', 'yes'].includes((process.env.VITE_DISABLE_HMR ?? '').toLowerCase());
const attachmentProxyTimeoutMs = 300000;

function attachmentProxy() {
  return {
    target: apiTarget,
    timeout: attachmentProxyTimeoutMs,
    proxyTimeout: attachmentProxyTimeoutMs,
    configure(proxy) {
      proxy.on('proxyReq', (_proxyReq, req) => {
        console.info(
          `[attachment-proxy] request started request_id=${req.headers['x-adc-request-id'] ?? ''} content_length=${req.headers['content-length'] ?? ''}`,
        );
      });
      proxy.on('proxyRes', (proxyRes, req) => {
        console.info(
          `[attachment-proxy] response received request_id=${req.headers['x-adc-request-id'] ?? ''} status=${proxyRes.statusCode ?? ''}`,
        );
      });
      proxy.on('error', (error, req) => {
        console.error(
          `[attachment-proxy] request failed request_id=${req.headers['x-adc-request-id'] ?? ''} code=${'code' in error ? error.code : ''} message=${error.message}`,
        );
      });
    },
  };
}

// Shared transport and minification settings; no edition imports.
export const sharedConfig = defineConfig({
  plugins: [react()],
  esbuild: { tsconfigRaw },
  optimizeDeps: { esbuildOptions: { tsconfigRaw } },
  build: {
    // esbuild (Vite's default minifier) drops a variable declaration when
    // minifying a specific TypeScript const-enum-as-IIFE pattern that
    // @xterm/xterm's requestMode() compiles to, causing a
    // "ReferenceError: <var> is not defined" at runtime whenever a Runtime
    // agent (e.g. Mimo) sends a DECRQM terminal-mode query. Terser does not
    // have this bug. This is a general production-build hardening change,
    // not specific to xterm.js or any one dependency.
    minify: 'terser',
  },
  server: {
    port: 5173,
    hmr: disableHmr ? false : undefined,
    proxy: {
      '/api/attachments': attachmentProxy(),
      '/api': apiTarget,
      '/ws': {
        target: wsTarget,
        ws: true,
      },
    },
  },
  preview: {
    port: 5173,
    proxy: {
      '/api/attachments': attachmentProxy(),
      '/api': apiTarget,
      '/ws': {
        target: wsTarget,
        ws: true,
      },
    },
  },
});
