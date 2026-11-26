import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
export default defineConfig({
  plugins: [vue()], base: '/travel/',
  build: {rollupOptions: {output: {manualChunks(id) {
    if (id.includes('/node_modules/@vue-flow/')) return 'flow-vendor'
    if (/\/node_modules\/(?:@vue\/|vue\/|vue-router\/|pinia\/|vue-demi\/)/.test(id)) return 'vue-vendor'
  }}}},
  server: { port: 5173, strictPort: true, proxy: { '/travel/api': { target: 'http://127.0.0.1:8130', rewrite: p => p.replace(/^\/travel/, '') } } }
})
