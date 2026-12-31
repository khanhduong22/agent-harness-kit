---
name: opsx
description: Create an OpenSpec change proposal (proposal.md, design.md, tasks.md, spec deltas) for a new feature or fix, following the repo's Gherkin spec standard. Use when the user wants to start planning a new change, asks for a spec, or invokes /opsx.
---

# OpenSpec Change Proposal

Phase 1 of the SDLC pipeline: `OPENSPEC (/opsx) → PLAN (/plan-sdlc) → BUILD (/build) → VERIFY (/test) → REVIEW (/review) → SHIP (/ship-pr)`.

## Preconditions

1. Confirm the target repo actually uses OpenSpec: `ls openspec/` at the repo root. If it doesn't exist, ask whether to `openspec init` it or skip the openspec layer entirely for this task.
2. Check `openspec list` for an already-active change with an overlapping name or scope. If one exists and isn't yours, isolate into a dedicated branch and worktree (`~/.agent-worktrees/<repo>/<branch-slug>`, see `subagent-worktree-orchestrator`) before proceeding — don't silently start a second change in the same worktree.

## What to produce

Under `openspec/changes/<change-name>/`:

- **`proposal.md`** — `## Why` (the intent) and `## What Changes` (a bullet list of concrete deltas, one per capability/module touched). `## Why` carries the pain, not the diagnosis: a Why that opens with a symbol name (`parseFoo() returns undefined when…`) has described the fix and skipped the problem, and every acceptance criterion derived from it will go green while the user is still stuck. Three things, always:

  - **Who is affected and how** — in user-facing terms, no function or file names. "Editors with more than 10 tags can't reach page 2, so they create duplicates they can't see", not "the pagination parser drops `meta`".
  - **Where it was observed** — the ticket, Slack thread, log, or person that reported it. If there is no source, write `[TBD: Need User Input]` rather than inventing one.
  - **How you'll know the pain is gone** — a user-visible signal, which is never "the tests pass". This is what the `specs/` scenarios must trace back to.
- **`design.md`** — architectural decisions worth recording: a pros/cons table when there were 2+ real options, sequence/flow diagrams (Mermaid) for non-trivial interactions, and concrete interface/contract sketches (type signatures, function shapes) for anything Phase 2 (`/build`) will implement against.
- **`tasks.md`** — bite-sized checklist grouped into phases, each item starting `- [ ]`. This is what `/plan-sdlc` will expand on, and what `/build`/`/ship-pr` check off and validate against. Don't write implementation code here — just the task list.
- **`specs/<capability>/spec.md`** — one file per capability this change touches, using strict Gherkin:

  ```markdown
  ## ADDED REQUIREMENTS   (or MODIFIED REQUIREMENTS / REMOVED REQUIREMENTS)

  ### Requirement: <Title>
  The system SHALL <capability statement>.

  #### Scenario: <Descriptive title>
  - **GIVEN** <initial context>
  - **WHEN** <event / API call>
  - **THEN** <expected outcome>
  - **AND** <additional constraint, optional>
  ```

  For a `MODIFIED` delta, the `### Requirement:` header text must match an existing header in `openspec/specs/<capability>/spec.md` **exactly** — `openspec archive` diffs by header string. Check with `grep -n "^### Requirement" openspec/specs/<capability>/spec.md` before writing the delta, don't invent a merged/renamed title.

## After writing

Run `openspec validate <change-name>` and fix anything it flags before considering this phase done.

## Gate

Per the SDLC pipeline's mandatory stop-between-phases rule: present the proposal and stop for approval before moving to `/plan-sdlc`, unless the user has explicitly asked for an autonomous end-to-end run.
