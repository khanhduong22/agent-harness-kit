# Pillar 2: Edge CDN, DNS, Caching & Frontend Delivery (`15 / 100 pts`)

Use this playbook to diagnose why CDN hit ratios collapse, why browsers download excessive background requests, and why DNS/proxy layers silently defeat origin caching. Pair with [`frontend-performance-lighthouse`](../../frontend-performance-lighthouse/SKILL.md) and [`infra-performance-optimization`](../../infra-performance-optimization/SKILL.md).

---

## 1. Viewport Link Prefetch Storms (Next.js App Router)
- **Symptom**: Opening a link-dense dashboard or market table triggers 20–40 background `GET ...?_rsc=<hash>` requests immediately on load/scroll, many hitting `cf-cache-status: DYNAMIC` or `MISS`.
- **Why**: Next.js `<Link>` defaults to prefetching every visible link in the viewport, AND CDNs commonly bypass cache on `?_rsc=` query strings (to prevent HTML/RSC payload collisions).
- **Check**:
  ```bash
  git grep -n "from [\"']next/link[\"']" src/
  git grep -n "prefetch" src/
  ```
- **Root Fix & Trade-off**:
  - Default `prefetch={prefetch ?? false}` inside your central navigation `Link` wrapper, audit all direct `next/link` imports, and eliminate `prefetch={true}` overrides on dense lists/menus.
  - *Trade-off*: Disabling viewport prefetch trades instant hover pre-warming for massive bandwidth/origin savings; selectively re-enable intent-based (hover) prefetch later only for top 3–5 primary routes if needed.

## 2. Middleware Cookie & `no-store` Cache Poisoning
- **Fatal trap**: i18n/locale middleware (`next-intl` or custom) calling `response.cookies.set('NEXT_LOCALE', ...)` and `response.headers.set('Cache-Control', 'private, no-store')` on **every** `/en/*`, SEO alias, or pass-through SSR request.
- **Impact**: Proxies/CDNs refuse to cache responses containing `Set-Cookie` or `private, no-store`, AND Next.js client `bfcache` breaks on `no-store`.
- **Rule**:
  - Set `localeCookie: false` on static/URL-prefixed locale routes (`/en/*`, explicit SEO slugs).
  - Restrict `Set-Cookie` + `Cache-Control: private, no-store` strictly to first-visit `/` geo-detection (when no cookie exists) and explicit user language-switch actions.
  - Set public `s-maxage` + `stale-while-revalidate` headers in `next.config` on public content routes (`/news/:path*`, `/articles/:path*`), excluding `/api/*`, `/preview/*`, authenticated user routes, and `/404`.
- **Contradictory `public, ..., no-store` Header Merge & CDN `browser_ttl` Trap**:
  - *Symptom*: Live Edge responses return a contradictory header such as `Cache-Control: public, max-age=300, s-maxage=3600, stale-while-revalidate=86400, no-store` (`cf-cache-status: HIT` or `DYNAMIC`).
  - *Two distinct root causes*:
    1. **Edge CDN `browser_ttl.mode = "bypass"`**: Cache Rules configured with `edge_ttl: override_origin` and `browser_ttl: { mode: "bypass" }` append `, no-store` at the CDN Edge to every cached `200 OK` response, even when the origin emitted clean `public, max-age=...` headers.
    2. **Origin header merge**: Static `next.config` `headers()` merging with dynamic route signals (`cookies()`, `headers()`, `connection()`, `noStore()`) or middleware `headers.append('Cache-Control', ...)`.
  - *Impact*: Per RFC 9111, trailing `no-store` overrides `public`/`max-age`, disabling browser HTTP disk/memory cache and `bfcache` across every cached page and static/API route matched by the rule.
  - *Fix*: Disambiguate origin vs Edge by comparing live Edge headers (`curl -sI https://example.com/path`) against a cache-bypass probe (e.g., `?nocache=1` or origin response) and inspecting CDN Cache Rulesets (`browser_ttl.mode`). Switch CDN Cache Rules from `browser_ttl.mode = "bypass"` to `"respect_origin"` (or `"override_origin"` with an explicit short TTL); on origin, use `headers.set()` (never `headers.append()`), keep public pages free of unconditional dynamic opt-ins, and scope static `next.config` `headers()` away from dynamic/auth paths.

## 3. Multi-Language & Canonical Redirect Caching
- **Code check**: Inspect every early `NextResponse.redirect(...)` branch in middleware (`proxy.ts` / `middleware.ts`):
  - Upgrade permanent URL canonicalizations (default-locale `/vi/* -> /*`, mixed-locale paths, case normalization, legacy query redirects) from `307` to `308`.
  - **Never** attach `Set-Cookie` on deterministic URL-to-URL redirects; emit `Cache-Control: public, max-age=86400, s-maxage=86400`.
