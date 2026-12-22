import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import legacy from "@vitejs/plugin-legacy";

export default defineConfig({
  plugins: [
    react(),
    legacy({
      targets: ["ios >= 12", "safari >= 12", "defaults"],
    }),
  ],
  base: "./",
  server: {
    port: 3000,
    proxy: {
      "/api": {
        target: "http://localhost:8000",
        // The backend refuses changes from a page of another address (app/same_origin.py),
        // so it has to see the one the browser asked for.
        changeOrigin: false,
      },
    },
  },
  build: {
    outDir: "build",
  },
});
