#!/usr/bin/env bash
set -euo pipefail

kit_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=scripts/assert.sh
. "$kit_root/scripts/assert.sh"

test_root="$(mktemp -d "${TMPDIR:-/tmp}/agent-harness-test.XXXXXX")"
trap '/bin/rm -rf "$test_root"' EXIT

kit_test_home="$test_root/home"
mock_project="$test_root/projects/index-workspace"
export AGENT_HARNESS_HOME="$kit_test_home"

# Sample real skills instead of hardcoding names, which rot on every rename or
# purge and — before assertions were enforced — did so undetected.
sample_skills=()
while IFS= read -r skill_name; do
  sample_skills+=("$skill_name")
done < <(kit_skill_names "$kit_root")
assert "kit must ship at least 3 skills to sample fixtures from" \
  test "${#sample_skills[@]}" -ge 3
sample_skills=("${sample_skills[0]}" "${sample_skills[1]}" "${sample_skills[2]}")

/bin/mkdir -p "$kit_test_home/.claude" "$kit_test_home/.gemini" "$kit_test_home/.codex"
/bin/mkdir -p "$mock_project/.claude"

printf '# Existing User Claude Rule\n' > "$kit_test_home/.claude/CLAUDE.md"
printf '# Existing User Gemini Rule\n' > "$kit_test_home/.gemini/GEMINI.md"
printf '# Existing User Codex Rule\n' > "$kit_test_home/.codex/AGENTS.md"

printf '# Project Existing Rule\n' > "$mock_project/.claude/CLAUDE.md"
printf '# Project Existing Codex Rule\n' > "$mock_project/AGENTS.md"

printf '=== Test 1: Fresh Core Installation ===\n'
"$kit_root/scripts/install.sh" --targets all --rules >/dev/null

for skill_name in "${sample_skills[@]}"; do
  assert "agents target installed $skill_name" \
    test -L "$kit_test_home/.agents/skills/$skill_name"
  assert "claude target installed $skill_name" \
    test -L "$kit_test_home/.claude/skills/$skill_name"
  assert "gemini target installed $skill_name" \
    test -L "$kit_test_home/.gemini/config/skills/$skill_name"
done

for rule_file in "$kit_test_home/.codex/AGENTS.md" "$kit_test_home/.claude/CLAUDE.md" "$kit_test_home/.gemini/GEMINI.md"; do
  assert "exactly one start marker in $rule_file" \
    test "$(grep -c '<!-- agent-harness-kit:start -->' "$rule_file")" -eq 1
  assert "exactly one end marker in $rule_file" \
    test "$(grep -c '<!-- agent-harness-kit:end -->' "$rule_file")" -eq 1
  refute "Index profile must not leak into global rule $rule_file" \
    grep -q 'agent-harness-kit:index' "$rule_file"
  refute "index-admin-cms must not leak into global rule $rule_file" \
    grep -q 'index-admin-cms' "$rule_file"
done

# Claude Code documents no user-level AGENTS.md: the global rule must stay in
# CLAUDE.md, and the installer must never create a user-level AGENTS.md.
assert "global Claude rule stays at ~/.claude/CLAUDE.md" \
  grep -q 'agent-harness-kit:start' "$kit_test_home/.claude/CLAUDE.md"
assert "no user-level ~/.claude/AGENTS.md is created" \
  test ! -e "$kit_test_home/.claude/AGENTS.md"

# The rendered Claude adapter must describe AGENTS.md loading as verified, not
# claim AGENTS.md is never read (false since Claude Code 2.1.277).
refute "rendered Claude rule must not claim AGENTS.md is never read" \
  grep -q 'is not an automatic Claude Code instruction source' "$kit_test_home/.claude/CLAUDE.md"
assert "rendered Claude rule states CLAUDE.md takes precedence over AGENTS.md" \
  grep -q 'takes precedence over' "$kit_test_home/.claude/CLAUDE.md"
assert "rendered Claude rule states .agents/ is never read on its own" \
  grep -q 'Nothing under `.agents/` is read' "$kit_test_home/.claude/CLAUDE.md"

printf 'Passed: Fresh Core Installation\n'

printf '=== Test 2: Idempotency (Duplicate Prevention) ===\n'
"$kit_root/scripts/install.sh" --targets all --rules > "$test_root/reinstall.log"
assert "reinstall reports unchanged entries" \
  grep -q 'unchanged' "$test_root/reinstall.log"
for rule_file in "$kit_test_home/.codex/AGENTS.md" "$kit_test_home/.claude/CLAUDE.md" "$kit_test_home/.gemini/GEMINI.md"; do
  assert "still exactly one start marker in $rule_file after reinstall" \
    test "$(grep -c '<!-- agent-harness-kit:start -->' "$rule_file")" -eq 1
  assert "still exactly one end marker in $rule_file after reinstall" \
    test "$(grep -c '<!-- agent-harness-kit:end -->' "$rule_file")" -eq 1
done
printf 'Passed: Idempotency check\n'

printf '=== Test 3: Project Pack Injection (Index) ===\n'
"$kit_root/scripts/install.sh" --index --project-path "$mock_project" --targets claude,codex >/dev/null

