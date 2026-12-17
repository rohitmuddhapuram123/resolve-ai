import type { CaseRow, CaseStatus, PromiseRow, Session, TimelineRow } from './types'
import type { CustomerOrderView, CustomerNotificationView } from '../features/customer/viewModels'

export class Unavailable extends Error {}
export class Unauthorized extends Error {}
export class InvalidRequest extends Error {}
class PanelUnavailable extends Unavailable {}

// Only optional panels may degrade. Never swallow a rejected identity or malformed record.
export async function optional<T>(request: Promise<T>): Promise<T | undefined> {
  try {
    return await request
  } catch (error) {
    if (error instanceof PanelUnavailable) return undefined
    throw error
  }
}

type Row = Record<string, unknown>

function check(condition: unknown): asserts condition {
  if (!condition) throw new Unavailable()
}

function record(value: unknown): Row {
  check(value && typeof value === 'object' && !Array.isArray(value))
  return value as Row
}

function text(value: unknown) {
  check(typeof value === 'string')
  return value
}

function uuid(value: unknown) {
  const id = text(value)
  check(/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(id))
  return id.toLowerCase()
}

function date(value: unknown) {
  const stamp = text(value)
  check(/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)$/i.test(stamp))
  check(Number.isFinite(Date.parse(stamp)))
  const [year, month, day] = stamp.slice(0, 10).split('-').map(Number)
  check(day > 0 && day <= new Date(Date.UTC(year, month, 0)).getUTCDate())
  return stamp
}

function nullable<T>(value: unknown, parse: (v: unknown) => T) {
  return value === null ? null : parse(value)
}

function displayTime(value: unknown) {
  if (value === null) return null
  const stamp = date(value)
  return { dateTime: stamp, text: new Date(stamp).toLocaleString() }
}

function count(value: unknown) {
  check(typeof value === 'number' && Number.isSafeInteger(value) && value >= 0)
  return value
}

const statuses: ReadonlySet<string> = new Set<CaseStatus>([
  'detected', 'investigating', 'action_executed', 'awaiting_verification',
  'resolved', 'escalated', 'failed', 'awaiting_approval',
])

function caseStatus(value: unknown): CaseStatus {
  check(statuses.has(text(value)))
  return value as CaseStatus
}

function commitment(row: Row): PromiseRow {
  return {
    id: uuid(row.id), case_id: uuid(row.case_id), promised_action: text(row.promised_action),
    responsible_party: text(row.responsible_party), status: nullable(row.status, text),
    due_at: date(row.due_at), next_check_at: date(row.next_check_at),
    reminder_count: nullable(row.reminder_count, count),
  }
}

function dashboard(row: Row) {
  const byStatus = record(row.cases_by_status)
  for (const [key, value] of Object.entries(byStatus)) {
    caseStatus(key)
    count(value)
  }
  return {
    total: count(row.total_cases),
    escalated: Object.hasOwn(byStatus, 'escalated') ? count(byStatus.escalated) : null,
    verified: count(row.verified_resolutions),
  }
}

async function rejectResponse(response: Response): Promise<never> {
  // Do not include server messages, validation inputs or response bodies in errors.
  if ([401, 403].includes(response.status)) throw new Unauthorized()
  if (![404, 422, 503].includes(response.status)) throw new Error('API request failed')
  const body = record(await response.json().catch(() => null))
  const error = record(body.error)
  text(error.code)
  text(error.message)
  if (response.status === 422) throw new InvalidRequest()
  throw new PanelUnavailable()
}

