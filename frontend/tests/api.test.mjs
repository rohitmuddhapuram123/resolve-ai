/* global AbortController, Response */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createClient, optional, Unauthorized, Unavailable } from '../src/api/client.ts'

// Local test doubles only. Never contact a network endpoint.
const id = '10000000-0000-4000-8000-000000000001'
const customer = { role: 'customer', customerId: id }
const row = { id, customer_id: id, assigned_agent: null, issue_type: 'delivery', order_id: null, status: 'pending', priority: 'medium' }
const api = (request, session = customer, signal = new AbortController().signal) =>
  createClient('http://localhost:8000/api', { ...session, request }, signal)

test('GET uses one API prefix, forwards abort, strips extra fields', async () => {
  const ctrl = new AbortController()
  const client = api(async (url, init) => {
    assert.equal(url, 'http://localhost:8000/api/cases')
    assert.equal(init.method, 'GET')
    assert.equal(init.signal, ctrl.signal)
    return Response.json([{ ...row, private: 'omit' }])
  }, customer, ctrl.signal)
  assert.deepEqual(await client.cases(), [row])
})

test('unauthorized, missing and server failures', async () => {
  for (const status of [401, 403, 404, 500]) {
    const client = api(async () => new Response(null, { status }))
    await assert.rejects(client.cases(), status === 500 ? /API request failed/ :
      status === 404 ? Unavailable : Unauthorized)
  }
})

test('reject mixed customers, malformed cases, mismatched promises and admin-only reads', async () => {
  const bad = api(async () => Response.json([{ ...row, customer_id: id.replace(/^1/, '2') }]))
  await assert.rejects(bad.cases(), Unauthorized)
  await assert.rejects(bad.commitments(id), Unavailable)
  await assert.rejects(bad.timeline(id), Unauthorized)
  await assert.rejects(api(async () => Response.json({})).cases(), Unavailable)
})

test('unconfirmed decoders never request data', async () => {
  const fail = async () => assert.fail()
  assert.equal(await api(fail).orders(), undefined)
  assert.equal(await api(fail).notifications(), undefined)
  assert.equal(await api(fail, { role: 'admin' }).stats(), undefined)
  assert.equal(await api(fail, { role: 'admin' }).activity(), undefined)
})

test('missing optional endpoint preserves primary case list, never masks authorization or bad data', async () => {
  for (const status of [404, 405, 501, 503, 401, 403, 200]) {
    const client = api(async url => url.endsWith('/cases')
      ? Response.json([row])
      : status === 200 ? Response.json([{ case_id: 'wrong' }]) : new Response(null, { status }))
    const load = Promise.all([client.cases(), optional(client.commitments(id))])
    if (status === 200) await assert.rejects(load, Unavailable)
    else if (status === 401 || status === 403) await assert.rejects(load, Unauthorized)
    else assert.deepEqual(await load, [[row], undefined])
  }
})