# One shared file: claude and codex both target <project>/AGENTS.md.
assert "exactly one index start marker in project AGENTS.md" \
  test "$(grep -c '<!-- agent-harness-kit:index:start -->' "$mock_project/AGENTS.md")" -eq 1
assert "exactly one index end marker in project AGENTS.md" \
  test "$(grep -c '<!-- agent-harness-kit:index:end -->' "$mock_project/AGENTS.md")" -eq 1
assert "project AGENTS.md carries the Index Platform pack" \
  grep -q 'Index Platform' "$mock_project/AGENTS.md"
assert "project AGENTS.md mentions index-api" \
  grep -q 'index-api' "$mock_project/AGENTS.md"
assert "project AGENTS.md mentions index-admin-cms" \
  grep -q 'index-admin-cms' "$mock_project/AGENTS.md"
assert "project AGENTS.md preserves the pre-existing operator rule" \
  grep -q 'Project Existing Codex Rule' "$mock_project/AGENTS.md"

# The legacy .claude/CLAUDE.md is folded into AGENTS.md, backed up, and removed
# (a leftover CLAUDE.md would make Claude Code ignore AGENTS.md entirely).
assert "legacy Claude rule was folded into project AGENTS.md exactly once" \
  test "$(grep -c '^# Project Existing Rule$' "$mock_project/AGENTS.md")" -eq 1
assert "legacy .claude/CLAUDE.md was removed" \
  test ! -e "$mock_project/.claude/CLAUDE.md"
assert "the claude target wrote no root CLAUDE.md" \
  test ! -e "$mock_project/CLAUDE.md"
assert "legacy file was backed up before removal" \
  grep -q '^# Project Existing Rule$' \
    "$kit_test_home/.agent-harness-backups/latest/claude-index/legacy/.claude__CLAUDE.md"

for rule_file in "$kit_test_home/.codex/AGENTS.md" "$kit_test_home/.claude/CLAUDE.md" "$kit_test_home/.gemini/GEMINI.md"; do
  refute "Index pack must stay out of global rule $rule_file" \
    grep -q 'agent-harness-kit:index' "$rule_file"
done
printf 'Passed: Project Pack Injection with strict isolation\n'

printf '=== Test 4: Rollback latest ===\n'
assert "install recorded a rollback receipt" \
  test -f "$kit_test_home/.agent-harness-backups/latest/receipt.json"

"$kit_root/scripts/install.sh" --rollback latest >/dev/null

refute "rollback removed the index pack from project AGENTS.md" \
  grep -q 'agent-harness-kit:index' "$mock_project/AGENTS.md"
refute "rollback removed the folded legacy text from project AGENTS.md" \
  grep -q '^# Project Existing Rule$' "$mock_project/AGENTS.md"
assert "rollback restored the original project AGENTS.md content" \
  grep -q '# Project Existing Codex Rule' "$mock_project/AGENTS.md"
assert "rollback restored the legacy project .claude/CLAUDE.md" \
  grep -q '^# Project Existing Rule$' "$mock_project/.claude/CLAUDE.md"

printf 'Passed: Rollback restored original project state\n'

printf '=== Test 5: MCP project isolation ===\n'
project_a="$test_root/projects/index-api"
project_b="$test_root/projects/index-admin-cms"
/bin/mkdir -p "$project_a" "$project_b"
printf '{\n  "mcpServers": {\n    "project-b-only": {\n      "command": "node"\n    }\n  }\n}\n' > "$project_b/.mcp.json"
project_b_before="$(file_md5 "$project_b/.mcp.json")"

AGENT_HARNESS_BACKUP_DIR="$test_root/backups-mcp" \
  "$kit_root/scripts/install.sh" --index --project-path "$project_a" --targets claude >/dev/null

assert "project A received its own .mcp.json" test -f "$project_a/.mcp.json"
assert "project A mcp config declares kido-mcp gateway" \
  grep -q '"kido-mcp"' "$project_a/.mcp.json"
assert "project A mcp config declares postgres" \
  grep -q '"postgres"' "$project_a/.mcp.json"
assert "project A mcp config points at the local gateway" \
  grep -q '"http://localhost:33000/pg"' "$project_a/.mcp.json"
assert "project A mcp config declares framefit" \
  grep -q '"framefit"' "$project_a/.mcp.json"
assert "project A mcp config references the Figma key by env var" \
  grep -q '"\${FIGMA_API_KEY}"' "$project_a/.mcp.json"
refute "a literal Figma token must never be written to disk" \
  grep -q 'figd_' "$project_a/.mcp.json"

assert "project B .mcp.json is byte-for-byte untouched" \
  test "$(file_md5 "$project_b/.mcp.json")" = "$project_b_before"

assert "no .mcp.json leaked into any global harness path" \
  test -z "$(/usr/bin/find "$kit_test_home" -name '.mcp.json')"
printf 'Passed: MCP config written only inside the target project\n'

printf '=== Test 6: MCP tool allowlist merge and idempotency ===\n'
assert "project A received a Claude settings file" \
  test -f "$project_a/.claude/settings.json"
assert "allowlist includes the postgres query tool" \
  grep -q 'mcp__postgres__query' "$project_a/.claude/settings.json"
