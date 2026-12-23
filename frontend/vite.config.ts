import { fileURLToPath, URL } from "node:url";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig, loadEnv } from "vite";

// The console is served same-origin with the API in production. In development the Vite
// server proxies API paths so the session cookie (__Host-, Secure, SameSite=Strict) stays
// first-party. Demo mode is a separate build mode and is never selected at runtime.
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), "USAGEGATE_");
  const target = env.USAGEGATE_API_ORIGIN ?? "http://127.0.0.1:8491";
  const proxied = ["/v1", "/healthz", "/readyz"];
  return {
    plugins: [react(), tailwindcss()],
    resolve: { alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) } },
    define: { __DEMO__: JSON.stringify(mode === "demo") },
    server: {
      port: 5173,
      proxy: Object.fromEntries(
        proxied.map((p) => [p, { target, changeOrigin: false, ws: false }]),
      ),
    },
    preview: { port: 4173 },
    build: {
      target: "es2022",
      sourcemap: true,
      chunkSizeWarningLimit: 1200,
      rollupOptions: {
        output: {
          manualChunks(id: string) {
            if (id.includes("node_modules/echarts") || id.includes("node_modules/zrender")) return "charts";
            if (id.includes("node_modules/react") || id.includes("node_modules/scheduler")) return "react";
            return undefined;
          },
        },
      },
    },
    test: {
      environment: "jsdom",
      globals: true,
      setupFiles: ["./src/test/setup.ts"],
      include: ["src/**/*.test.{ts,tsx}"],
      css: false,
    },
  };
});
