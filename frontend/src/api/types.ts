import type { CustomerOrderView, CustomerNotificationView } from '../features/customer/viewModels'
import type { AuditEntry } from '../features/admin/viewModels'

// Only the documented fields consumed by the two views.
export interface CaseRow {
  id: string
  customer_id: string
  order_id: string | null
  issue_type: string
  priority: string
  assigned_agent: string | null
  status: string
}

export interface PromiseRow {
  id: string
  case_id: string
  promised_action: string
  responsible_party: string
  due_at: string
  next_check_at: string
  status: string
  reminder_count: number
}

export interface TimelineRow {
  id: string
  agent_name: string
  decision_summary: string
  created_at: string
}

// Inject from trusted backend session context only. Never derive from browser parameters.
interface Transport {
  request: typeof fetch
}
export type Session = Transport & (
  | {
      role: 'customer'
      customerId: string
      orders?: (raw: unknown, customerId: string) => CustomerOrderView[]
      notifications?: (raw: unknown, customerId: string) => CustomerNotificationView[]
    }
  | {
      role: 'admin'
      stats?: (raw: unknown) => { active: number; escalated: number; verified: number }
      activity?: (raw: unknown) => AuditEntry[]
    }
)
