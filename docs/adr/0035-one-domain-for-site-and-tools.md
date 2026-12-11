# ADR-0035: One domain for the landing page and the free tools

- **Status:** Accepted
- **Date:** 2026-11-25
- **Deciders:** owner (domain `benchwarden.dev`, layout "(ii) one domain, tools under paths")

## Context

The owner bought `benchwarden.dev`, `benchwarden.tech` and `benchwarden.app`; `.dev` is the
main domain and the other two redirect to it. benchwarden-tools holds two Vercel projects: the
landing page (`site/`, static, strict CSP with no scripts) and the tools (Vite build: Trace
Triage, the trace converter, Pyodide, the engine wheel and two API functions). Both were built
for the root path `/`, both used `/assets/`, and their canonical URLs could not both be
`https://benchwarden.dev/`. The converter pages link to `/` for the release diff, which only
works when both live on one domain.

## Decision

1. `https://benchwarden.dev/` is served by the landing page project. Its `vercel.json` rewrites
   the tool paths to the tools project on `https://tools.benchwarden.dev`: `/converter/`,
   `/triage/`, `/static/`, `/api/`, `/pyodide/`, `/engine/`, `/analysis/`, `/fonts/`,
   `/favicon.svg`, `/apple-touch-icon.png`, `/og.png`, `/NOTICE.txt`, and
   `/sitemap-tools.xml` (the tools' `sitemap.xml`).
2. Trace Triage moves from `/` to `/triage/`; the tools' bundles move from `/assets/` to
   `/static/`. The landing page keeps `/`, `/de/`, `/it/` and `/assets/`.
3. The landing page's strict headers apply only to its own paths (a negative-lookahead source);
   the tool paths keep the tools project's headers (CSP with `wasm-unsafe-eval`, COOP/COEP for
   Pyodide).
4. `trailingSlash` is replaced by explicit redirects (`/de`, `/it`, `/converter`, `/triage`), so
   `POST /api/explain` is not redirected before the rewrite.
5. The tools host answers `robots.txt` with `Disallow: /`: the pages are indexed once, on
   `benchwarden.dev`, where every canonical URL points.
6. `benchwarden.tech` and `benchwarden.app` redirect permanently to `https://benchwarden.dev/`
   (Vercel domain settings).

## Consequences

- One origin for the user: the converter's "Compare two traces" link reaches the landing page,
  and `connect-src 'self'` still covers the API calls (same origin through the rewrite).
- A test in benchwarden-tools (`tests/site.test.ts`) checks that every top-level tools path has
  a rewrite and is outside the landing page's CSP rule.
- A new top-level file in the tools' `public/` needs a rewrite too; that test fails until it
  has one.
- Requests to the tools pass through one rewrite hop on Vercel.
- The rewrite behaviour (headers, POST through the rewrite) is verified on a preview
  deployment before production.