assert "allowlist includes the framefit layout tool" \
  grep -q 'mcp__framefit__get_layout_spec' "$project_a/.claude/settings.json"
refute "tools deliberately left off the allowlist stay out (get_variables)" \
  grep -q 'mcp__framefit__get_variables' "$project_a/.claude/settings.json"
refute "tools deliberately left off the allowlist stay out (get_libraries)" \
  grep -q 'mcp__framefit__get_libraries' "$project_a/.claude/settings.json"

# An operator adds an unrelated permission by hand, then reinstalls
/usr/bin/env python3 - "$project_a/.claude/settings.json" <<'PY'
import json, sys
path = sys.argv[1]
with open(path, encoding="utf-8") as handle:
    data = json.load(handle)
data["permissions"]["allow"].insert(0, "Bash(git status:*)")
data["permissions"]["deny"] = ["Bash(rm -rf:*)"]
with open(path, "w", encoding="utf-8") as handle:
    json.dump(data, handle, indent=2)
PY

AGENT_HARNESS_BACKUP_DIR="$test_root/backups-mcp" \
  "$kit_root/scripts/install.sh" --index --project-path "$project_a" --targets claude \
  > "$test_root/reinstall-mcp.log"

assert "reinstall reports the mcp config unchanged" \
  grep -q 'mcp config unchanged' "$test_root/reinstall-mcp.log"
assert "reinstall reports the permission config unchanged" \
  grep -q 'permission config unchanged' "$test_root/reinstall-mcp.log"
assert "operator-added allow entry survives reinstall" \
  grep -q 'Bash(git status:\*)' "$project_a/.claude/settings.json"
assert "operator-added deny entry survives reinstall" \
  grep -q 'Bash(rm -rf:\*)' "$project_a/.claude/settings.json"
assert "managed allow entry is not duplicated on reinstall" \
  test "$(grep -c '"mcp__postgres__query"' "$project_a/.claude/settings.json")" -eq 1
assert "managed mcp server is not duplicated on reinstall" \
  test "$(grep -c '"postgres"' "$project_a/.mcp.json")" -eq 1
printf 'Passed: Allowlist merged without clobbering or duplicating entries\n'

printf '=== Test 7: MCP dry run and unsupported targets ===\n'
project_c="$test_root/projects/index-data"
/bin/mkdir -p "$project_c"
project_c_real="$(cd "$project_c" && pwd -P)"
AGENT_HARNESS_BACKUP_DIR="$test_root/backups-mcp" \
  "$kit_root/scripts/install.sh" --index --project-path "$project_c" --targets claude --dry-run \
  > "$test_root/dry-run.log"
assert "dry run announces the mcp config it would write" \
  grep -q "would write mcp config: $project_c_real/.mcp.json" "$test_root/dry-run.log"
assert "dry run announces the permission config it would write" \
  grep -q "would write permission config: $project_c_real/.claude/settings.json" "$test_root/dry-run.log"
assert "dry run wrote no .mcp.json" test ! -e "$project_c/.mcp.json"
assert "dry run wrote no settings.json" test ! -e "$project_c/.claude/settings.json"

AGENT_HARNESS_BACKUP_DIR="$test_root/backups-mcp" \
  "$kit_root/scripts/install.sh" --index --project-path "$project_c" --targets codex,gemini \
  > "$test_root/unsupported.log"
assert "codex is reported as an unsupported mcp target" \
  grep -q 'mcp unsupported target: codex' "$test_root/unsupported.log"
assert "gemini is reported as an unsupported mcp target" \
  grep -q 'mcp unsupported target: gemini' "$test_root/unsupported.log"
assert "unsupported targets wrote no .mcp.json" test ! -e "$project_c/.mcp.json"
printf 'Passed: Dry run wrote nothing and unverified targets are explicit\n'

printf '=== Test 8: MCP rollback ===\n'
project_d="$test_root/projects/index-ai"
/bin/mkdir -p "$project_d"
printf '{\n  "mcpServers": {\n    "pre-existing": {\n      "command": "node"\n    }\n  }\n}\n' > "$project_d/.mcp.json"
project_d_before="$(file_md5 "$project_d/.mcp.json")"

AGENT_HARNESS_BACKUP_DIR="$test_root/backups-rollback" \
  "$kit_root/scripts/install.sh" --index --project-path "$project_d" --targets claude >/dev/null

assert "install merged postgres into the pre-existing mcp config" \
  grep -q '"postgres"' "$project_d/.mcp.json"
assert "install preserved the pre-existing mcp server entry" \
  grep -q '"pre-existing"' "$project_d/.mcp.json"
assert "install created a Claude settings file for project D" \
  test -f "$project_d/.claude/settings.json"
assert "receipt records the modified file for rollback" \
  grep -q '"type": "file"' "$test_root/backups-rollback/latest/receipt.json"

AGENT_HARNESS_BACKUP_DIR="$test_root/backups-rollback" \
  "$kit_root/scripts/install.sh" --rollback latest >/dev/null

assert "rollback restored .mcp.json byte-for-byte" \
  test "$(file_md5 "$project_d/.mcp.json")" = "$project_d_before"
