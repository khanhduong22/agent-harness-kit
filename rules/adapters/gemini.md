{{CORE_RULES}}

## Gemini and Antigravity compatibility

- Resolve slash workflows through installed skills when available.
- Keep project-specific rules in the workspace instead of expanding this user-level file.

## Antigravity `/swarm` coordinator & worker discipline

- **Coordinator focus**: Delegate edits, builds, tests, and multi-file investigations to swarm workers. Load `swarm_pane` before adding the first workers to maintain `<appData>/brain/<conversation-id>/.system_generated/swarm/plan.json`, add `monitor` when `swarm_monitor` is in the skill list, and never add `narrator` unless explicitly requested by name. End the swarm-creation turn with the exact `open_board` token on its own line.
- **Doorbell addressing**: Every `@mention` wakes that member and costs a turn. Tag only the next peer (`author -> verifier -> @coordinator` on `[done]` or blocker) and cite prior board posts by `#seq` instead of copy-pasting worker output.
- **Board hygiene**: `/swarm` workers talk only on the board, never to the user — never prepend `English Coach` blocks or conversational filler in worker turns or `post_message` posts.
