import { StatusBadge } from '../../components/StatusBadge'
import { illustrativeCase } from '../demo/illustrativeCase'

export function CasePreview() {
  const { title, owner, events, commitment } = illustrativeCase

  return (
    <section className="case-preview" aria-labelledby="sample-case" aria-describedby="sample-case-note" data-visual>
      <header className="case-preview-header">
        <div className="case-preview-heading">
          <h2 id="sample-case" tabIndex={-1}>{title}</h2>
          <StatusBadge label="Illustrative case" tone="warning" />
        </div>
        <p id="sample-case-note">Fictional example. No live activity.</p>
        <p className="case-preview-owner">Case owner <strong>{owner}</strong></p>
      </header>

      <ol className="case-preview-timeline" role="list" aria-label="Illustrative case timeline">
        {events.map((event) => (
          <li key={event.id}>
            <details name="sample-case-events" open={event.id === 'commitment'}>
              <summary>
                <time dateTime={event.time}>{event.time}</time>
                <span className="case-preview-event">
                  <span>{event.title}</span>
                  <span className="case-preview-actor">{event.actor}</span>
                </span>
                <svg viewBox="0 0 16 16" fill="none" aria-hidden="true" focusable="false">
                  <path d="m4 6 4 4 4-4" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
                </svg>
              </summary>
              <div className="case-preview-detail">
                <p>{event.detail}</p>
                {event.id === 'commitment' && (
                  <dl className="case-preview-promise">
                    <div><dt>Promised action</dt><dd>{commitment.action}</dd></div>
                    <div><dt>Due by</dt><dd><time dateTime={commitment.dueAt}>{commitment.dueAt}</time></dd></div>
                  </dl>
                )}
              </div>
            </details>
          </li>
        ))}
      </ol>
    </section>
  )
}