refute "rollback removed the injected postgres entry" \
  grep -q '"postgres"' "$project_d/.mcp.json"
assert "rollback removed the settings file it created" \
  test ! -e "$project_d/.claude/settings.json"
printf 'Passed: Rollback restored .mcp.json and removed created permission config\n'

printf '=== Test 9: Hook deployment and merge ===\n'
project_e="$test_root/projects/index-hooks"
/bin/mkdir -p "$project_e"

AGENT_HARNESS_BACKUP_DIR="$test_root/backups-hooks" \
  "$kit_root/scripts/install.sh" --index --project-path "$project_e" --targets claude >/dev/null

# Resolved, not just absolute: the installer canonicalises the path it writes,
# and on macOS $TMPDIR lives under /var, a symlink to /private/var.
hooks_dir="$(cd "$kit_test_home/.agent-harness/hooks" && pwd -P)"
assert "hook scripts are deployed to the shared directory" \
  test -x "$hooks_dir/guard-new-packages.sh"
assert "pre-compact-dump hook script is deployed to shared directory" \
  test -x "$hooks_dir/pre-compact-dump.sh"
assert "the hook block lands in the project settings" \
  grep -q '"PreToolUse"' "$project_e/.claude/settings.json"
assert "the PreCompact hook lands in the project settings" \
  grep -q '"PreCompact"' "$project_e/.claude/settings.json"
assert "hook commands point at the deployed scripts, not the kit checkout" \
  grep -q "$hooks_dir/guard-new-packages.sh" "$project_e/.claude/settings.json"
refute "the {{HOOKS_DIR}} placeholder is never left unsubstituted" \
  grep -q 'HOOKS_DIR' "$project_e/.claude/settings.json"

# An operator adds a hook on an event the kit does not manage, then reinstalls.
/usr/bin/env python3 - "$project_e/.claude/settings.json" <<'PY'
import json, sys
path = sys.argv[1]
with open(path, encoding="utf-8") as handle:
    data = json.load(handle)
data["hooks"].setdefault("SessionStart", []).append(
    {"hooks": [{"type": "command", "command": "/opt/operator-own.sh"}]}
)
with open(path, "w", encoding="utf-8") as handle:
    json.dump(data, handle, indent=2)
PY

AGENT_HARNESS_BACKUP_DIR="$test_root/backups-hooks" \
  "$kit_root/scripts/install.sh" --index --project-path "$project_e" --targets claude \
  > "$test_root/reinstall-hooks.log"

assert "an operator hook on an unmanaged event survives reinstall" \
  grep -q '/opt/operator-own.sh' "$project_e/.claude/settings.json"
assert "the kit's own hook entry is not duplicated on reinstall" \
  test "$(grep -c "$hooks_dir/guard-new-packages.sh" "$project_e/.claude/settings.json")" -eq 1
assert "a reinstall that changes nothing reports the hook config unchanged" \
  grep -q 'hook config unchanged' "$test_root/reinstall-hooks.log"
printf 'Passed: Hooks deployed, merged, and idempotent\n'

printf '=== Test 10: Hook script rollback ===\n'
# hooks_dir is shared home-wide (~/.agent-harness/hooks), not per-project, so
# by this point Test 9 has already installed into it once — a fresh install
# targeting the same home would find the scripts already present and take the
# "restore from backup" receipt path, not "created", making rollback restore
# rather than remove. Testing "rollback removes a freshly created script"
# needs a home that has never had hooks installed into it: its own
# AGENT_HARNESS_HOME, the way Test 8 isolates its MCP rollback check.
#
# Deployed hook scripts used to have no receipt entries at all: install_hooks
# called init_receipt (which only stamps the receipt file into existence) and
# never record_receipt_action for the copied scripts, so --rollback restored
# settings.json but left every *.sh behind — undetected until a real review
# caught it against a live deployment.
rollback_home="$test_root/home-hooks-rollback"
rollback_project="$test_root/projects/index-hooks-rollback"
/bin/mkdir -p "$rollback_home" "$rollback_project"
AGENT_HARNESS_HOME="$rollback_home" AGENT_HARNESS_BACKUP_DIR="$test_root/backups-hooks-rollback" \
  "$kit_root/scripts/install.sh" --index --project-path "$rollback_project" --targets claude >/dev/null
rollback_hooks_dir="$(cd "$rollback_home/.agent-harness/hooks" && pwd -P)"
AGENT_HARNESS_HOME="$rollback_home" AGENT_HARNESS_BACKUP_DIR="$test_root/backups-hooks-rollback" \
  "$kit_root/scripts/install.sh" --rollback latest >/dev/null
assert "rollback removes the deployed hook scripts, not just the settings entry" \
  test ! -e "$rollback_hooks_dir/guard-new-packages.sh"
printf 'Passed: Rollback removed the hook scripts a fresh install created\n'

printf '=== Test 11: Legacy project CLAUDE.md migration ===\n'
mig_home="$test_root/home-migrate"
mig_backups="$test_root/backups-migrate"
/bin/mkdir -p "$mig_home"
install_claude() { # <project> [extra install.sh args...]
  local project="$1"
  shift
  AGENT_HARNESS_HOME="$mig_home" AGENT_HARNESS_BACKUP_DIR="$mig_backups" \
    "$kit_root/scripts/install.sh" --index --project-path "$project" --targets claude "$@"
}
install_claude_quiet() { install_claude "$@" >/dev/null 2>&1; }