- **Cloudflare / CDN Rule Gotcha (Check Before Claiming Origin Cache Works)**:
  - Many CDN rulesets configure `override_origin` with `status_code_ttl = [{ status_code_range: { from: 201 }, value: -1 }]` (caching `200` only and bypassing all `301`/`307`/`308`/`404`/`500`!).
  - When that rule exists, **origin `Cache-Control` on redirects is ignored at the Edge**. Recommend moving deterministic prefix redirects (`/vi/* -> /*`) into a **Cloudflare Dynamic Redirect** rule (`308`) to avoid hitting origin altogether.

## 4. Framework Streaming Traps & Duplicate Client Refreshes
- **RSC `connection()` inside `<Suspense>`**: Calling `await connection()` forces dynamic request-time streaming. Before deleting it blindly, verify why it exists (e.g., Next.js 16 `cacheComponents: true` rejects `new Date()` inside static/cached components without `connection()`, while data loaders already use `"use cache"; cacheLife("hours")`).
- **Route Refresh Loops**: Inspect `useEffect` / `router.refresh()` guards on detail layouts — skip redundant `router.refresh()` on initial SSR mount while keeping soft-nav, `popstate`, and `bfcache` (`pageshow.persisted`) refreshes as needed.
- **Pre-Shell Error Gate**: Under CDN `override_origin` (`200 OK` cached long-term), validate entity existence **before** streaming a `200` `<Suspense>` shell so 404/500 errors return real non-200 status codes (`>= 201 -> BYPASS`) instead of caching fallback error UI at the Edge.

## 5. DNS Orphans & CDN Zone Posture Checklist
Probe DNS + CDN zone settings (read-only API/MCP or `dig`/`curl`):
1. **Orphaned DNS Records & Dangling Verification CNAMEs**: Look for unreferenced `CNAME` entries (e.g., legacy `blog.example.com -> ghs.google.com`, stale SaaS hosts, or dangling domain-verification CNAMEs like `<token>.example.com -> <provider-verify>`) wasting crawl budget or creating subdomain takeover risk.
2. **SSL Mode**: Flag `ssl: "flexible"` (plaintext HTTP `:80` hop from Edge to origin exposing auth headers). Verify `:443` fullchain cert and move to `Full (Strict)`.
3. **Smart Tiered Cache**: Verify `tiered_caching` on multi-region sites (free feature that collapses PoP misses).
4. **JS Bot Fight Mode / RUM Injection**: Cloudflare Bot Fight Mode (`enable_js: true`) injects a hidden `1x1` challenge `<iframe>` that can trigger React hydration mismatch `#418` and block synthetic QA agents; also check WAF rules blocking UAs containing `"bot"`.
5. **URL Rewrites vs Next.js 16 RSC**: Confirm custom `Vary by RSC Header` rewrites appending `&_rsc=1` are disabled so Next.js 16's cryptographic `?_rsc=<hash>` check does not `307`-loop.
6. **Cache Rules `browser_ttl` Mode**: Check CDN cache rulesets for `browser_ttl.mode = "bypass"` paired with `edge_ttl.mode = "override_origin"`; replace `"bypass"` with `"respect_origin"` (unless sensitive private endpoints explicitly match a separate bypass rule) so the Edge does not append `, no-store` to public `200 OK` assets and pages.
7. **Email Authentication DNS (`SPF` / `DKIM` / `DMARC`)**: Probe root and selector records (`dig +short TXT example.com`, `dig +short TXT _dmarc.example.com`, DKIM selector CNAME/TXT records):
   - **SPF completeness**: Verify the `v=spf1 ...` `TXT` record includes **every** active transactional email sender used by backend/CMS services (e.g., `include:amazonses.com`, SendGrid, Postmark, Mailgun alongside MX/relay hosts); missing a sender causes `SPF fail` on verification/reset mail.
   - **DKIM & DMARC presence**: Confirm active DKIM selectors resolve cleanly and `_dmarc.<domain>` `TXT` exists (`v=DMARC1; p=none; ...` minimum before tightening to `quarantine`/`reject`), while pruning stale verification CNAMEs/selectors from retired providers. Missing `_dmarc` plus incomplete SPF pushes transactional email directly into Spam.

## 6. Deferred Media Upload Architecture (Client Performance & Cost)
- **Pattern**: File pickers in post/comment composers calling `uploadOnSelect: true` immediately upon choosing files upload orphaned binaries to S3/R2 when users cancel, edit, or get rate-limited.
- **Check**: Trace **every** composer/hook calling `useComposerAttachments` (including secondary dashboards like `account-dashboard/hooks/use-create-post.ts` and `use-edit-post.ts`!) and verify `uploadOnSelect` defaults to `false` with `uploadPending()` executed only on form submit, aborting cleanly if upload fails.
