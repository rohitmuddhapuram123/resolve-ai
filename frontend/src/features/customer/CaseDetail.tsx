import { StatusBadge } from '../../components/StatusBadge'
import type { CommitmentView, CustomerCaseView, CustomerPortalData } from './viewModels'

function PromiseDetails({ commitment }: { commitment: CommitmentView }) {
  return (
    <div className="customer-promise">
      <div>
        <p className="customer-muted">Promised action</p>
        <p><strong>{commitment.promise}</strong></p>
      </div>
      <div>
        <p className="customer-muted">Due by</p>
        <time dateTime={commitment.due.dateTime}>{commitment.due.text}</time>
      </div>
      <StatusBadge label={commitment.status.label} tone={commitment.status.tone} />
    </div>
  )
}

export function LatestCaseUpdate({ latest }: { latest: CustomerPortalData['latest'] }) {
  return (
    <section className="customer-latest" aria-labelledby="customer-latest">
      <h2 id="customer-latest">Latest case update</h2>
      {latest ? (
        <>
          <div className="customer-latest-body">
            <p className="customer-case-title">{latest.caseTitle}</p>
            <p>{latest.update.message}</p>
            <time className="customer-muted" dateTime={latest.update.published.dateTime}>{latest.update.published.text}</time>
          </div>
          {latest.nextPromise ? <PromiseDetails commitment={latest.nextPromise} /> : (
            <p className="customer-muted">No upcoming commitment to show.</p>
          )}
        </>
      ) : (
        <p className="customer-muted">No customer updates to show yet.</p>
      )}
    </section>
  )
}

export function CaseDetail({ issue }: { issue: CustomerCaseView }) {
  return (
    <div className="customer-case-detail">
      <section>
        <h3>Latest update</h3>
        {issue.update ? (
          <>
            <p>{issue.update.message}</p>
            <time className="customer-muted" dateTime={issue.update.published.dateTime}>{issue.update.published.text}</time>
          </>
        ) : <p className="customer-muted">No customer update is available yet.</p>}
      </section>
      <section>
        <h3>Commitments</h3>
        {issue.commitmentsUnavailable ? <p>Commitments unavailable.</p> : issue.commitments.length ? (
          <ul className="customer-commitments" role="list">
            {issue.commitments.map((commitment) => (
              <li key={commitment.key}><PromiseDetails commitment={commitment} /></li>
            ))}
          </ul>
        ) : <p className="customer-muted">No customer-visible commitments to show.</p>}
      </section>
      {issue.verifiedOutcome && (
        <section className="customer-outcome">
          <h3>Verified outcome</h3>
          <p>{issue.verifiedOutcome.summary}</p>
          <time className="customer-muted" dateTime={issue.verifiedOutcome.verified.dateTime}>
            {issue.verifiedOutcome.verified.text}
          </time>
        </section>
      )}
    </div>
  )
}
