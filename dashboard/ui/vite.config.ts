import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// `dashboard dev --port` sets it, `npm run dev` alone keeps the Flask default
const api = process.env.DASHBOARD_API_URL ?? 'http://localhost:5000'

// https://vitejs.dev/config/
export default defineConfig({
  plugins: [react()],
  resolve: {
    // @milabench/bujang is a file: link with its own node_modules: use our copies of its peers
    dedupe: ['react', 'react-dom', 'react-router-dom', '@chakra-ui/react', '@emotion/react',
             '@tanstack/react-query', '@monaco-editor/react', 'react-icons', 'axios'],
  },
  server: {
    port: 5173,
    host: "0.0.0.0",
    proxy: {
      '^/api/pivot/table': {
        target: api,
        changeOrigin: true,
        secure: false,
        rewrite: (path) => path.replace(/^\/api\/pivot\/table/, '/api/pivot'),
      },
      '^/api/.*': {
        target: api,
        changeOrigin: true,
        secure: false,
      },
      '^/html/.*': {
        target: api,
        changeOrigin: true,
        secure: false,
      },
      '^/socket.io/.*': {
        target: api,
        changeOrigin: true,
        secure: false,
        ws: true,
      },
    },
  },
})
