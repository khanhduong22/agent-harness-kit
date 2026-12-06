# Pillar 1: Security, Auth, RBAC & Data Exposure (`30 / 100 pts`)

Use this checklist whenever taking over an API/BFF/CMS codebase. Pair with [`security-and-hardening`](../../security-and-hardening/SKILL.md).

---

## 1. Sibling Admin & Privileged Endpoint Sweep
- **Pattern**: One admin controller checks `RolesGuard`/`AdminGuard`, while sibling admin or trigger controllers only mount `JwtAuthGuard` (allowing any ordinary registered user to invoke admin CRUD or batch jobs).
- **Check**:
  ```bash
  git grep -n "@UseGuards" src/
  git grep -n "@Controller(" src/ | grep -i "admin"
  ```
- **Also inspect**:
  - Background job / cron / alert evaluation endpoints (`POST .../evaluate`, `POST .../sync`) exposed via HTTP without an admin guard or machine HMAC key (especially if accepting override payloads like `overridePrices`).
  - **Service-to-service compatibility trap**: Before locking an admin endpoint with `AdminGuard`, trace internal callers (e.g., CMS webhooks signing an admin service JWT where `req.user.id` is `undefined` but `roles` carries `ADMIN`). Ensure the guard allows valid service-admin tokens without accidentally requiring a user row ID.

## 2. Token Verification Fallbacks & Hardcoded Secrets
- **Fatal anti-pattern**: Wrapping `jwt.verify(token, secret)` in `try/catch` and falling back to `JSON.parse(Buffer.from(token, 'base64url').toString())`, OR signing/verifying with a hardcoded literal fallback (`secret || 'community-secret-token'`).
- **Rule**: Require explicit config secret at startup/call time; verify signature + `exp` + expected `type` claim; throw `401 UnauthorizedException` on any failure. Never fall back to unsigned decoding.
- **No-op handlers**: Check `resetPassword` / `verifyEmail` stubs to verify they actually mutate credentials or throw `501 NotImplementedException` when auth is delegated to an external IdP/CMS.

## 3. Implicit Role Coercion & Magic Owner IDs
- **Anti-pattern**:
  - `const userRole = req.user.role || 'USER'` or `role = 'USER'` default params silently masking broken auth payloads or bypassing strict role checks.
  - Magic fallback user IDs (`resolvedUserId = admin?.id ?? 1676`) assigning created resources to an arbitrary user when caller identity is missing.
- **Fix**: Replace with a fail-closed `requireAuthenticatedRole(user)` helper (only after querying live DB to ensure zero active users have empty/null `roles`) and fail explicitly (`401`/`400`) when creator identity is unresolvable.

## 4. Mass Assignment & Self-Update Privilege Escalation
- **Pattern**: Self-service `PUT /users/:id` or `PATCH /profile` accepting broad DTOs containing `role`, `roles`, `email`, `username`, `isEmailVerified`, `status`, `provider`, or `2FA` fields and spreading `{ ...dto }` straight into Prisma/ORM `update`.
- **Fix**: Reject restricted fields with `403 Forbidden` unless caller is `ADMIN`, and replace `{ ...dto }` spreads with an explicit allowlist mapper (`bio`, `avatar`, `firstName`, `lastName`, etc.).

## 5. Unauthenticated Account Recovery & Cross-Service Auth Bridges
- **Pattern**: Public `POST /users/restore` accepting `{ email, username, password }` while ignoring `password` in the API service.
- **Rule**: Either verify credentials inside the auth/IdP service (`POST /api/auth/restore-account` verifying bcrypt/Argon2 password -> signed admin call to backend API) or require an authenticated recoverable session (`@AllowDeactivated()`). Lock direct restore endpoints behind `AdminGuard`.

## 6. Fresh-Signup JWT Claim Timing Race
- **Pattern**: In architectures where a CMS/IdP manages auth and syncs a downstream `communityUserId` / `profileId` asynchronously or via post-response middleware:
  - Registration issues a JWT **before** the sync middleware attaches `communityUserId`, so the newly signed-up user's very first `POST` hits `401 Invalid bearer token` (`"session expired"`).
