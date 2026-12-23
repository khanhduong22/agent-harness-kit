# Security Review Checklist

Companion reference for `security-and-hardening`.

## 1. Authentication, Session & RBAC Boundaries
- [ ] Every protected route/controller verifies both authentication identity and resource-level authorization (no IDOR / missing tenant-scoping `WHERE organizationId = $1`).
- [ ] Session cookies use `HttpOnly`, `Secure`, and `SameSite=Lax` (or `Strict`).
- [ ] JWT validation enforces explicit algorithm whitelisting (`RS256` / `HS256`, never `none`), `exp`, and `iss`.

## 2. Input Validation & Injection Defense
- [ ] All external inputs (`body`, `query`, `params`, `headers`, webhook payloads) are validated against strict runtime schemas (Zod / `class-validator` with `whitelist: true`).
- [ ] Database queries use parameterized statements (`$1`, Prisma/Drizzle typed builders); zero raw string interpolation in SQL or shell commands (`exec` / `spawn`).
- [ ] File uploads validate MIME magic bytes, enforce size limits, and sanitize filenames against path traversal (`../`).

## 3. Secrets, Cryptography & Data Exposure
- [ ] Zero hardcoded API keys, tokens, credentials, or internal IPs in source code, tests, or client bundles (`NEXT_PUBLIC_*` / `VITE_*`).
- [ ] API responses exclude sensitive columns (`passwordHash`, internal tokens, PII) via explicit DTOs or `select` projections.
- [ ] Error handlers return generic safe messages to clients without leaking stack traces or SQL constraint details.

## 4. Runnable Static Checks

Run these checks over the changed source directory (`src` here), not the repository root, so dependencies and build artifacts stay out:

```bash
# Raw HTML sinks (XSS)
grep -rnE --exclude-dir=node_modules 'dangerouslySetInnerHTML|v-html|\.(inner|outer)HTML[[:space:]]*=|insertAdjacentHTML' src
# Dynamic code execution
grep -rnE --exclude-dir=node_modules '(^|[^[:alnum:]_.])eval\(|new Function\(' src
# Credentials in browser storage
grep -rniE --exclude-dir=node_modules '(local|session)Storage.*(token|jwt|auth|bearer)' src
# Hardcoded secrets, and secrets behind client-exposed env prefixes (bundled wherever referenced)
grep -rniE --exclude-dir=node_modules "(api[_-]?key|secret|passw(or)?d|token)[a-z0-9_]*[\"']?[[:space:]]*[:=][[:space:]]*[\"'][^\"']{8,}" src
grep -rnE --exclude-dir=node_modules '(NEXT_PUBLIC|VITE|REACT_APP|EXPO_PUBLIC)_[A-Z0-9_]*(SECRET|PASSWORD|PRIVATE_KEY|TOKEN)' src
```

Read each exit code: **`1` (no match) is a pass**, `0` means hits to triage, and `2` means the check did not run (e.g., wrong path) — report exit `2` as `UNVERIFIED`, never passing. Capture exit codes without piping to `wc -l` (`grep ... src > hits.txt; echo "exit=$?"`), because after a pipe `$?` reflects `wc`. Triage hits for benign test fixtures or non-secret keys like `authReturnUrl`.
