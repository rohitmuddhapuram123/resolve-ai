import { createClient } from '@supabase/supabase-js'
import { AuthProvider } from './api/usePolling'
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { RouterProvider } from 'react-router/dom'
import { router } from './app/router'
import './styles.css'

const project = import.meta.env.VITE_SUPABASE_URL
const key = import.meta.env.VITE_SUPABASE_PUBLISHABLE_KEY
const auth = import.meta.env.VITE_API_URL && project && key
  ? createClient(project, key, {
      auth: { persistSession: true, autoRefreshToken: true, detectSessionInUrl: false },
    }).auth
  : null

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <AuthProvider.Provider value={auth}>
      <RouterProvider router={router} />
    </AuthProvider.Provider>
  </StrictMode>,
)
