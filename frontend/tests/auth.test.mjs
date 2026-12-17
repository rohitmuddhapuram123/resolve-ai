/* global Response, setImmediate */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { observeAuth } from '../src/api/auth.ts'

// Synthetic SDK events and injected transport only.
const root = 'https://api.example.test/api'
const customer = { role: 'customer', customer_id: 'acde0000-0000-4000-8000-000000000001' }
const admin = { role: 'admin', customer_id: null }
const tick = () => new Promise(resolve => setImmediate(resolve))

function mock(send, signOut = async () => ({ error: null })) {
  let emit, state
  const observer = observeAuth({
    onAuthStateChange(callback) {
      emit = callback
      return { data: { subscription: { unsubscribe() {} } } }
    }, signOut,
  }, root, s => { state = s }, send)
  return {
    ...observer,
    get state() { return state },
    async event(name, token) {
      emit(name, token ? { access_token: token } : null)
      await tick()
    },
  }
}

test('restoration and refresh use verified roles and replace bearer capabilities', async () => {
  const calls = []
  const auth = mock((url, options) => {
    calls.push([url, options.headers.Authorization])
    assert.equal(options.redirect, 'error')
    assert.equal(options.credentials, 'omit')
    return Response.json(calls.length === 1 ? customer : admin)
  })
  await auth.event('INITIAL_SESSION', 'synthetic-one')
  const first = auth.state.session
  assert.equal(first.customerId, customer.customer_id)
  await auth.event('TOKEN_REFRESHED', 'synthetic-two')
  assert.equal(auth.state.session.role, 'admin')
  await assert.rejects(first.request(root + '/cases'))
  await assert.rejects(auth.state.session.request('https://outside.example.test/api/me'))
  await auth.state.session.request(root + '/cases')
  assert.deepEqual(calls, [[root + '/me', 'Bearer synthetic-one'],
    [root + '/me', 'Bearer synthetic-two'], [root + '/cases', 'Bearer synthetic-two']])
  auth.dispose()
})

for (const [status, kind] of [[401, 'expired'], [403, 'forbidden'], [503, 'unavailable']]) {
  test('identity rejects ' + status, async () => {
    const auth = mock(() => new Response('private details', { status }))
    await auth.event('SIGNED_IN', 'synthetic')
    assert.deepEqual(auth.state, { kind })
  })
}

test('malformed and mismatched identities fail closed', async () => {
  for (const body of [{ ...admin, customer_id: customer.customer_id }, { role: 'customer' }, {}, null]) {
    const auth = mock(() => Response.json(body))
    await auth.event('SIGNED_IN', 'synthetic')
    assert.equal(auth.state.kind, 'unavailable')
  }
})

test('late identity cannot restore a signed-out session', async () => {
  let finish
  const auth = mock(() => new Promise(resolve => { finish = resolve }))
  await auth.event('SIGNED_IN', 'synthetic')
  await auth.event('SIGNED_OUT')
  finish(Response.json(admin))
  await tick()
  assert.equal(auth.state.kind, 'signed-out')
})

test('sign-out cancels polling immediately even if provider sign-out fails', async () => {
  let signal
  const auth = mock((url, init) => {
    signal = init.signal
    return Response.json(customer)
  }, async () => ({ error: new Error('synthetic') }))
  await auth.event('SIGNED_IN', 'synthetic')
  await auth.state.session.request(root + '/cases')
  const pending = auth.logout()
  assert.equal(signal.aborted, true)
  await pending
  await auth.event('TOKEN_REFRESHED', 'synthetic')
  assert.equal(auth.state.kind, 'logout-error')
})

test('protected request denial revokes existing session', async () => {
  const auth = mock(url => url.endsWith('/me') ? Response.json(customer) : new Response(null, { status: 403 }))
  await auth.event('INITIAL_SESSION')
  assert.equal(auth.state.kind, 'signed-out')
  await auth.event('SIGNED_IN', 'synthetic')
  await auth.state.session.request(root + '/cases')
  assert.equal(auth.state.kind, 'forbidden')
  await auth.logout()
  assert.equal(auth.state.kind, 'signed-out')
})

test('official SDK password, refresh and logout events with synthetic HTTP responses', async () => {
  const { createClient } = await import('@supabase/supabase-js')
  const requests = []
  const { auth } = createClient('https://synthetic.example.test', 'synthetic', {
    auth: { persistSession: false, autoRefreshToken: false, detectSessionInUrl: false },
    global: {
      fetch: async url => {
        requests.push(String(url))
        if (String(url).includes('/logout')) return new Response(null, { status: 204 })
        return Response.json({
          access_token: 'synthetic-' + requests.length, refresh_token: 'synthetic-refresh',
          token_type: 'bearer', expires_in: 3600, user: { id: customer.customer_id },
        })
      },
    },
  })
  const headers = []
  let current
  const observer = observeAuth(auth, root, state => { current = state }, (url, options) => {
    assert.equal(url, root + '/me')
    headers.push(options.headers.Authorization)
    return Response.json(customer)
  })
  try {
    await auth.getSession()
    await tick()
    const result = await auth.signInWithPassword({ email: 'synthetic@example.test', password: 'synthetic' })
    assert.equal(result.error, null)
    await tick()
    assert.equal(current.session.customerId, customer.customer_id)
    assert.equal((await auth.refreshSession()).error, null)
    await tick()
    assert.equal(headers.at(-1), 'Bearer synthetic-2')
    await observer.logout()
    assert.equal(current.kind, 'signed-out')
    assert.ok(requests.some(url => url.includes('/logout')))
  } finally {
    observer.dispose()
  }
})
