import { optional } from '../../api/client'
import { usePolling, type Client } from '../../api/usePolling'
import type { CustomerPortalData } from './viewModels'

async function portal(api: Client): Promise<CustomerPortalData> {
  const [rows, orders, notifications] = await Promise.all([api.cases(), optional(api.orders()), optional(api.notifications())])
  const cases: CustomerPortalData['cases'][number][] = []
  for (const row of rows) {
    const commitments = await optional(api.commitments(row.id))
    cases.push({
      key: row.id, title: row.issue_type.replaceAll('_', ' '),
      orderLabel: row.order_id, status: { label: row.status },
      update: null, verifiedOutcome: null,
      commitmentsUnavailable: !commitments,
      commitments: (commitments ?? []).map(c => ({
        key: c.id, promise: c.promised_action,
        due: { dateTime: c.due_at, text: new Date(c.due_at).toLocaleString() },
        status: { label: c.status },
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
