# Backend instructions
Rohit owns agents, routes, memory, policy and business tools. Sarvani owns scheduler and notification modules. Python 3.11, FastAPI, Supabase, APScheduler. Read root instructions. Verify actual BAND/Hindsight SDK signatures; use independent workers and tests. Coordinate shared modules. Never bypass BAND or close without evidence.

## Installed Skill Usage

- Choose the smallest relevant skill set. Prefer one primary skill and add testing or security skills as needed. Leave unrelated skills out.
- Explicitly invoke installed skills where supported, using `$<skill-name>`, and read their actual `SKILL.md` instructions before implementation. Report unavailable skills and claim usage only when supported by evidence.
- Verify official BAND and Hindsight documentation before implementing their SDK integrations.
- Follow repository ownership, security requirements, and user restrictions when applying skill guidance. Review third-party hooks, downloads, and scripts and obtain appropriate authorization before using them. Do not upload repository files or secrets to unauthorized external services.
- In every implementation report, list the exact skills used, the instructions applied, and evidence of what was executed.

| Task | Installed skill |
| --- | --- |
| Python | `ecc:python-patterns` |
| FastAPI | `ecc:fastapi-patterns` |
| FastAPI review | `ecc:source-command-fastapi-review` |
| External SDK documentation | `ecc:documentation-lookup` |
| Agent workers | `ecc:agent-harness-construction` |
| Agent architecture review | `ecc:agent-architecture-audit` |
| PostgreSQL | `ecc:postgres-patterns` |
| API design | `ecc:api-design` |
| Shared API contracts | `ecc:contract-first` |
| Python tests | `ecc:python-testing` |
| End-to-end tests | `ecc:e2e-testing` |
| Security | `ecc:security-review` |
| Defensive source audit | `defensive-source-audit` |
| Git | `ecc:git-workflow` |
| GitHub | `ecc:github-ops` |
| Deployment | `ecc:deployment-patterns` |
| Docker | `ecc:docker-patterns` |
| Code walkthroughs | `ecc:code-tour` |
| Codebase graphs | `graphify`, after verifying its executable and data handling |
