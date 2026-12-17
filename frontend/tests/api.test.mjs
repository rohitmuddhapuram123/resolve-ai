/* global AbortController, Response, URL */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createClient, optional, Unauthorized, Unavailable, InvalidRequest } from '../src/api/client.ts'

// Synthetic OpenAPI fixtures and injected transport only. No live session or network.
const uid = n => '10000000-0000-4000-8000-' + String(n).padStart(12, '0')
const id = uid(1)
const other = uid(2)
const customer = { role: 'customer', customerId: id }
const admin = { role: 'admin' }
const stamp = '2026-12-17T10:30:00.123456Z'
const row = {
  id, customer_id: id, order_id: null, payment_id: null, issue_type: 'payment_mismatch',
  status: 'awaiting_verification', priority: null, assigned_agent: null,
  band_room_id: null, resolution_summary: null, created_at: null, resolved_at: null,
}
const promise = { id, case_id: id, promised_action: 'verify_refund_settlement', responsible_party: 'Sentinel',
  due_at: stamp, next_check_at: stamp, reminder_count: null, status: null }
const timeline = { id, case_id: id, agent_name: 'Sentinel', event_type: 'check',
  decision_summary: null, created_at: null, band_message_id: null }
const order = { id, customer_id: id, product_name: 'Test item', amount: '9007199254740993.00',
  currency: null, status: 'processing', created_at: null }
const notification = { id, case_id: id, message: 'Test only', channel: null, status: null,
  sent_at: null, created_at: null }
const stats = { total_cases: 4, cases_by_status: { escalated: 2, investigating: 2 }, verified_resolutions: 0 }
const api = (request, session = customer, signal = new AbortController().signal) =>
  createClient('http://localhost:8000/api', { ...session, request }, signal)
const reply = (value, session) => api(async () => Response.json(value), session)
const scoped = value => api(async url => Response.json(new URL(url).pathname === '/api/cases' ? [row] : value))
const failure = status => Response.json({ error: { code: 'test', message: 'PRIVATE_FIXTURE' } }, { status })

test('single API prefix, abort forwarding, safe case projection and null fields', async () => {
  const ctrl = new AbortController()
  const client = api(async (url, init) => {
    assert.equal(url, 'http://localhost:8000/api/cases?limit=100&offset=0')
    assert.equal(init.method, 'GET')
    assert.equal(init.signal, ctrl.signal)
    assert.equal(init.redirect, 'error')
    return Response.json([{ ...row, private: 'omit' }])
  }, customer, ctrl.signal)
  const [value] = await client.cases()
  assert.equal(value.priority, null)
  assert.equal(value.order_id, null)
  assert.equal(value.assigned_agent, null)
  assert.equal('private' in value, false)
  assert.equal('band_room_id' in value, false)
  ctrl.abort()
  await assert.rejects(client.orders(), { name: 'AbortError' })
})

test('case detail preserves all eight exact statuses and rejects unknown or missing values', async () => {
  for (const status of ['detected', 'investigating', 'action_executed', 'awaiting_verification',
    'resolved', 'escalated', 'failed', 'awaiting_approval']) {
    assert.equal((await reply({ ...row, status }).detail(id)).status, status)
  }
  for (const bad of [{ status: 'pending' }, { priority: 1 }, { payment_id: undefined },
    { created_at: '2026-02-30T10:00:00Z' }, { assigned_agent: false }, { id: other }]) {
    await assert.rejects(reply({ ...row, ...bad }).detail(id), Unavailable)
  }
  await assert.rejects(reply({}).cases(), Unavailable)
})

test('one authorized case snapshot and paginated collection grouped by case', async () => {
  const calls = []
  const client = api(async url => {
    const { pathname, search } = new URL(url)
    calls.push(pathname + search)
    if (pathname === '/api/cases') return Response.json([row, { ...row, id: other }])
    assert.equal(pathname, '/api/commitments')
    return Response.json(search.endsWith('offset=0')
      ? Array.from({ length: 100 }, (_, n) => ({ ...promise, id: uid(n) }))
      : [{ ...promise, id: uid(101), case_id: other, status: 'pending', reminder_count: 0 }])
  })
  const [, groups] = await Promise.all([client.cases(), client.commitments()])
  assert.equal(groups.get(id).length, 100)
  assert.equal(groups.get(id)[0].status, null)
  assert.equal(groups.get(id)[0].reminder_count, null)
  assert.equal(groups.get(other)[0].reminder_count, 0)
  assert.deepEqual(calls, ['/api/cases?limit=100&offset=0', '/api/commitments?limit=100&offset=0',
    '/api/commitments?limit=100&offset=100'])
})

