import { StatusBadge } from '../../components/StatusBadge'
import type { AuditEntry, CaseRecord } from './viewModels'

const utc = new Intl.DateTimeFormat('en-GB', {
  day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit',
  timeZone: 'UTC', timeZoneName: 'short',
})

export function Timestamp({ value }: { value: string | null }) {
  if (!value || !Number.isFinite(Date.parse(value))) return <>Unavailable</>
  return <time dateTime={value}>{utc.format(new Date(value))}</time>
}

export function RecordedStatus({ status }: { status: string }) {
  const warning = ['escalated', 'overdue'].includes(status.toLowerCase())
  return <StatusBadge label={status.trim() || 'Unknown status'} tone={warning ? 'warning' : 'neutral'} />
}

export function AuditList({ entries }: { entries: AuditEntry[] }) {
  if (!entries.length) return <p>No audit entries available.</p>
  return (
    <ol className="desk-audit">
      {entries.map(entry => (
        <li key={entry.id}>
          <div className="desk-line"><strong>{entry.agent}</strong><Timestamp value={entry.at} /></div>
          <p>{entry.summary}</p>
        </li>
      ))}
    </ol>
  )
}

export function CaseDetail({ item, onReturn }: { item: CaseRecord; onReturn: () => void }) {
  const { evidence } = item
  return (
    <article aria-labelledby="desk-title">
      <div className="desk-line">
        <h2 id="desk-title" tabIndex={-1}>{item.issue}</h2>
        <button type="button" onClick={onReturn}>Return to queue</button>
      </div>
      {item.detailUnavailable && <p>Details unavailable. Showing the queue summary.</p>}
      <dl className="desk-meta">
        <div><dt>Case</dt><dd><strong>{item.id}</strong></dd></div>
        <div><dt>Order</dt><dd>{item.order ?? 'No linked order'}</dd></div>
        <div><dt>Owner</dt><dd>{item.owner}</dd></div>
        <div><dt>Status</dt><dd><RecordedStatus status={item.status} /></dd></div>
      </dl>

      <h3>Commitment ledger</h3>
      {item.commitmentsUnavailable ? <p>Commitments unavailable.</p> : !item.commitments.length && <p>No recorded commitments.</p>}
      <ul>
        {item.commitments.map(row => (
          <li key={row.id} className="desk-promise">
            <div className="desk-line"><strong>{row.action}</strong><RecordedStatus status={row.status} /></div>
            <dl>
              <div><dt>Responsible</dt><dd>{row.responsible}</dd></div>
              <div><dt>Due</dt><dd><Timestamp value={row.due} /></dd></div>
              <div><dt>Next check</dt><dd><Timestamp value={row.nextCheck} /></dd></div>
              <div><dt>Reminders</dt><dd>{row.reminders ?? 'Unavailable'}</dd></div>
            </dl>
          </li>
        ))}
      </ul>

      <h3>Resolution timeline</h3>
      {item.timelineUnavailable ? <p>Timeline unavailable.</p> : <AuditList entries={item.timeline} />}
      <h3>Verification evidence</h3>
      {evidence.kind === 'verified' ? (
        <>
          <StatusBadge label="Verified" tone="success" />
          <p>{evidence.summary}</p>
        </>
      ) : <p>{evidence.kind === 'pending' ? 'Verification pending.' : 'Evidence unavailable.'}</p>}
    </article>
  )
}
