---
name: release-prepare
description: "Triggers on '/release-prepare', 'release note', 'chuẩn bị release', 'lên staging', or 'prepare prod release'. Prepare multi-repo releases across develop, staging, and production: audit merge conflicts and DB migrations, promote clean repos to staging (--merge), open unmerged PROD PRs, cut non-destructive RC tags (vYYYY.MM.DD-rc.N), and emit a noise-free release note (Overview, Deploy Order, Repo PR/Tag, Post-Release Check)."
---

# Release Prepare: Multi-Repo Promotion & Noise-Free Release Notes

## Purpose
Standardize multi-repo release preparation (`develop` → `staging` → `production`) and emit a crisp, Slack-ready release note with zero staging noise so reviewers can approve and roll out production safely in the right dependency order.

## When to Use
- `/release-prepare`
- "prepare prod release", "release note", "chuẩn bị release", "lên staging", "tạo release note"
- Multi-service releases where backend/data pipelines must roll out before web/client consumers.

---

## Workflow

### Phase 1: Read-Only Multi-Repo Pre-Flight Audit
Before creating or merging any PR, inspect every target repo in parallel:

```bash
git fetch origin --tags --prune --quiet
git log --oneline origin/production..origin/staging
git log --oneline origin/staging..origin/develop
git merge-tree --write-tree --no-messages origin/staging origin/develop
git merge-tree --write-tree --no-messages origin/production origin/staging
git diff --name-status origin/production..origin/develop | grep -E '(prisma|migration|secret|workflow|deploy)' || true
env -u GITHUB_TOKEN gh pr list --state open --limit 20 --json number,title,headRefName,baseRefName,author,mergeable,url
env -u GITHUB_TOKEN gh release list --limit 5
```

Check:
- **Merge conflicts**: Identify any conflicting files and whether they touch another teammate's commits.
- **Database / manual migrations**: Distinguish auto-run migrations from manual runbooks (e.g., shadow-table swaps, destructive column drops, backfills).
- **Existing release PRs & tags**: Reuse open `staging → production` PRs instead of duplicating them; inspect existing RC tags (`vYYYY.MM.DD-rc.<n>`).
- **Deploy dependency order**: Trace runtime dependencies (e.g., data ingestion/snapshot writer → API reader → web/client).

> **Mandatory Escalation Gate**: Stop and confirm via `ask_question` before mutating if:
> 1. `develop → staging` has merge conflicts touching another teammate's work.
> 2. `staging → production` pulls in DB schema/manual migrations, feature scopes, or targets the user did not explicitly confirm.

---

### Phase 2: Staging Promotion & Silent Verification (When Requested)
Run only for approved, conflict-free repos:

1. Open `develop → staging` PR (`env -u GITHUB_TOKEN gh pr create --base staging --head develop ...`).
2. Wait for any required PR checks (`gh pr checks --watch`).
3. Merge with a **standard merge commit** (`env -u GITHUB_TOKEN gh pr merge <PR> --merge`). **Never squash-merge** long-lived branches (`develop → staging`).
4. Trigger staging deploy workflows (`workflow_dispatch`) and verify live endpoints behind the scenes (HTTP status, cache headers, schema contract, error codes).
5. Keep staging PR links, deploy run IDs, and verification tables **inside the PROD PR body** — **never** clutter the final chat release note with staging chatter.

---

### Phase 3: Unmerged PROD Release PRs & Release Candidate Tags
Always prefix `gh` commands with `env -u GITHUB_TOKEN`.

1. **PROD Release PRs (`staging → production`)**:
   - Open a new `staging → production` PR (or keep the existing open PR) for each repo.
   - Include summary table, migration/manual-runbook notes, verification evidence, rollout order, and post-deploy curl checks in the PR body.
   - **NEVER merge PROD PRs** during `release-prepare`.