test('reject mixed customers, unrelated cases and timeline cross-links', async () => {
  await assert.rejects(reply([row, { ...row, id: other, customer_id: other }]).cases(), Unauthorized)
  await assert.rejects(reply([{ ...order, customer_id: other }]).orders(), Unauthorized)
  await assert.rejects(scoped([{ ...promise, case_id: other }]).commitments(), Unauthorized)
  await assert.rejects(scoped([{ ...notification, case_id: other }]).notifications(), Unauthorized)
  await assert.rejects(reply([{ ...timeline, case_id: other }], admin).timeline(id), Unavailable)
})

test('role gates block requests before transport, unsupported activity has no client method', async () => {
  const fail = async () => assert.fail('unexpected request')
  await assert.rejects(api(fail).timeline(id), Unauthorized)
  await assert.rejects(api(fail).stats(), Unauthorized)
  await assert.rejects(api(fail, admin).orders(), Unauthorized)
  await assert.rejects(api(fail, admin).notifications(), Unauthorized)
  assert.equal('activity' in api(fail, admin), false)
})

test('orders preserve exact decimals, optional currency and absent fulfillment data', async () => {
  const [first, second] = await api(async url => {
    assert.equal(new URL(url).pathname, '/api/customers/' + id + '/orders')
    return Response.json([order, { ...order, id: other, amount: '1299.00', currency: 'INR', created_at: stamp }])
  }).orders()
  assert.equal(first.total, order.amount)
  assert.equal(first.placed, null)
  assert.equal(first.refundStatus, null)
  assert.equal(second.total, 'INR 1299.00')
  assert.equal(second.placed.dateTime, stamp)
  for (const amount of [1299, '1e3', null, 'not money']) {
    await assert.rejects(reply([{ ...order, amount }]).orders(), Unavailable)
  }
})

test('notifications preserve missing times and never expose extra fields', async () => {
  const result = await scoped([{ ...notification, internal: 'hidden' },
    { ...notification, id: other, created_at: stamp }]).notifications()
  assert.deepEqual(result[0], { key: id, message: notification.message, published: null })
  assert.equal(result[1].published.dateTime, stamp)
  await assert.rejects(scoped([{ ...notification, channel: 4 }]).notifications(), Unavailable)
})

test('admin timeline handles nullable summaries and dates', async () => {
  const [item] = await reply([timeline], admin).timeline(id)
  assert.equal(item.decision_summary, null)
  assert.equal(item.created_at, null)
  await assert.rejects(reply([{ ...timeline, created_at: 'not-a-date' }], admin).timeline(id), Unavailable)
})

test('dashboard uses documented counts and distinguishes missing from zero', async () => {
  assert.deepEqual(await reply(stats, admin).stats(), { total: 4, escalated: 2, verified: 0 })
  assert.equal((await reply({ ...stats, cases_by_status: {} }, admin).stats()).escalated, null)
  for (const bad of [{ total_cases: '4' }, { cases_by_status: { active: 1 } }, { verified_resolutions: -1 }]) {
    await assert.rejects(reply({ ...stats, ...bad }, admin).stats(), Unavailable)
  }
})

test('documented error envelopes never leak messages or hide authorization', async () => {
  for (const status of [401, 403, 404, 422, 503, 500]) {
    const client = api(async () => failure(status))
    const expected = status === 422 ? InvalidRequest : status === 500 ? Error :
      [401, 403].includes(status) ? Unauthorized : Unavailable
    await assert.rejects(client.cases(), e => e instanceof expected && !String(e).includes('PRIVATE_FIXTURE'))
    if ([404, 503].includes(status)) assert.equal(await optional(client.orders()), undefined)
    else await assert.rejects(optional(client.orders()), expected)
  }
  await assert.rejects(optional(api(async () => new Response('oops', { status: 503 })).orders()), Unavailable)
  await assert.rejects(api(async () => new Response(null, { status: 401 })).cases(), Unauthorized)
})

test('reject malformed commitments, duplicate pages and failed later pages', async () => {
  for (const bad of [{ reminder_count: -1 }, { status: 3 }, { due_at: null }]) {
    await assert.rejects(scoped([{ ...promise, ...bad }]).commitments(), Unavailable)
  }
  const page = Array.from({ length: 100 }, (_, n) => ({ ...row, id: uid(n) }))
  await assert.rejects(reply(page).cases(), Unavailable)
  await assert.rejects(reply([...page, { ...row, id: uid(101) }]).cases(), Unavailable)
  await assert.rejects(api(async url => url.endsWith('offset=0') ? Response.json(page) : failure(403)).cases(), Unauthorized)
})

test('full page at the maximum offset cannot silently truncate the list', async () => {
  let last
  const client = api(async url => {
    last = Number(new URL(url).searchParams.get('offset'))
    return Response.json(Array.from({ length: 100 }, (_, n) => ({ ...row, id: uid(last + n) })))
  })
  await assert.rejects(client.cases(), Unavailable)
  assert.equal(last, 10000)
})