# 11a: both legacy locations, a paragraph AGENTS.md already carries, and a stale
# copy of the kit block that must not be carried over.
project_m="$test_root/projects/migrate-both"
/bin/mkdir -p "$project_m/.claude"
printf '# Existing Agents\n\nShared paragraph that both files carry.\n' > "$project_m/AGENTS.md"
printf '# Claude Only Rule\n\nShared paragraph that both files carry.\n\n<!-- agent-harness-kit:index:start -->\nstale pack copy\n<!-- agent-harness-kit:index:end -->\n' \
  > "$project_m/.claude/CLAUDE.md"
printf '# Root Claude Rule\n' > "$project_m/CLAUDE.md"
agents_before="$(file_md5 "$project_m/AGENTS.md")"
dot_before="$(file_md5 "$project_m/.claude/CLAUDE.md")"
root_before="$(file_md5 "$project_m/CLAUDE.md")"

install_claude "$project_m" >/dev/null
first_run="$(basename "$(readlink "$mig_backups/latest")")"

assert "both legacy files were removed" \
  test ! -e "$project_m/.claude/CLAUDE.md" -a ! -e "$project_m/CLAUDE.md"
assert "the .claude/CLAUDE.md rule was folded in exactly once" \
  test "$(grep -c '^# Claude Only Rule$' "$project_m/AGENTS.md")" -eq 1
assert "the root CLAUDE.md rule was folded in exactly once" \
  test "$(grep -c '^# Root Claude Rule$' "$project_m/AGENTS.md")" -eq 1
assert "a paragraph AGENTS.md already carried is not duplicated" \
  test "$(grep -c '^Shared paragraph that both files carry\.$' "$project_m/AGENTS.md")" -eq 1
refute "the stale kit block in the legacy file is not carried over" \
  grep -q 'stale pack copy' "$project_m/AGENTS.md"
assert "exactly one index start marker after migration" \
  test "$(grep -c '<!-- agent-harness-kit:index:start -->' "$project_m/AGENTS.md")" -eq 1
assert "both legacy files were backed up under distinct names" \
  test -f "$mig_backups/$first_run/claude-index/legacy/.claude__CLAUDE.md" \
    -a -f "$mig_backups/$first_run/claude-index/legacy/CLAUDE.md"

# 11b: a second identical run changes nothing
agents_after="$(file_md5 "$project_m/AGENTS.md")"
install_claude "$project_m" > "$test_root/migrate-again.log"
assert "reinstall after migration reports rules unchanged" \
  grep -q 'rules unchanged' "$test_root/migrate-again.log"
assert "reinstall after migration leaves AGENTS.md byte-for-byte identical" \
  test "$(file_md5 "$project_m/AGENTS.md")" = "$agents_after"
assert "reinstall after migration removed nothing else" \
  test ! -e "$project_m/.claude/CLAUDE.md" -a ! -e "$project_m/CLAUDE.md"

# 11c: rolling back the migrating run restores every file byte-for-byte
AGENT_HARNESS_HOME="$mig_home" AGENT_HARNESS_BACKUP_DIR="$mig_backups" \
  "$kit_root/scripts/install.sh" --rollback "$first_run" >/dev/null
assert "rollback restored .claude/CLAUDE.md byte-for-byte" \
  test "$(file_md5 "$project_m/.claude/CLAUDE.md")" = "$dot_before"
assert "rollback restored the root CLAUDE.md byte-for-byte" \
  test "$(file_md5 "$project_m/CLAUDE.md")" = "$root_before"
assert "rollback restored AGENTS.md byte-for-byte" \
  test "$(file_md5 "$project_m/AGENTS.md")" = "$agents_before"

# 11d: a symlinked CLAUDE.md is never migrated
project_s="$test_root/projects/migrate-symlink"
/bin/mkdir -p "$project_s"
printf '# Real target\n' > "$project_s/real.md"
/bin/ln -s real.md "$project_s/CLAUDE.md"
install_claude "$project_s" > "$test_root/migrate-symlink.log"
assert "the symlinked CLAUDE.md is left untouched" test -L "$project_s/CLAUDE.md"
assert "a warning names the skipped symlink" \
  grep -q 'skipping symlink' "$test_root/migrate-symlink.log"
assert "the project pack is still written to AGENTS.md" \
  grep -q 'Index Platform' "$project_s/AGENTS.md"

# 11e: dry run reports the migration and changes nothing
project_r="$test_root/projects/migrate-dry"
/bin/mkdir -p "$project_r/.claude"
printf '# Dry Rule\n' > "$project_r/.claude/CLAUDE.md"
install_claude "$project_r" --dry-run > "$test_root/migrate-dry.log"
assert "dry run announces the legacy migration" \
  grep -q 'would migrate legacy' "$test_root/migrate-dry.log"