- **Verify**: Trace `auth.register` + `auth.callback` end-to-end and confirm `communityUserId` (or tenant claim) is populated *before* JWT signing (or re-issued after sync).

## 7. SSRF & Reflected SVG XSS Proxy Routes
- **Check**:
  ```bash
  git grep -n "fetch(" src/app/api/ src/routes/
  git grep -n "proxy-svg\|fetch-url\|image-proxy" src/
  ```
- **Action**: First count callers across the workspace. If `0` callers exist, **delete the route**. If legitimately used, enforce `https:`-only, domain allowlist, DNS resolution check blocking RFC1918/loopback/`169.254.169.254`, `redirect: "error"`, and strip `<script>`/`on*` handlers (or serve `Content-Security-Policy: sandbox`).

## 8. Public PII Leaks, Secret Exposure & Integer ID Enumeration
- **Audit all public `GET` endpoints** (`/users`, `/users/:id`, `/groups/:id/members`, `/posts`, `/comments`):
  - **Never** use `include: { user: true }` or raw `findMany()` without `select` / strict DTO serialization — these leak `twoFactorSecret`, `twoFactorBackupCodes`, `email`, `phone`, `roles`, `bannedUntil`, and `deletedAt`.
  - **Sequential Integer Enumeration**: Replace exposed sequential `int` IDs on public user endpoints via **dual-read UUID (`publicId`) rollout**:
    1. Add `publicId UUID @unique @default(uuid())` + idempotent backfill migration.
    2. Accept UUID publicly on `GET`/`PUT`/follow/filter params (`authorId`, `userId`); allow numeric `int` lookup **only** for authenticated self or `ADMIN` (return `404` for cross-user/unauthenticated integer lookups).
    3. **Sibling `:targetUserId` trap**: Audit every sub-route (`:groupId/members/:targetUserId`, `:groupId/join-requests/:targetUserId`, `:targetUserId/role`) for `ParseIntPipe` or strict numeric validation that would reject UUIDs once lists return `publicId`.
  - **Draft & Private Group Leaks**:
    - `getByIdOrSlug`: return `404` for `DRAFT`/`ARCHIVED` content unless caller is author or `ADMIN`.
    - `getUserComments`: restrict `?status=DELETED|HIDDEN|ALL` strictly to admins and apply group visibility scopes (`accessibleGroupCommentsCondition`) so comments inside left/private groups are hidden.

## 9. CSP `frame-ancestors` & `X-Frame-Options` Conflicts
- **Trap**: Emitting `Content-Security-Policy: frame-ancestors 'self' https://cms.example.com` globally leaks internal admin CMS domains on public pages AND conflicts with global `X-Frame-Options: DENY` (breaking legitimate CMS previews!).
- **Fix**: Emit `frame-ancestors 'self' ${cmsOrigin}` and omit `X-Frame-Options: DENY` strictly on preview routes (`/(vi|en)?/preview/*`); emit `frame-ancestors 'none'` + `X-Frame-Options: DENY` everywhere else.

## 10. Upload State Guards & Media Probe Integrity
- **State machine TOCTOU**: `completeUpload` must verify `deletedAt IS NULL` and `status === 'PENDING'`, then execute an atomic conditional update (`UPDATE ... WHERE id = $1 AND status = 'PENDING'`) *before* emitting transcode queue jobs so replay attacks cannot DoS workers.
- **Trust-client metadata**: Never persist client-supplied `size` or `duration` as truth. Call object storage `HeadObject` (`contentLength`) on completion, omit hardcoded aspect-ratio/dimensions on `PENDING` records, and fail transcode jobs cleanly if `ffprobe` returns `duration <= 0` (never `Math.round(0) || clientDuration`).
- **Unbounded pagination**: Enforce `@Type(() => Number) @IsInt() @Min(1) @Max(N)` on every query DTO (`perPage`, `limit`, `page`) plus repository-level clamping.
