// Presentation only. Supply redacted labels and summaries from an authorized adapter.
export interface AuditEntry {
  id: string
  agent: string
  summary: string
  at: string | null
}

export interface Commitment {
  id: string
  action: string
  responsible: string
  due: string
  nextCheck: string | null
  reminders: number | null
  status: string
}

export interface CaseRecord {
  detailUnavailable?: boolean
  commitmentsUnavailable?: boolean
  timelineUnavailable?: boolean
  id: string
  issue: string
  owner: string
  priority: string
  order: string | null
  status: string
  commitments: Commitment[]
  timeline: AuditEntry[]
  evidence: { kind: 'unavailable' | 'pending' } | { kind: 'verified'; summary: string }
}

interface Snapshot {
  activityUnavailable?: boolean
  cases: CaseRecord[]
  activity: AuditEntry[]
  stats: { total: number; escalated: number | null; verified: number } | null
}

export type DashboardState =
  | { kind: 'integration-pending' | 'loading' | 'unavailable' | 'error' | 'unauthorized' | 'empty' }
  | { kind: 'ready'; data: Snapshot }
  | { kind: 'stale'; data: Snapshot; asOf: string }