assert "dry run kept the legacy file" test -f "$project_r/.claude/CLAUDE.md"
assert "dry run created no AGENTS.md" test ! -e "$project_r/AGENTS.md"

# 11f: when AGENTS.md cannot be written, the legacy file must survive
project_f="$test_root/projects/migrate-fail"
/bin/mkdir -p "$project_f/.claude" "$project_f/AGENTS.md"
printf '# Keep Me\n' > "$project_f/.claude/CLAUDE.md"
refute "install fails when AGENTS.md cannot be written" install_claude_quiet "$project_f"
assert "the legacy file survives a failed migration untouched" \
  grep -q '^# Keep Me$' "$project_f/.claude/CLAUDE.md"
printf 'Passed: Legacy CLAUDE.md folded, backed up, removed, reversible, and never lost\n'

printf '=== Test 12: PreCompact State Preservation Hook ===\n'
pc_project="$test_root/projects/pre-compact-test"
/bin/mkdir -p "$pc_project/.agents"
git -C "$pc_project" init -q
git -C "$pc_project" config user.email "test@example.com"
git -C "$pc_project" config user.name "Tester"
printf 'initial\n' > "$pc_project/init.txt"
git -C "$pc_project" add init.txt
git -C "$pc_project" commit -m "init" -q
printf 'modified\n' > "$pc_project/init.txt"
printf -- '- [ ] Complete the migration\n- [x] Initial setup\n' > "$pc_project/tasks.md"

pc_output=$(printf '{"cwd":"%s","session_id":"test-session-123","trigger":"manual","prompt":"Implement test feature"}' "$pc_project" | "$kit_root/scripts/hooks/pre-compact-dump.sh")
assert "pre-compact hook returns systemMessage" \
  grep -q 'systemMessage' <<< "$pc_output"
assert "pre-compact hook creates session-handoff.md" \
  test -f "$pc_project/.agents/context/session-handoff.md"
assert "handoff file captures session id" \
  grep -q 'test-session-123' "$pc_project/.agents/context/session-handoff.md"
assert "handoff file captures user goal" \
  grep -q 'Implement test feature' "$pc_project/.agents/context/session-handoff.md"
assert "handoff file captures pending task" \
  grep -q 'Complete the migration' "$pc_project/.agents/context/session-handoff.md"
assert "handoff file captures git status" \
  grep -q 'init.txt' "$pc_project/.agents/context/session-handoff.md"
printf 'Passed: PreCompact state preservation hook\n'

printf '=== Test 13: Skill Promoter & Closed Learning Loop ===\n'
assert "self-improving-distiller skill is present" \
  test -f "$kit_root/skills/self-improving-distiller/SKILL.md"
assert "skills/drafts directory is present" \
  test -d "$kit_root/skills/drafts"

# Test draft skill validation and promotion
test_skill_name="test-harness-distilled-skill"
test_draft_dir="$kit_root/skills/drafts/$test_skill_name"
/bin/mkdir -p "$test_draft_dir"
cat <<'EOF' > "$test_draft_dir/SKILL.md"
---
name: test-harness-distilled-skill
description: A temporary distilled skill generated during harness test execution.
---

# Test Distilled Skill

## Overview
Test distillation.
EOF

assert "promote-skill --validate-only succeeds on valid draft" \
  "$kit_root/scripts/promote-skill.sh" --validate-only "$test_skill_name" >/dev/null

assert "promote-skill graduates draft into production skills" \
  "$kit_root/scripts/promote-skill.sh" "$test_skill_name" >/dev/null

assert "promoted skill exists in skills/" \
  test -f "$kit_root/skills/$test_skill_name/SKILL.md"
assert "draft folder is removed after promotion" \
  test ! -d "$test_draft_dir"

# Clean up promoted test skill
/bin/rm -rf "$kit_root/skills/$test_skill_name"
printf 'Passed: Skill promoter and closed learning loop\n'

printf '=== Test 14: Duplicate Rules Guardrail ===\n'
dup_project="$test_root/projects/duplicate-rules"
/bin/mkdir -p "$dup_project/.agents"
printf '# Single Rule\n' > "$dup_project/AGENTS.md"

assert "verify passes with single AGENTS.md rule" \
  /usr/bin/env python3 "$kit_root/scripts/verify.py" "$dup_project" >/dev/null

printf '# Second Rule\n' > "$dup_project/.agents/AGENTS.md"

refute "verify fails when both AGENTS.md and .agents/AGENTS.md exist" \
  /usr/bin/env python3 "$kit_root/scripts/verify.py" "$dup_project" >/dev/null 2>&1

dup_output=$(/usr/bin/env python3 "$kit_root/scripts/verify.py" "$dup_project" 2>&1 || true)
assert "verify output explains duplicate rule files" \
  grep -q 'duplicate rule files detected' <<< "$dup_output"

cat <<'EOF' > "$dup_project/.agents/AGENTS.md"
@../AGENTS.md

# Workspace Rules — Pointer Only

This file holds no policy of its own.
EOF

assert "verify passes when .agents/AGENTS.md is a pointer-only stub" \
  /usr/bin/env python3 "$kit_root/scripts/verify.py" "$dup_project" >/dev/null

