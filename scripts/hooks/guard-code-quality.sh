#!/usr/bin/env bash
# PostToolUse hook: deterministic code-quality & modularity guard.
# Promotes core code-simplification invariants to 0-token-tax enforcement:
#   1. 400-line God-file ceiling on edited/created source files.
#   2. Banned shortcuts in newly added lines: @ts-ignore, @ts-nocheck,
#      empty catch {}, and unchecked TypeScript `: any` / `as any`.
#
# Supports:
#   - PostToolUse JSON payload on stdin (Claude Code, Codex, Antigravity)
#   - Standalone CLI: guard-code-quality.sh --file <path>
#
# Always fails open (`{}` and exit 0) on parse errors or missing dependencies.

allow() {
  printf '%s\n' '{}'
  exit 0
}

command -v jq >/dev/null 2>&1 || allow

WORKSPACE_DIR=""
TARGET_FILE=""

if [[ "${1:-}" == "--file" ]]; then
  TARGET_FILE="${2:-}"
  WORKSPACE_DIR="$(pwd)"
else
  PAYLOAD=$(cat) || allow
  [[ -n "$PAYLOAD" ]] || allow
  WORKSPACE_DIR=$(printf '%s' "$PAYLOAD" | jq -r '.cwd // .workspacePaths[0] // empty' 2>/dev/null) || allow
  TARGET_FILE=$(printf '%s' "$PAYLOAD" | jq -r '.tool_input.file_path // .toolCall.args.TargetFile // empty' 2>/dev/null) || allow
fi

[[ -n "$TARGET_FILE" ]] || allow

if [[ "$TARGET_FILE" != /* ]]; then
  [[ -n "$WORKSPACE_DIR" ]] || WORKSPACE_DIR="$(pwd)"
  TARGET_FILE="${WORKSPACE_DIR}/${TARGET_FILE}"
fi

[[ -f "$TARGET_FILE" ]] || allow

# Inspect source code extensions only.
case "$TARGET_FILE" in
  *.ts|*.tsx|*.js|*.jsx|*.mjs|*.cjs|*.py|*.go|*.rs|*.java) ;;
  *) allow ;;
esac

# Skip tests, type declarations, generated artifacts, dependencies, and migrations.
case "$TARGET_FILE" in
  *.test.*|*.spec.*|*.d.ts) allow ;;
  */__tests__/*|*/dist/*|*/build/*|*/.next/*|*/node_modules/*|*/migrations/*|*/generated/*|*/coverage/*|*/vendor/*) allow ;;
esac

IS_TS=false
case "$TARGET_FILE" in
  *.ts|*.tsx) IS_TS=true ;;
esac

LINE_COUNT=$(wc -l < "$TARGET_FILE" | tr -d ' ')
FINDINGS=()

if [[ "$LINE_COUNT" -gt 400 ]]; then
  FINDINGS+=("File exceeds 400-line modularity ceiling (${LINE_COUNT} lines) — split into cohesive domain modules.")
fi

# Collect lines to scan: added lines only for tracked git files, full file otherwise.
SCAN_FILE=$(mktemp "${TMPDIR:-/tmp}/guard-cq.XXXXXX") || allow
trap 'rm -f "$SCAN_FILE"' EXIT

FILE_DIR="$(dirname "$TARGET_FILE")"
USED_DIFF=false
if command -v git >/dev/null 2>&1; then
  GIT_ROOT=$(git -C "$FILE_DIR" rev-parse --show-toplevel 2>/dev/null || true)
  if [[ -n "$GIT_ROOT" ]]; then
    if git -C "$GIT_ROOT" ls-files --error-unmatch -- "$TARGET_FILE" >/dev/null 2>&1; then
      git -C "$GIT_ROOT" diff --unified=0 HEAD -- "$TARGET_FILE" 2>/dev/null \
        | sed -n '/^+++/d; s/^+//p' > "$SCAN_FILE" || true
      USED_DIFF=true
    fi
  fi
fi

if [[ "$USED_DIFF" == false ]]; then
  cat "$TARGET_FILE" > "$SCAN_FILE" 2>/dev/null || allow
fi

if [[ -s "$SCAN_FILE" ]]; then
  CHECK_OUTPUT=$(
    IS_TS="$IS_TS" awk '
      {
        line = $0
        trimmed = line
        sub(/^[ \t]+/, "", trimmed)
        # Skip single-line comments and JSDoc/block comment lines.
        if (trimmed ~ /^(\/\/|#|\/\*|\*)/) next
        if (line ~ /@ts-ignore|@ts-nocheck/) ts_ign = 1
        if (line ~ /catch[ \t]*(\([^)]*\))?[ \t]*\{[ \t]*\}/) empty_catch = 1
        if (ENVIRON["IS_TS"] == "true" && line ~ /(:[ \t]*any([^A-Za-z0-9_]|$)|[ \t]as[ \t]+any([^A-Za-z0-9_]|$))/) ts_any = 1
      }
      END {
        if (ts_ign) print "Banned TypeScript directive (@ts-ignore / @ts-nocheck) in added lines."
        if (empty_catch) print "Empty catch {} block detected in added lines — handle or rethrow explicitly."
        if (ts_any) print "Unchecked TypeScript `any` (`: any` or `as any`) detected in added lines."
      }
    ' "$SCAN_FILE"
  )
  while IFS= read -r finding; do
    [[ -n "$finding" ]] && FINDINGS+=("$finding")
  done <<< "$CHECK_OUTPUT"
fi

if [[ "${#FINDINGS[@]}" -eq 0 ]]; then
  allow
fi

REL_PATH="$TARGET_FILE"
if [[ -n "$WORKSPACE_DIR" && "$TARGET_FILE" == "$WORKSPACE_DIR"/* ]]; then
  REL_PATH="${TARGET_FILE#"$WORKSPACE_DIR"/}"
fi

MSG="[guard-code-quality] ${REL_PATH}:"
for f in "${FINDINGS[@]}"; do
  MSG="${MSG}
- ${f}"
done

jq -nc --arg msg "$MSG" '{"systemMessage": $msg}'
exit 0
