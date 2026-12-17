import { Link } from 'react-router'
import { CasePreview } from './CasePreview'

const lifecycle = [
  { title: 'Issue detection', detail: 'Flag a missed delivery or a captured payment with no matching order.' },
  { title: 'Investigation', detail: 'Check current records and choose an action allowed by policy.' },
  { title: 'Commitment', detail: 'Record what’s promised, who owns it, and when it’s due.' },
  { title: 'Follow up', detail: 'Recheck progress at the deadline. Remind or escalate if the issue remains open.' },
  { title: 'Verified resolution', detail: 'Confirm delivery or settlement in the underlying record before closing the case.' },
]

const agents = [
  { name: 'Atlas', role: 'Case owner', detail: 'Opens the case, delegates work, and closes it after verification.' },
  { name: 'Nexus', role: 'Investigation and action', detail: 'Checks payment or shipment records and takes policy-approved action in the simulation.' },
  { name: 'Sentinel', role: 'Follow-up and verification', detail: 'Tracks the promise, coordinates follow-up, and checks the evidence before reporting back.' },
]

export function LandingPage() {
  return (
    <>
      <section className="landing-hero" aria-labelledby="landing-title" data-enter>
        <div className="landing-hero-copy">
          <h1 id="landing-title">
            <span>Problems detected.</span>{' '}
            <span>Promises kept.</span>
          </h1>
          <p>Autonomous issue resolution for e-commerce teams, from the first signal to a verified outcome.</p>
          <a className="landing-cta" href="#sample-case">
            Explore a sample case
            <svg viewBox="0 0 20 20" fill="none" aria-hidden="true" focusable="false">
              <path d="M10 4v11m-4-4 4 4 4-4" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" />
            </svg>
          </a>
        </div>
        <CasePreview />
      </section>

      <section className="landing-section landing-lifecycle" aria-labelledby="lifecycle-title">
        <h2 id="lifecycle-title">From first signal<br />{' '}to verified resolution</h2>
        <p className="landing-section-intro">
          A missed delivery can start a case before a shopper reaches out. The commitment records when the shopper should hear back.
        </p>
        <ol className="lifecycle-track" role="list">
          {lifecycle.map(({ title, detail }) => (
            <li key={title}>
              <h3>{title}</h3>
              <p>{detail}</p>
            </li>
          ))}
        </ol>
      </section>

      <section className="landing-section landing-agents" aria-labelledby="agents-title">
        <div>
          <h2 id="agents-title">Who owns the promise?</h2>
          <p className="landing-section-intro">Atlas owns the case throughout. Nexus and Sentinel each take responsibility for a different part of the work.</p>
        </div>
        <dl className="agent-roster">
          {agents.map(({ name, role, detail }) => (
            <div key={name}>
              <dt>{name}</dt>
              <dd>
                <strong>{role}</strong>
                <p>{detail}</p>
              </dd>
            </div>
          ))}
        </dl>
      </section>

      <footer className="landing-footer">
        <div className="landing-footer-brand">
          <img src={`${import.meta.env.BASE_URL}resolveai-mark.svg`} width="24" height="24" alt="" />
          <span>ResolveAI</span>
        </div>
        <nav aria-label="Explore ResolveAI">
          <Link className="app-nav-link" to="/customer">Open customer portal</Link>
          <Link className="app-nav-link" to="/admin">Open admin dashboard</Link>
        </nav>
      </footer>
    </>
  )
}
