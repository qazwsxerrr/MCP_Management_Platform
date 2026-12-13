import path from "node:path";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// Docker Compose 下统一经 Nginx (:8000) 转发；本地非 Docker 独立启动控制面时请设 VITE_BACKEND_TARGET=http://127.0.0.1:8005
const backendTarget = process.env.VITE_BACKEND_TARGET || "http://127.0.0.1:8000";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
    proxy: {
      "/api": {
        target: backendTarget,
        changeOrigin: true,
      },
      "/lg-api": {
        target: backendTarget,
        changeOrigin: true,
        rewrite: (p) => p.replace(/^\/lg-api/, ""),
      },
    },
  },
});