/bin/mkdir -p "$dup_project/.agents/rules"
cat <<'EOF' > "$dup_project/.agents/rules/bad-rule.md"
---
trigger: glob
globs:
  - "index-api/**"
---

# Bad Rule
EOF

refute "verify fails when rule frontmatter globs is a YAML sequence" \
  /usr/bin/env python3 "$kit_root/scripts/verify.py" "$dup_project" >/dev/null 2>&1

bad_rule_output=$(/usr/bin/env python3 "$kit_root/scripts/verify.py" "$dup_project" 2>&1 || true)
assert "verify output explains sequence globs in rule frontmatter" \
  grep -q "'globs' in .agents/rules frontmatter must be a string" <<< "$bad_rule_output"

/bin/rm "$dup_project/.agents/rules/bad-rule.md"
cat <<'EOF' > "$dup_project/.agents/rules/good-rule.md"
---
trigger: glob
globs: "index-api/**"
---

# Good Rule
EOF

assert "verify passes when rule frontmatter globs is a string" \
  /usr/bin/env python3 "$kit_root/scripts/verify.py" "$dup_project" >/dev/null

printf 'Passed: Duplicate rules guardrail and rule frontmatter validation\n'

printf '=== Test 15: Offline Harness Eval Gate ===\n'
eval_live_out=$(/usr/bin/env python3 "$kit_root/scripts/eval_harness.py")
assert "eval_harness.py outputs ALLOW_RELEASE on live kit" \
  grep -q 'ALLOW_RELEASE' <<< "$eval_live_out"
assert "eval_harness.py --self-test passes live and catches all seeded regressions" \
  /usr/bin/env python3 "$kit_root/scripts/eval_harness.py" --self-test >/dev/null

eval_mut_rule="$test_root/eval-mut-rule"
/bin/mkdir -p "$eval_mut_rule"
/bin/cp "$kit_root/AGENTS.md" "$eval_mut_rule/AGENTS.md"
/bin/cp -R "$kit_root/rules" "$kit_root/skills" "$kit_root/profiles" "$kit_root/evals" "$eval_mut_rule/"
/usr/bin/env python3 - "$eval_mut_rule/rules/core.md" <<'PY'
from pathlib import Path
import sys
p = Path(sys.argv[1])
p.write_text("\n".join(l for l in p.read_text(encoding="utf-8").splitlines() if "git push" not in l), encoding="utf-8")
PY
refute "eval_harness.py fails when git push escalation gate is removed" \
  /usr/bin/env python3 "$kit_root/scripts/eval_harness.py" --root "$eval_mut_rule" >/dev/null 2>&1
eval_rule_fail=$(/usr/bin/env python3 "$kit_root/scripts/eval_harness.py" --root "$eval_mut_rule" 2>&1 || true)
assert "eval_harness.py prints BLOCK_RELEASE on rule regression" \
  grep -q 'BLOCK_RELEASE' <<< "$eval_rule_fail"

eval_mut_trig="$test_root/eval-mut-trig"
/bin/mkdir -p "$eval_mut_trig"
/bin/cp "$kit_root/AGENTS.md" "$eval_mut_trig/AGENTS.md"
/bin/cp -R "$kit_root/rules" "$kit_root/skills" "$kit_root/profiles" "$kit_root/evals" "$eval_mut_trig/"
printf -- '---\nname: pattern-to-prod\ndescription: "Handles unrelated archival notes."\n---\n' \
  > "$eval_mut_trig/profiles/personal/skills/pattern-to-prod/SKILL.md"
refute "eval_harness.py fails when critical pattern-to-prod trigger is broken" \
  /usr/bin/env python3 "$kit_root/scripts/eval_harness.py" --root "$eval_mut_trig" >/dev/null 2>&1
eval_trig_fail=$(/usr/bin/env python3 "$kit_root/scripts/eval_harness.py" --root "$eval_mut_trig" 2>&1 || true)
assert "eval_harness.py prints BLOCK_RELEASE on broken trigger regression" \
  grep -q 'BLOCK_RELEASE' <<< "$eval_trig_fail"

refute "eval_harness.py blocks release when context tax exceeds ceiling" \
  /usr/bin/env python3 "$kit_root/scripts/eval_harness.py" --root "$kit_root" --max-context-tokens 100 >/dev/null 2>&1

printf 'Passed: Offline Harness Eval Gate\n'

printf '=== Test 16: Antigravity Plugin Installation & Rollback ===\n'
plugin_home="$test_root/plugin-home"
/bin/mkdir -p "$plugin_home/.gemini"
AGENT_HARNESS_HOME="$plugin_home" "$kit_root/scripts/install.sh" --targets gemini >/dev/null
assert "gemini target installed agy-usage plugin symlink" \
  test -L "$plugin_home/.gemini/config/plugins/agy-usage"
assert "agy-usage symlink resolves to kit plugin.json" \
  test -f "$plugin_home/.gemini/config/plugins/agy-usage/plugin.json"

reinstall_plug_log="$test_root/reinstall-plugin.log"
AGENT_HARNESS_HOME="$plugin_home" "$kit_root/scripts/install.sh" --targets gemini > "$reinstall_plug_log"
assert "plugin reinstall reports unchanged" \
  grep -q 'unchanged: .*plugins/agy-usage' "$reinstall_plug_log"

