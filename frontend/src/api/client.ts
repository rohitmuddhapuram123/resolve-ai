import type { CaseRow, PromiseRow, Session, TimelineRow } from './types'

export class Unavailable extends Error {}
class MissingEndpoint extends Unavailable {}

// Omit only explicitly unsupported endpoints. Authorization and validation errors propagate.
export async function optional<T>(request: Promise<T>): Promise<T | undefined> {
  try {
    return await request
  } catch (error) {
    if (error instanceof MissingEndpoint) return undefined
    throw error
  }
}

export class Unauthorized extends Error {}

function check(condition: unknown): asserts condition {
  if (!condition) throw new Unavailable()
}

function uuid(value: unknown) {
  check(typeof value === 'string' && /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(value))
  return value
}

function text(value: unknown) {
  check(typeof value === 'string' && value.trim().length > 0)
  return value
}

function date(value: unknown) {
  const stamp = text(value)
  check(Number.isFinite(Date.parse(stamp)))
  return stamp
}

function record(value: unknown): Record<string, unknown> {
  check(value && typeof value === 'object' && !Array.isArray(value))
  return value as Record<string, unknown>
}

function list<T>(value: unknown, parse: (item: Record<string, unknown>) => T) {
  check(Array.isArray(value))
  return value.map(item => parse(record(item)))
}

export function createClient(base: string, session: Session, signal: AbortSignal) {
  const url = new URL(base)
  check(!url.username && !url.password && !url.search && !url.hash)
  check(url.protocol === 'https:' ||
    (url.protocol === 'http:' && ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname)))
  const root = url.href.replace(/\/$/, '').replace(/\/api$/, '') + '/api'
  async function get(path: string): Promise<unknown> {
    const response = await session.request(root + path, {
      method: 'GET', signal, redirect: 'error', cache: 'no-store', headers: { Accept: 'application/json' },
    })
    if ([401, 403].includes(response.status)) throw new Unauthorized()
    if ([404, 405, 501, 503].includes(response.status)) throw new MissingEndpoint()
    if (!response.ok) throw new Error('API request failed')
    return response.json()
  }
  function parseCase(row: Record<string, unknown>): CaseRow {
    const customer = uuid(row.customer_id)
    if (session.role === 'customer' && customer !== session.customerId) throw new Unauthorized()
    return {
      id: uuid(row.id), customer_id: customer, issue_type: text(row.issue_type),
      order_id: row.order_id === null ? null : uuid(row.order_id),
      assigned_agent: row.assigned_agent === null ? null : text(row.assigned_agent),
      status: text(row.status), priority: text(row.priority),
    }
  }
  return {
    async cases() { return list(await get('/cases'), parseCase) },
    async detail(id: string) {
      const item = parseCase(record(await get('/cases/' + uuid(id))))
      check(item.id === id)
      return item
    },
    async commitments(id: string) {
      return list(await get('/cases/' + uuid(id) + '/commitments'), (row): PromiseRow => {
        check(row.case_id === id)
        const count = row.reminder_count
        check(typeof count === 'number' && Number.isInteger(count) && count >= 0)
        return {
          id: uuid(row.id), case_id: id, promised_action: text(row.promised_action),
          responsible_party: text(row.responsible_party), status: text(row.status),
          due_at: date(row.due_at), next_check_at: date(row.next_check_at), reminder_count: count,
        }
      })
    },
    async timeline(id: string) {
      if (session.role !== 'admin') throw new Unauthorized()
      return list(await get('/cases/' + uuid(id) + '/timeline'), (row): TimelineRow => ({
        id: uuid(row.id), agent_name: text(row.agent_name),
        decision_summary: text(row.decision_summary), created_at: date(row.created_at),
      }))
    },
    async orders() {
      if (session.role !== 'customer') throw new Unauthorized()
      return session.orders?.(await get('/customers/' + uuid(session.customerId) + '/orders'), session.customerId)
    },
    async notifications() {
      if (session.role !== 'customer') throw new Unauthorized()
      return session.notifications?.(await get('/notifications'), session.customerId)
    },
    async stats() {
      if (session.role !== 'admin') throw new Unauthorized()
      return session.stats?.(await get('/dashboard/stats'))
    },
    async activity() {
      if (session.role !== 'admin') throw new Unauthorized()
      return session.activity?.(await get('/agents/activity'))
    },
  }
}
