import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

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
        target: 'http://localhost:5000',
        changeOrigin: true,
        secure: false,
        rewrite: (path) => path.replace(/^\/api\/pivot\/table/, '/api/pivot'),
      },
      '^/api/.*': {
        target: 'http://localhost:5000',
        changeOrigin: true,
        secure: false,
      },
      '^/html/.*': {
        target: 'http://localhost:5000',
        changeOrigin: true,
        secure: false,
      },
      '^/socket.io/.*': {
        target: 'http://localhost:5000',
        changeOrigin: true,
        secure: false,
        ws: true,
      },
    },
  },
})
