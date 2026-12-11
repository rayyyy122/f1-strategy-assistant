import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import { fileURLToPath } from 'node:url'

// 仓库根目录（.env 在那里，已被 gitignore）
const repoRoot = fileURLToPath(new URL('..', import.meta.url))

export default defineConfig(({ mode }) => {
  // 前端源码里不再有 API key：开发时由 dev server 代理注入，
  // 与线上的 Cloudflare Pages Function 是同一个思路。
  // 第三个参数传空字符串 = 加载全部变量（不只 VITE_ 前缀）
  const env = loadEnv(mode, repoRoot, '')
  const apiKey = env.FRONTEND_API_KEY

  return {
    plugins: [react(), tailwindcss()],
    server: {
      host: '0.0.0.0',
      port: 5173,
      allowedHosts: ['.loca.lt', '.trycloudflare.com', '.website'],
      proxy: {
        '/api': {
          target: 'http://localhost:8000',
          changeOrigin: true,
          headers: apiKey ? { 'X-API-Key': apiKey } : {},
        },
      },
    },
  }
})
