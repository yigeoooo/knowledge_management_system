import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig({
  plugins: [vue()],
  server: {
    port: 5173,
    strictPort: true,
    proxy: {
      '/api': { target: 'http://127.0.0.1:5000', changeOrigin: true },
      '/onlyoffice/': {
        target: 'http://127.0.0.1:8088',
        ws: true,
        rewrite: path => path.replace(/^\/onlyoffice/, ''),
        configure(proxy) {
          proxy.on('proxyReq', (out, req) => {
            out.setHeader('X-Forwarded-Host', req.headers.host + '/onlyoffice')
            out.setHeader('X-Forwarded-Proto', 'http')
          })
          proxy.on('proxyReqWs', (out, req) => {
            out.setHeader('X-Forwarded-Host', req.headers.host + '/onlyoffice')
            out.setHeader('X-Forwarded-Proto', 'http')
          })
        },
      },
    },
  },
})
