import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { fileURLToPath, URL } from 'node:url'

export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) },
  },
  server: {
    port: 5173,
    // 开发期把 /api 代理到 FastAPI，避免浏览器跨域（CORS）配置；
    // 生产构建后由 FastAPI 同源托管 dist，连代理都不需要。
    proxy: {
      '/api': {
        // 目标端口可用 VITE_API_TARGET 覆盖（联调/端口冲突时用），默认 8000
        target: process.env.VITE_API_TARGET || 'http://127.0.0.1:8000',
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/api/, ''),
      },
    },
  },
  build: {
    outDir: 'dist',
    chunkSizeWarningLimit: 1000, // Element Plus 体积大，放宽告警阈值
  },
})
