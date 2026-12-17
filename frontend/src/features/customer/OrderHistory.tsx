import { StatusBadge } from '../../components/StatusBadge'
import { StateNotice } from '../../components/StateNotice'
import type { CustomerOrderView, DisplayStatus } from './viewModels'

function OrderStatus({ status }: { status: DisplayStatus | null }) {
  return status
    ? <StatusBadge label={status.label} tone={status.tone} />
    : <span className="customer-muted">Unavailable</span>
}

export function OrderHistory({ orders }: { orders: readonly CustomerOrderView[] }) {
  return (
    <section className="customer-section" aria-labelledby="customer-orders">
      <h2 id="customer-orders">Order history</h2>
      {orders.length === 0 ? (
        <StateNotice title="No orders to show" />
      ) : (
        <ul className="customer-records" role="list">
          {orders.map((order) => (
            <li key={order.key}>
              <details className="customer-record">
                <summary>
                  <span>
                    <strong>{order.item}</strong>
                    {order.placed ? <time dateTime={order.placed.dateTime}>{order.placed.text}</time> : 'Date unavailable'}
                  </span>
                  <span className="customer-record-status">
                    <StatusBadge label={order.orderStatus.label} tone={order.orderStatus.tone} />
                    <span>{order.total}</span>
                  </span>
                </summary>
                <dl className="customer-status-grid">
                  <div><dt>Order</dt><dd><OrderStatus status={order.orderStatus} /></dd></div>
                  <div>
                    <dt>Shipment</dt>
                    <dd><OrderStatus status={order.shipment?.status ?? null} /></dd>
                    {order.shipment?.timing && (
                      <dd className="customer-muted">
                        {order.shipment.timing.label}{' '}
                        <time dateTime={order.shipment.timing.time.dateTime}>{order.shipment.timing.time.text}</time>
                      </dd>
                    )}
                  </div>
                  <div><dt>Payment</dt><dd><OrderStatus status={order.paymentStatus} /></dd></div>
                  <div><dt>Refund</dt><dd><OrderStatus status={order.refundStatus} /></dd></div>
                </dl>
              </details>
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}
