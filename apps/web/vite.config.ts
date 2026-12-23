import { defineConfig, mergeConfig } from 'vite';
import { fileURLToPath } from 'node:url';
import { sharedConfig } from './build-config/vite.shared';
import { publicNotices } from './build-config/public-notices';

// Direct Vite invocation is always public. Never infer edition from env or files.
export default mergeConfig(sharedConfig, defineConfig({
  resolve: { alias: { '@edition': fileURLToPath(new URL('./src/public/entry.tsx', import.meta.url)) } },
  plugins: [publicNotices()],
  build: { outDir: 'dist-public' },
}));
