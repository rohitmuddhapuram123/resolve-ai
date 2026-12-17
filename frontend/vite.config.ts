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
  const { VITE_API_URL, VITE_SUPABASE_URL, VITE_SUPABASE_PUBLISHABLE_KEY } = loadEnv(mode, '.', 'VITE_')
  const project = VITE_SUPABASE_URL?.trim() || ''
  const key = VITE_SUPABASE_PUBLISHABLE_KEY?.trim() || ''
  if (project && !/^https:\/\/[a-z0-9-]+\.supabase\.co\/?$/.test(project)) {
    throw new Error('VITE_SUPABASE_URL must be the public Supabase project origin')
  }
  if (key && !/^sb_publishable_[A-Za-z0-9_-]+$/.test(key)) {
    throw new Error('Only a Supabase publishable key is supported')
  }
  return {
    plugins: [react(), tailwindcss()],
    // Expose only validated public settings, even when other VITE_* variables exist.
    envPrefix: [],
    define: {
      'import.meta.env.VITE_SUPABASE_URL': JSON.stringify(project),
      'import.meta.env.VITE_SUPABASE_PUBLISHABLE_KEY': JSON.stringify(key),
      'import.meta.env.VITE_API_URL': JSON.stringify(
        publicApiUrl(VITE_API_URL, command === 'serve' && !isPreview),
      ),
    },
  }
})
