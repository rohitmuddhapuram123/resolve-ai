import { createContext, useContext, useEffect, useState } from 'react'
import { createClient, Unauthorized, Unavailable } from './client'
import type { Auth } from './auth'
import type { Session } from './types'

// The authenticated app shell must replace the session object on identity changes.
export const AuthProvider = createContext<(Auth & {
  signInWithPassword(credentials: { email: string; password: string }): Promise<{ error: unknown }>
}) | null>(null)
export const ApiSession = createContext<Session | null>(null)
export type Client = ReturnType<typeof createClient>
type Result<T> = { kind: 'ready'; data: T } |
  { kind: 'unauthorized' | 'loading' | 'integration-pending' | 'error' | 'unavailable' }

export function usePolling<T>(role: Session['role'], load: (client: Client) => Promise<T>): Result<T> {
  const session = useContext(ApiSession)
  const base = import.meta.env.VITE_API_URL
  const [snapshot, setSnapshot] = useState<{ session: Session; load: typeof load; result: Result<T> }>()
  useEffect(() => {
    if (!base || !session || session.role !== role) return
    let stopped = false
    let next: number
    let controller: AbortController
    async function refresh(auth: Session) {
      controller = new AbortController()
      const timer = window.setTimeout(() => controller.abort(), 12000)
      try {
        const data = await load(createClient(base, auth, controller.signal))
        controller.signal.throwIfAborted()
        if (!stopped) setSnapshot({ session: auth, load, result: { kind: 'ready', data } })
      } catch (error) {
        if (stopped) return
        const kind = error instanceof Unauthorized ? 'unauthorized' : error instanceof Unavailable ? 'unavailable' : 'error'
        setSnapshot({ session: auth, load, result: { kind } })
        if (kind === 'unauthorized') return
      } finally {
        window.clearTimeout(timer)
        controller.abort()
      }
      if (!stopped) next = window.setTimeout(() => refresh(auth), 4000)
    }
    void refresh(session)
    return () => {
      stopped = true
      controller.abort()
      window.clearTimeout(next)
    }
  }, [base, session, role, load])
  if (!session || !base) return { kind: 'integration-pending' }
  if (session.role !== role) return { kind: 'unauthorized' }
  return snapshot?.session === session && snapshot.load === load ? snapshot.result : { kind: 'loading' }
}
