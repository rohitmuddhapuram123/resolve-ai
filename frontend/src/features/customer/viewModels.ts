import type { StatusTone } from '../../components/StatusBadge'

// These are display models. FastAPI response types and mapping belong to a later milestone.
export interface DisplayTime {
  dateTime: string
  text: string
}

export interface DisplayStatus {
  label: string
  tone?: StatusTone
}

export interface CustomerOrderView {
  key: string
  item: string
  placed: DisplayTime | null
  total: string
  orderStatus: DisplayStatus
  shipment: { status: DisplayStatus; timing?: { label: string; time: DisplayTime } } | null
  paymentStatus: DisplayStatus | null
  refundStatus: DisplayStatus | null
}

export interface CustomerUpdateView {
  message: string
  published: DisplayTime
}

export interface CommitmentView {
  key: string
  promise: string
  due: DisplayTime
  status: DisplayStatus
}

export interface CustomerCaseView {
  commitmentsUnavailable?: boolean
  key: string
  title: string
  orderLabel: string | null
  status: DisplayStatus
  update: CustomerUpdateView | null
  commitments: readonly CommitmentView[]
  verifiedOutcome: { summary: string; verified: DisplayTime } | null
}

export interface CustomerNotificationView {
  key: string
  message: string
  published: DisplayTime | null
}

export interface CustomerPortalData {
  ordersUnavailable?: boolean
  notificationsUnavailable?: boolean
  latest: { caseTitle: string; update: CustomerUpdateView; nextPromise: CommitmentView | null } | null
  orders: readonly CustomerOrderView[]
  cases: readonly CustomerCaseView[]
  notifications: readonly CustomerNotificationView[]
}

export type CustomerPortalState =
  | { kind: 'integration-pending' }
  | { kind: 'loading' }
  | { kind: 'empty' }
  | { kind: 'error'; retry?: () => void }
  | { kind: 'unauthorized' }
  | { kind: 'unavailable' }
  | { kind: 'ready'; data: CustomerPortalData }
  | { kind: 'stale'; data: CustomerPortalData; lastFetched: DisplayTime; retry?: () => void }
