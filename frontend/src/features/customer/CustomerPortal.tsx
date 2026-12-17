import { useCustomerPortal } from './useCustomerPortal'
import { StateNotice } from '../../components/StateNotice'
import { CaseList } from './CaseList'
import { LatestCaseUpdate } from './CaseDetail'
import { NotificationList } from './NotificationList'
import { OrderHistory } from './OrderHistory'
import type { CustomerPortalData, CustomerPortalState } from './viewModels'
import './customerPortal.css'

const emptyData: CustomerPortalData = { latest: null, orders: [], cases: [], notifications: [] }

function PortalContent({ state }: { state: CustomerPortalState }) {
  switch (state.kind) {
    case 'integration-pending':
      return (
        <StateNotice
          title="Account connection pending"
          description="Order history, case updates, and notifications will be available here after authenticated backend integration."
          tone="info"
        />
      )
    case 'loading':
      return (
        <div>
          <StateNotice title="Loading your account" announcement="polite" />
          <div className="customer-loading" aria-hidden="true"><span /><span /><span /></div>
        </div>
      )
    case 'error':
      return (
        <StateNotice
          title="We couldn’t load your account"
          description="Please try again in a moment."
          tone="error"
          announcement="polite"
          action={state.retry && { label: 'Try again', onClick: state.retry }}
        />
      )
    case 'unauthorized':
      return (
        <StateNotice title="Sign-in required" description="Sign in with an authorized customer account to view your information." tone="warning" />
      )
    case 'unavailable':
      return (
        <StateNotice title="Account details unavailable" description="This account’s information is currently unavailable." tone="neutral" />
      )
    case 'empty':
    case 'ready':
    case 'stale': {
      const { latest, orders, cases, notifications, ordersUnavailable, notificationsUnavailable } = state.kind === 'empty' ? emptyData : state.data
      return (
        <>
          {state.kind === 'stale' && (
            <StateNotice
              title="Showing your last available update"
              description={`Last refreshed ${state.lastFetched.text}. Some details may have changed.`}
              tone="warning"
              announcement="polite"
              action={state.retry && { label: 'Refresh', onClick: state.retry }}
            />
          )}
          <LatestCaseUpdate latest={latest} />
          <div className="customer-columns">
            <div className="customer-primary">
              {ordersUnavailable ? <StateNotice title="Order history unavailable" /> : <OrderHistory orders={orders} />}
              <CaseList cases={cases} />
            </div>
            {notificationsUnavailable ? <StateNotice title="Notifications unavailable" /> : <NotificationList notifications={notifications} />}
          </div>
        </>
      )
    }
  }
}

export function CustomerPortalView({ state }: { state: CustomerPortalState }) {
  return (
    <div className="customer-portal">
      <header className="customer-heading">
        <h1>Customer portal</h1>
        <p>Your orders, case updates, and promised follow-ups in one place.</p>
      </header>
      <PortalContent state={state} />
    </div>
  )
}

export function CustomerPortal() {
  return <CustomerPortalView state={useCustomerPortal()} />
}