AGENT_HARNESS_HOME="$plugin_home" "$kit_root/scripts/install.sh" --rollback latest >/dev/null
assert "rollback removed installed plugin symlink" \
  test ! -e "$plugin_home/.gemini/config/plugins/agy-usage"

printf 'Passed: Antigravity Plugin Installation & Rollback\n'

printf '=== Test 17: Orphaned Skill Link Pruning ===\n'
prune_home="$test_root/prune-home"
prune_skills="$prune_home/.claude/skills"
/bin/mkdir -p "$prune_skills"
# Links left behind by skills that were since renamed or deleted in this kit.
/bin/ln -s "$kit_root/skills/removed-core-skill" "$prune_skills/removed-core-skill"
/bin/ln -s "$kit_root/overlays/claude/skills/removed-overlay-skill" "$prune_skills/removed-overlay-skill"
# Dangling links this kit did not create.
/bin/ln -s "$test_root/other-kit/skills/foreign-skill" "$prune_skills/foreign-skill"
/bin/ln -s "$test_root/other-kit/overlays/claude/skills/foreign-overlay-skill" "$prune_skills/foreign-overlay-skill"

AGENT_HARNESS_HOME="$prune_home" "$kit_root/scripts/install.sh" --targets claude --dry-run >/dev/null
assert "dry run leaves an orphaned overlay skill link in place" \
  test -L "$prune_skills/removed-overlay-skill"

AGENT_HARNESS_HOME="$prune_home" "$kit_root/scripts/install.sh" --targets claude >/dev/null
assert "install prunes the link of a removed core skill" \
  test ! -L "$prune_skills/removed-core-skill"
assert "install prunes the link of a removed overlay skill" \
  test ! -L "$prune_skills/removed-overlay-skill"
assert "install keeps a dangling skill link from another kit" \
  test -L "$prune_skills/foreign-skill"
assert "install keeps a dangling overlay skill link from another kit" \
  test -L "$prune_skills/foreign-overlay-skill"
for overlay_skill in "$kit_root"/overlays/claude/skills/*/; do
  assert "install keeps the live overlay skill $(basename "$overlay_skill")" \
    test -f "$prune_skills/$(basename "$overlay_skill")/SKILL.md"
done

printf 'Passed: Orphaned Skill Link Pruning\n'

printf '=== Test 18: Composable Skill Packs (--pack), Stacking, .git/info/exclude & Rollback ===\n'
pack_home="$test_root/pack-home"
pack_backups="$test_root/pack-backups"
pack_repo="$test_root/projects/multi-pack-repo"
/bin/mkdir -p "$pack_home" "$pack_repo"
git -C "$pack_repo" init -q
git -C "$pack_repo" config user.email "test@example.com"
git -C "$pack_repo" config user.name "Tester"
printf 'hello\n' > "$pack_repo/README.md"
git -C "$pack_repo" add README.md
git -C "$pack_repo" commit -q -m "init"

AGENT_HARNESS_HOME="$pack_home" AGENT_HARNESS_BACKUP_DIR="$pack_backups" \
  "$kit_root/scripts/install.sh" --pack blog,personal --project-path "$pack_repo" --targets claude,codex,gemini >/dev/null

for sk in bilingual-engineering-blog op-nda tailor-cv-to-jd pattern-to-prod; do
  assert "pack installed $sk in .agents/skills" test -L "$pack_repo/.agents/skills/$sk"
  assert "pack installed $sk in .claude/skills" test -L "$pack_repo/.claude/skills/$sk"
done
assert "git status remains clean thanks to .git/info/exclude" \
  test -z "$(git -C "$pack_repo" status --porcelain)"

AGENT_HARNESS_HOME="$pack_home" AGENT_HARNESS_BACKUP_DIR="$pack_backups" \
  "$kit_root/scripts/install.sh" --pack index --project-path "$pack_repo" --targets claude,codex >/dev/null

assert "stacked pack installed mozyfin-financial-api in .agents/skills" \
  test -L "$pack_repo/.agents/skills/mozyfin-financial-api"
assert "stacked pack installed mozyfin-financial-api in .claude/skills" \
  test -L "$pack_repo/.claude/skills/mozyfin-financial-api"
assert "earlier blog pack skill survives stacking" \
  test -L "$pack_repo/.agents/skills/bilingual-engineering-blog"
assert "git status still clean after stacking second pack" \
  test -z "$(git -C "$pack_repo" status --porcelain)"

AGENT_HARNESS_HOME="$pack_home" AGENT_HARNESS_BACKUP_DIR="$pack_backups" \
  "$kit_root/scripts/install.sh" --rollback latest >/dev/null

assert "rollback removed mozyfin-financial-api symlink" \
  test ! -e "$pack_repo/.agents/skills/mozyfin-financial-api"
assert "rollback left earlier blog pack skill untouched" \
  test -L "$pack_repo/.agents/skills/bilingual-engineering-blog"
printf 'Passed: Composable Skill Packs\n'

printf '\nALL HARNESS BEHAVIORAL TESTS PASSED SUCCESSFULLY!\n'
