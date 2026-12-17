import { optional } from '../../api/client'
import { usePolling, type Client } from '../../api/usePolling'
import type { CustomerPortalData } from './viewModels'

async function portal(api: Client): Promise<CustomerPortalData> {
  const [rows, orders, notifications, grouped] = await Promise.all([api.cases(), optional(api.orders()), optional(api.notifications()), optional(api.commitments())])
  const cases: CustomerPortalData['cases'][number][] = []
  for (const row of rows) {
    const commitments = grouped?.get(row.id) ?? []
    cases.push({
      key: row.id, title: row.issue_type.replaceAll('_', ' '),
      orderLabel: row.order_id, status: { label: row.status },
      update: null, verifiedOutcome: null,
      commitmentsUnavailable: !grouped,
      commitments: commitments.map(c => ({
        key: c.id, promise: c.promised_action,
        due: { dateTime: c.due_at, text: new Date(c.due_at).toLocaleString() },
        status: { label: c.status ?? 'Status unavailable' },
      })),
    })
  }
  return {
    latest: null, cases, orders: orders ?? [], notifications: notifications ?? [],
    ordersUnavailable: !orders, notificationsUnavailable: !notifications,
  }
}

export function useCustomerPortal() {
  return usePolling('customer', portal)
}
