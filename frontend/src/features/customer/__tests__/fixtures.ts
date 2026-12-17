import type { CustomerPortalData, CustomerPortalState, DisplayTime } from '../viewModels'

// Local UI test values only. No fixture represents an account, message delivery, or resolution.
const sampleTime: DisplayTime = { dateTime: '2025-01-12T09:30:00Z', text: '12 Jan 2025, 9:30 UTC' }
const due: DisplayTime = { dateTime: '2025-01-12T11:00:00Z', text: '12 Jan 2025, 11:00 UTC' }
const sampleUpdate = { message: 'Example wording for an update while a delivery is being checked.', published: sampleTime }
const promise = { key: 'qa-promise', promise: 'Check the example shipment and share an update.', due, status: { label: 'Awaiting follow-up', tone: 'warning' as const } }

const sampleData: CustomerPortalData = {
  latest: { caseTitle: 'QA sample delivery issue', update: sampleUpdate, nextPromise: promise },
  orders: [
    {
      key: 'qa-order-one', item: 'QA sample reading lamp', placed: sampleTime, total: '₹1,699.00',
      orderStatus: { label: 'Shipped', tone: 'info' },
      shipment: { status: { label: 'In transit', tone: 'warning' }, timing: { label: 'Expected', time: due } },
      paymentStatus: { label: 'Captured', tone: 'success' },
      refundStatus: { label: 'None' },
    },
    {
      key: 'qa-order-two', item: 'QA sample cancelled order', placed: sampleTime, total: '₹899.00',
      orderStatus: { label: 'Cancelled' }, shipment: null,
      paymentStatus: { label: 'Captured', tone: 'success' },
      refundStatus: { label: 'Pending', tone: 'warning' },
    },
  ],
  cases: [
    {
      key: 'qa-case-one', title: 'QA sample delivery issue', orderLabel: 'Sample reading lamp',
      status: { label: 'Checking delivery', tone: 'info' }, update: sampleUpdate,
      commitments: [promise], verifiedOutcome: null,
    },
    {
      key: 'qa-case-two', title: 'QA sample payment mismatch', orderLabel: null,
      status: { label: 'Investigating', tone: 'info' }, update: null, commitments: [], verifiedOutcome: null,
    },
  ],
  notifications: [{ key: 'qa-notice', message: 'QA placeholder for notification text. No notification was sent.', published: sampleTime }],
}

export const portalFixtures = {
  ready: { kind: 'ready', data: sampleData },
  loading: { kind: 'loading' },
  empty: { kind: 'empty' },
  error: { kind: 'error' },
  unauthorized: { kind: 'unauthorized' },
  unavailable: { kind: 'unavailable' },
  stale: { kind: 'stale', data: sampleData, lastFetched: sampleTime },
  outcome: {
    kind: 'ready',
    data: {
      ...sampleData,
      cases: [{
        ...sampleData.cases[0],
        title: 'QA outcome layout specimen',
        status: { label: 'Layout specimen' },
        update: null,
        commitments: [],
        verifiedOutcome: { summary: 'QA placeholder for verified-outcome text. This specimen represents no resolution.', verified: sampleTime },
      }],
    },
  },
} satisfies Record<string, CustomerPortalState>