export function createClient(base: string, session: Session, signal: AbortSignal) {
  const url = new URL(base)
  check(!url.username && !url.password && !url.search && !url.hash)
  check(url.protocol === 'https:' ||
    (url.protocol === 'http:' && ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname)))
  const root = url.href.replace(/\/$/, '').replace(/\/api$/, '') + '/api'
  async function get(path: string): Promise<unknown> {
    signal.throwIfAborted()
    const response = await session.request(root + path, {
      method: 'GET', signal, redirect: 'error', cache: 'no-store', headers: { Accept: 'application/json' },
    })
    if (!response.ok) return rejectResponse(response)
    check(response.status === 200)
    return response.json().catch(() => { throw new Unavailable() })
  }

  async function pages<T>(path: string, parse: (r: Row) => T): Promise<T[]> {
    const result: T[] = []
    const seen = new Set<string>()
    const limit = 100
    for (let offset = 0; offset <= 10000; offset += limit) {
      const page = await get(path + '?limit=' + limit + '&offset=' + offset)
      check(Array.isArray(page) && page.length <= limit)
      for (const value of page) {
        const row = record(value)
        const id = uuid(row.id)
        check(!seen.has(id))
        seen.add(id)
        result.push(parse(row))
      }
      if (page.length < limit) return result
    }
    // A full last legal page gives no proof the collection is complete.
    throw new Unavailable()
  }

  function customerScope(value: unknown) {
    const id = uuid(value)
    if (session.role === 'customer' && id !== uuid(session.customerId)) throw new Unauthorized()
    return id
  }

  function parseCase(row: Row): CaseRow {
    const customer = customerScope(row.customer_id)
    nullable(row.payment_id, uuid)
    nullable(row.band_room_id, text)
    nullable(row.resolution_summary, text)
    nullable(row.created_at, date)
    nullable(row.resolved_at, date)
    return {
      id: uuid(row.id), customer_id: customer, issue_type: text(row.issue_type),
      order_id: nullable(row.order_id, uuid), assigned_agent: nullable(row.assigned_agent, text),
      status: caseStatus(row.status), priority: nullable(row.priority, text),
    }
  }

  function order(row: Row): CustomerOrderView {
    customerScope(row.customer_id)
    const amount = text(row.amount)
    check(/^-?\d+(?:\.\d+)?$/.test(amount))
    const currency = nullable(row.currency, text)
    return {
      key: uuid(row.id), item: text(row.product_name), placed: displayTime(row.created_at),
      total: currency ? currency + ' ' + amount : amount,
      orderStatus: { label: text(row.status) }, shipment: null, paymentStatus: null, refundStatus: null,
    }
  }

  // One client per polling cycle. Never cache across sessions or refreshes.
  let snapshot: Promise<CaseRow[]> | undefined
  function cases() {
    return snapshot ??= pages('/cases', parseCase)
  }
  async function authorizedCases() {
    return new Set((await cases()).map(item => item.id))
  }

  return {
    cases,
    async detail(id: string) {
      const item = parseCase(record(await get('/cases/' + uuid(id))))
      check(item.id === uuid(id))
      return item
    },
    async commitments() {
      const allowed = await authorizedCases()
      const grouped = new Map<string, PromiseRow[]>()
      for (const item of await pages('/commitments', commitment)) {
        if (!allowed.has(item.case_id)) throw new Unauthorized()
        const group = grouped.get(item.case_id) ?? []
        group.push(item)
        grouped.set(item.case_id, group)
      }
      return grouped
    },
    async timeline(id: string) {
      if (session.role !== 'admin') throw new Unauthorized()
      const key = uuid(id)
      return pages('/cases/' + key + '/timeline', (row): TimelineRow => {
        check(uuid(row.case_id) === key)
        text(row.event_type)
        nullable(row.band_message_id, text)
        return {
          id: uuid(row.id), agent_name: text(row.agent_name),
          decision_summary: nullable(row.decision_summary, text), created_at: nullable(row.created_at, date),
        }
      })
    },
    async orders() {
      if (session.role !== 'customer') throw new Unauthorized()
      return pages('/customers/' + uuid(session.customerId) + '/orders', order)
    },
    async notifications() {
      if (session.role !== 'customer') throw new Unauthorized()
      const allowed = await authorizedCases()
      return pages('/notifications', (row): CustomerNotificationView => {
        if (!allowed.has(uuid(row.case_id))) throw new Unauthorized()
        nullable(row.channel, text)
        nullable(row.status, text)
        nullable(row.sent_at, date)
        return { key: uuid(row.id), message: text(row.message), published: displayTime(row.created_at) }
      })
    },
    async stats() {
      if (session.role !== 'admin') throw new Unauthorized()
      return dashboard(record(await get('/dashboard/stats')))
    },
  }
}
