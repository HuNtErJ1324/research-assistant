import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

declare const process: { env: Record<string, string | undefined> };

// The server `npm run dev` proxies API calls to: `research-assist up` / `serve` on its default port, or
// RA_BACKEND_URL (e.g. RA_BACKEND_URL=http://127.0.0.1:9000 npm run dev).
const backend = process.env.RA_BACKEND_URL || "http://127.0.0.1:8484";

export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      "/api": { target: backend, changeOrigin: false },
      "/feed": { target: backend, changeOrigin: false },
      "/auth": { target: backend, changeOrigin: false },
    },
  },
  build: {
    outDir: "dist",
    emptyOutDir: true,
  },
});