2. **Release Candidate Tag Convention (Mandatory)**:
   - **Release Candidates (pre-PROD, targeting `staging`)**: MUST use **`vYYYY.MM.DD-rc.<n>`** (e.g., `v2026.12.31-rc.1`, incrementing `-rc.2`, `-rc.3` if revised for the same target PROD date):
     ```bash
     env -u GITHUB_TOKEN gh release create vYYYY.MM.DD-rc.1 \
       -R <org>/<repo> \
       --target staging \
       --prerelease \
       --latest=false \
       --title "Release Candidate vYYYY.MM.DD-rc.1" \
       --notes "<concise summary + full changelog compare link>"
     ```
   - **Final PROD Releases (after merge to `production`)**: MUST use **`vYYYY.MM.DD`** targeting `production` (`--latest`).
   - **STRICTLY PROHIBITED**: Never create `*-staging-pre*` tags. Never overwrite or delete an existing RC tag — increment `-rc.<n>` instead.
   - Verify every created PR and release tag URL directly from `gh` output.

---

### Phase 4: Strict Noise-Free Release Note Format
Output copy-friendly Markdown **directly in chat** (**NEVER wrap in a triple-backtick code fence**, so clickable links survive pasting into Slack).

Follow this exact structure — default to Vietnamese section labels for VN teams (switch to English if explicitly asked):

```markdown
# Release vYYYY.MM.DD
- **Tổng quan:**
  - <Main feature / key fix #1 — plain language, NO #issue or #PR numbers>
  - <Main feature / key fix #2 — plain language, NO #issue or #PR numbers>
  - <Main feature / key fix #3 — plain language, NO #issue or #PR numbers>

**Thứ tự repo deploy:** <repo-1> -> <repo-2> -> <repo-3>

<repo-1>
- PR: [<org>/<repo-1>#<num>](https://github.com/<org>/<repo-1>/pull/<num>)
- Tag: [vYYYY.MM.DD-rc.1](https://github.com/<org>/<repo-1>/releases/tag/vYYYY.MM.DD-rc.1)

<repo-2>
- PR: [<org>/<repo-2>#<num>](https://github.com/<org>/<repo-2>/pull/<num>)
- Tag: [vYYYY.MM.DD-rc.1](https://github.com/<org>/<repo-2>/releases/tag/vYYYY.MM.DD-rc.1)

**Post-release check:**
- <Only critical, easy-to-forget check NOT already obvious from Tổng quan>
```

#### Strict Output Rules
- **No `#issue` / `#PR` clutter in `Tổng quan`**: Write concise, scannable plain-language bullets of main features and key fixes only. Omit trivial chores, formatting, CI tweaks, lint rules, and internal refactors.
- **Zero staging noise**: NO staging PR links, NO staging deploy run IDs, NO staging verification tables, NO `staging-pre` wording, NO "staging verified" commentary.
- **Per-repo block contains ONLY `- PR:` and `- Tag:`** (referencing the PROD PR and `vYYYY.MM.DD-rc.<n>` RC tag).
- **Minimal, high-signal `Post-release check`**: Do NOT pad or repeat items already stated in `Tổng quan`. List ONLY critical, easy-to-forget checks (rollout ordering dependencies, manual DB/backfill steps, breaking-default checks, critical monitoring). If nothing non-obvious needs watching, keep it to 1–2 short lines or omit the section.
- **Always state `Thứ tự repo deploy`** whenever any repo depends on another repo's schema, snapshot, or API contract.

---

## Guardrails
- **Zero fabricated links or refs**: Every PR and tag URL must come from `gh` / `git` output in the current session.
- **No accidental PROD merges or destructive tag edits**: Always leave PROD PRs open for human review and never force-push or delete active RC/PROD release tags.
- **Preserve unrelated working trees**: Never touch unrelated dirty files or other teammates' open branches.
- **No hardcoded credentials or local home paths**: Never echo secrets from `.env` or embed machine-specific absolute home paths in skill docs or PR bodies.
