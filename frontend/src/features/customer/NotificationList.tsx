import { StateNotice } from '../../components/StateNotice'
import type { CustomerNotificationView } from './viewModels'

export function NotificationList({ notifications }: { notifications: readonly CustomerNotificationView[] }) {
  return (
    <aside className="customer-notifications" aria-labelledby="customer-notifications">
      <h2 id="customer-notifications">Notifications</h2>
      {notifications.length === 0 ? (
        <StateNotice title="No notifications to show" />
      ) : (
        <ul role="list">
          {notifications.map((notification) => (
            <li key={notification.key}>
              <p>{notification.message}</p>
              <time className="customer-muted" dateTime={notification.published.dateTime}>{notification.published.text}</time>
            </li>
          ))}
        </ul>
      )}
    </aside>
  )
}
