import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// While developing, the page runs on port 5173 and passes API calls on to `python main.py`.
const backend = process.env.OPSPILOT_BACKEND ?? "http://127.0.0.1:8100";

export default defineConfig({
  plugins: [react()],
  server: { proxy: { "/workflows": backend, "/health": backend } },
});
