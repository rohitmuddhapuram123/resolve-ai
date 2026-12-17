import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { defineConfig, loadEnv } from 'vite'

function publicApiUrl(value: string | undefined, development: boolean) {
  if (!value?.trim()) return ''
  const url = URL.parse(value.trim())
  const local = url && ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname)
  if (
    !url || url.username || url.password || url.search || url.hash ||
    !/^\/(api\/?)?$/.test(url.pathname) ||
    (url.protocol !== 'https:' && !(development && local && url.protocol === 'http:'))
  ) {
    throw new Error('VITE_API_URL must be a public HTTPS FastAPI origin with optional /api')
  }
  return url.origin + url.pathname
}

export default defineConfig(({ mode, command, isPreview }) => {
  const { VITE_API_URL } = loadEnv(mode, '.', 'VITE_API_URL')
  return {
    plugins: [react(), tailwindcss()],
    // Expose only the validated public URL, even when other VITE_* variables exist.
    envPrefix: [],
    define: {
      'import.meta.env.VITE_API_URL': JSON.stringify(
        publicApiUrl(VITE_API_URL, command === 'serve' && !isPreview),
      ),
    },
  }
})
