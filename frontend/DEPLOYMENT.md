# ResolveAI frontend on Vercel

Use the GitHub repository rohitmuddhapuram123/resolve-ai. Keep feature/sarvani-frontend as a Preview branch during review. Leave the production branch unchanged. Connecting Git or pushing to a connected branch can start a deployment. Obtain approval first.

| Project setting | Value |
| --- | --- |
| Root Directory | `frontend` |
| Include source files outside Root Directory | Off |
| Framework Preset | Vite |
| Node.js | 22.x (at least 22.12) |
| Install Command | `npm ci` including development dependencies |
| Build Command | `npm run build` |
| Output Directory | `dist` |
| Environment variables | None needed for the pending UI |

Keep backend credentials out of this project and any shared Vercel variables. Set `VITE_API_URL` to Rohit's approved public HTTPS FastAPI origin, optionally ending in `/api`. Use separate Preview and Production values. Omit it until confirmed. No credentials, query parameters, fragments or private keys. Vite embeds the value at build time, so changes require a new build. HTTP loopback is for local development only.

The API client normalizes the base to one /api suffix. Authentication requires all three public build settings. Missing configuration leaves both portals pending.

- `VITE_API_URL` points to FastAPI.
- `VITE_SUPABASE_URL` is the approved HTTPS project origin ending in .supabase.co.
- `VITE_SUPABASE_PUBLISHABLE_KEY` is the matching public sb_publishable_ key. Never supply a secret, service-role key or legacy JWT.

The Supabase Auth SDK manages password sign-in, restoration and refresh. FastAPI GET /api/me supplies the role and customer mapping. Local sign-out ends the current session on this device. An issued access token can remain valid until expiry.

Confirm the FastAPI CORS allowlist for the exact authorized origins before testing live data.

## Verification

From frontend on Node 22, run `npm run typecheck`, `npm run lint`, `node --experimental-strip-types --test tests/*.test.mjs` and `npm run build`. The Node test command requires a 22.x release supporting type stripping.

After an approved preview, open and refresh /, /customer and /admin with a query string. Confirm the page titles, styles, JavaScript and logo load. Check for console errors and unexpected requests. The two exact rewrites in vercel.json serve index.html for the portal routes. Assets and API paths should never receive the SPA fallback. A local static server cannot verify Vercel edge behavior.

References: [Vercel Vite routing](https://vercel.com/docs/frameworks/frontend/vite), [Node versions](https://vercel.com/docs/functions/runtimes/node-js/node-js-versions), [Vite environment variables](https://vite.dev/guide/env-and-mode).
