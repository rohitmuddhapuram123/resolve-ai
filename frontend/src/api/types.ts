// Authorized display projections. Internal transport metadata stays out of the views.
export type CaseStatus = 'detected' | 'investigating' | 'action_executed' | 'awaiting_verification'
  | 'resolved' | 'escalated' | 'failed' | 'awaiting_approval'

export interface CaseRow {
  id: string
  customer_id: string
  order_id: string | null
  issue_type: string
  priority: string | null
  assigned_agent: string | null
  status: CaseStatus
}

export interface PromiseRow {
  id: string
  case_id: string
  promised_action: string
  responsible_party: string
  due_at: string
  next_check_at: string
  status: string | null
  reminder_count: number | null
}

export interface TimelineRow {
  id: string
  agent_name: string
  decision_summary: string | null
  created_at: string | null
}

// Inject from trusted backend session context only. Never derive from browser parameters.
export type Session = { request: typeof fetch } & (
  | { role: 'customer'; customerId: string }
  | { role: 'admin' }
)
