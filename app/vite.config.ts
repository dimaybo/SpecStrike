import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// `npm run dev` proxies the API to `atg serve` (port 8765); open the URL it prints, with #token=... from atg serve.
export default defineConfig({
  plugins: [react()],
  base: "./",
  build: { outDir: "../orchestrator/atg/web", emptyOutDir: true },
  server: { proxy: { "/api": "http://127.0.0.1:8765" } },
});
