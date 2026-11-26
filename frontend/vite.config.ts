import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
export default defineConfig({
  plugins: [vue()], base: '/travel/',
  server: { port: 5173, strictPort: true, proxy: { '/travel/api': { target: 'http://127.0.0.1:8130', rewrite: p => p.replace(/^\/travel/, '') } } }
})
