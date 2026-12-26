import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwind from "@tailwindcss/vite";
import { VitePWA } from "vite-plugin-pwa";

export default defineConfig({
  resolve: {alias: {"@": fileURLToPath(new URL("./src", import.meta.url))}},
  plugins: [react(), tailwind(), VitePWA({
    registerType: "autoUpdate",
    manifest: {
      name: "CivicDesk", short_name: "CivicDesk", description: "Civic issue reporting and verification",
      start_url: "/", display: "standalone", theme_color: "#17152b", background_color: "#f7f7fb",
      icons: [{src: "/icon-192.png", sizes: "192x192", type: "image/png"},
              {src: "/icon-512.png", sizes: "512x512", type: "image/png", purpose: "any maskable"}],
    },
    workbox: {navigateFallbackDenylist: [/^\/api\//], globPatterns: ["**/*.{js,css,html,png}"]},
  })],
  server: {proxy: {"/api": {target: "http://127.0.0.1:8000", changeOrigin: false}}},
});
