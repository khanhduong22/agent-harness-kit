# Pillar 6: UX, Forms, i18n & Transactional Comms (`10 / 100 pts`)

Use this playbook to uncover user-facing friction, broken menus, mixed-language responses, and email spam triggers often overlooked in pure backend/security audits. Pair with [`frontend-ui-engineering`](../../frontend-ui-engineering/SKILL.md) ([interface-review](../../frontend-ui-engineering/references/interface-review/GUIDE.md)).

---

## 1. Auth & Validation UX
- **Placeholder & Demo Copy Audit**: Scan `messages/*.json`, `src/`, and `locales/` for leaked dev placeholders (`placeholder@example.com`, `lorem ipsum`, `test@test.com`, `TODO`).
- **Blur-Only Form Validation Trap**:
  - Inspect React Hook Form (`useForm`) / Formik configs for `mode: "onBlur"` paired with `disabled={!form.formState.isValid}`.
  - **Impact**: Users who fix an invalid email or type a valid value immediately cannot click Submit (and keep seeing stale red error text) until they manually focus out!
  - **Fix**: Use `mode: "onChange"` (or `"onTouched"` + live validation) while guarding visual error styles (`isTouched || isSubmitted || value.length > 0`) so pristine empty inputs never flash red prematurely.
- **FE/BE Min-Length & Whitespace Parity**:
  - Ensure client forms (`draft.trim().length >= MIN`) and backend DTOs (`@Transform(trim)` + `@MinLength(MIN)`) enforce identical trimmed minimums (e.g., `2` chars on comments) so whitespace-only payloads (`"   "`) fail predictably on both sides.

## 2. Plus-Addressing Email Policy (`user+tag@domain.com`)
- **Problem**: Users register `alice+1@gmail.com`, `alice+2@gmail.com` to farm quotas/accounts, OR naive validators break RFC 5322 by rejecting `+` completely.
- **Balanced Policy & Pre-Check**:
  1. **Allow RFC `+tag` for delivery** on initial registration (so mail reaches `alice+work@gmail.com`), and sanitize auto-derived `username` (`+` -> `_`) if usernames forbid `+`.
  2. **Deduplicate canonical aliases on signup**: Strip `+.*` from local-part and normalize `.` in local-part on `gmail.com`/`googlemail.com` (normalizing `googlemail.com` -> `gmail.com`), rejecting duplicate local aliases with a structured error (`EMAIL_ALIAS_TAKEN`).
  3. **DB `unique_email` Trap**: Before enabling global `unique_email: true` in CMS/IdP settings, query `up_users` (`SELECT LOWER(TRIM(email)), COUNT(*) FROM users GROUP BY 1 HAVING COUNT(*) > 1`) — OAuth vs local accounts often already share normalized emails!

## 3. Fake UI Widgets, Dead Links & Header Hierarchy
- **Hardcoded / Dead Cards**: Inspect user menus, pricing drawers, and badges for fake usage numbers (`"7/10 AI credits today"`), non-functional `"Upgrade"` buttons (`onClick` missing), or unimplemented tabs. Either wire real API state or hide the widget cleanly behind a feature flag until billing/quota APIs ship.
- **External vs Internal Navigation Consistency**: Audit menu items across desktop (`UserMenu`) and mobile (`MobileMenuDrawer`) — ensure `"Help & Feedback"` / `"Support"` points consistently to the internal `/support-center` route rather than a stale external landing URL.
- **Header Right-Cluster Hierarchy**: Verify right-aligned header controls follow expected reading/muscle-memory hierarchy (search -> theme -> notifications -> language selector -> profile avatar on the far right).

## 4. Actionable Errors & Cross-Service i18n Consistency
- **Actionable `401` / `403` / `400` States**:
  - Never show dead-end error toasts (`"Session expired"`) inside rich composers/forms without an inline `"Sign in again"` / retry action that preserves unsaved drafts and attachments!
  - Classify `403` (muted, banned, unverified email) distinctly from `401` (expired token) and `400` (field validation).
- **Backend Exception Language Consistency**:
  - Grep service exceptions for mixed Vietnamese/English strings in the same service (`NotFoundException('Không tìm thấy...')` next to `BadRequestException('Invalid...')`).
  - Keep backend exception strings in clean canonical English (with machine-readable error `code`s) and check frontend error regex/code mappers (`resolveErrorMessage`) before changing any text so localized UI translations keep matching!
  - Watch UI test mock traps: if an adapter uses `next-intl`'s `t.has(key)`, guard `typeof t.has === "function"` so test mocks (`() => (k) => k`) don't throw `TypeError`.

## 5. File Upload UX
- **Same-Filename Rejection Trap**: Remove strict filename+size+mtime deduplication blocks when users paste screenshots (`image.png` / `image.jpg` from clipboard) or legitimately attach copies; track attachments by unique client UUID instead.
- **Deferred Upload**: Queue locally on file pick (`uploadOnSelect: false`), render instant local preview, and execute `uploadPending()` only on final submit (aborting submission cleanly if any upload fails).

## 6. Transactional Emails & Verification Links
- **Stock CMS Spam Triggers**: Headless CMS plugins (e.g. Strapi `users-permissions`) store stock `"Administration Panel"` (`no-reply@strapi.io`, `"Account confirmation"`, 3-line unstyled HTML) in `core_store_settings`, overriding `config/plugins.ts` `defaultFrom` and landing straight in Gmail Spam!
  - Fix with an idempotent DB migration branding sender name, `Reply-To`, localized subject, logo, CTA button, and plaintext fallback link.
- **Internal Admin Domain Exposure**: Never expose `https://cms-dev.example.com/api/auth/email-confirmation?confirmation=...` directly in user emails. Override `URL` to point to a lightweight frontend proxy (`https://app.example.com/api/auth/email-confirmation?confirmation=...`) that calls CMS server-to-server (`redirect: "manual"`) and redirects cleanly to `/email-confirmation` (or `?status=invalid`).
