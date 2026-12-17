import { StatusBadge } from '../../components/StatusBadge'
import { StateNotice } from '../../components/StateNotice'
import { CaseDetail } from './CaseDetail'
import type { CustomerCaseView } from './viewModels'

export function CaseList({ cases }: { cases: readonly CustomerCaseView[] }) {
  return (
    <section className="customer-section" aria-labelledby="customer-cases">
      <h2 id="customer-cases">Your cases</h2>
      {cases.length === 0 ? (
        <StateNotice title="No cases to show" />
      ) : (
        <ul className="customer-records" role="list">
          {cases.map((issue) => (
            <li key={issue.key}>
              <details className="customer-record">
                <summary>
                  <span>
                    <strong>{issue.title}</strong>
                    <span className="customer-record-context">{issue.orderLabel ?? 'No linked order'}</span>
                  </span>
                  <StatusBadge label={issue.status.label} tone={issue.status.tone} />
                </summary>
                <CaseDetail issue={issue} />
              </details>
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}
