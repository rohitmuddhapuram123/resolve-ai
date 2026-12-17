import type { Session } from './types'

export type AuthState =
  | { kind: 'checking' | 'signed-out' | 'expired' | 'forbidden' | 'unavailable' | 'signing-out' | 'logout-error' }
  | { kind: 'ready'; session: Session }

type Credentials = { access_token: string } | null
export type Auth = {
  onAuthStateChange(callback: (event: string, session: Credentials) => void): {
    data: { subscription: { unsubscribe(): void } }
  }
  signOut(options: { scope: 'local' }): Promise<{ error: unknown }>
}

function identity(data: unknown, request: typeof fetch): Session {
  if (data && typeof data === 'object' && 'role' in data && 'customer_id' in data) {
    if (data.role === 'admin' && data.customer_id === null) return { role: 'admin', request }
    if (data.role === 'customer' && typeof data.customer_id === 'string' &&
        /^[a-f\d]{8}(?:-[a-f\d]{4}){3}-[a-f\d]{12}$/i.test(data.customer_id) &&
        !/^0{8}(-0{4}){3}-0{12}$/.test(data.customer_id)) {
      return { role: 'customer', customerId: data.customer_id, request }
    }
  }
  throw new Error('Invalid identity')
}

// Each auth event replaces the entire request capability, including in-flight polling.
export function observeAuth(auth: Auth, base: string, publish: (state: AuthState) => void, transport = fetch) {
  const root = base.replace(/\/$/, '').replace(/\/api$/, '') + '/api/'
  let active: AbortController | undefined
  let stopped = false
  let signingOut = false

  function clear(state: AuthState) {
    active?.abort()
    active = undefined
    if (!stopped) publish(state)
  }

  async function verify(token: string) {
    clear({ kind: 'checking' })
    const controller = new AbortController()
    active = controller
    const { signal } = controller
    const request: typeof fetch = async (url, options) => {
      signal.throwIfAborted()
      if (typeof url !== 'string' || !new URL(url).href.startsWith(root) ||
          (options?.method ?? 'GET') !== 'GET') throw new Error('Invalid API destination')
      const response = await transport(url, {
        method: 'GET', cache: 'no-store', redirect: 'error', credentials: 'omit',
        signal: options?.signal ? AbortSignal.any([signal, options.signal]) : signal,
        headers: { Accept: 'application/json', Authorization: 'Bearer ' + token },
      })
      signal.throwIfAborted()
      if (response.status === 401 || response.status === 403) {
        clear({ kind: response.status === 401 ? 'expired' : 'forbidden' })
      }
      return response
    }
    try {
      const response = await request(root + 'me', { signal: AbortSignal.timeout(12000) })
      if (response.status !== 200) throw new Error('Identity unavailable')
      const session = identity(await response.json(), request)
      if (!signal.aborted) publish({ kind: 'ready', session })
    } catch {
      if (!signal.aborted) clear({ kind: 'unavailable' })
    }
  }

  // Supabase emits INITIAL_SESSION after restoration and TOKEN_REFRESHED on renewal.
  const { data } = auth.onAuthStateChange((_event, session) => {
    if (stopped || signingOut) return
    if (!session?.access_token) clear({ kind: 'signed-out' })
    else void verify(session.access_token)
  })

  return {
    dispose() {
      stopped = true
      active?.abort()
      data.subscription.unsubscribe()
    },
    async logout() {
      signingOut = true
      clear({ kind: 'signing-out' })
      try {
        const { error } = await auth.signOut({ scope: 'local' })
        if (error) throw error
        signingOut = false
        clear({ kind: 'signed-out' })
      } catch {
        // Keep access blocked even if the provider cannot revoke this session.
        clear({ kind: 'logout-error' })
      }
    },
  }
}
