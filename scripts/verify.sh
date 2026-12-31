#!/usr/bin/env bash
set -euo pipefail

kit_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

bash -n "$kit_root/scripts/install.sh"
bash -n "$kit_root/scripts/update.sh"
bash -n "$kit_root/scripts/sync-upstream.sh"
bash -n "$kit_root/scripts/assert.sh"
bash -n "$kit_root/scripts/check-skill-ownership.sh"
bash -n "$kit_root/scripts/promote-skill.sh"
for hook_script in "$kit_root"/scripts/hooks/*.sh; do
  bash -n "$hook_script"
done
for plugin_bin in "$kit_root"/plugins/*/bin/*; do
  [[ -f "$plugin_bin" ]] || continue
  if head -n 1 "$plugin_bin" | grep -qE '^#!.*(bash|sh)\b'; then
    bash -n "$plugin_bin"
  fi
done
/usr/bin/env python3 -m py_compile \
  "$kit_root/scripts/sync_rules.py" \
  "$kit_root/scripts/rollback.py" \
  "$kit_root/scripts/sync_upstream.py" \
  "$kit_root/scripts/verify.py" \
  "$kit_root/scripts/eval_harness.py" \
  "$kit_root/scripts/worktree-gc.py" \
  "$kit_root/skills/skill-doctor/scripts/env_doctor.py" \
  "$kit_root/skills/skill-doctor/scripts/skill_doctor.py" \
  "$kit_root/profiles/harness/skills/skill-harvester/scripts/harvest_github_skills.py" \
  "$kit_root/skills/frontend-ui-engineering/scripts/audit_design_system.py" \
  "$kit_root/skills/frontend-ui-engineering/scripts/audit_ui_traps.py" \
  "$kit_root/skills/op-audit/scripts/quickscan.py" \
  "$kit_root"/plugins/*/server/*.py
/usr/bin/env python3 "$kit_root/scripts/verify.py" "$@"

if [[ -f "$kit_root/evals/harness_cases.jsonl" ]]; then
  /usr/bin/env python3 "$kit_root/scripts/eval_harness.py" --self-test
fi

if ls "$kit_root"/tests/test_*.py >/dev/null 2>&1; then
  /usr/bin/env python3 -m unittest discover -s "$kit_root/tests" -p "test_*.py"
fi

# Skips silently unless AGENT_HARNESS_WORKSPACE is set, so a machine without the
# workspace checked out still verifies clean.
bash "$kit_root/scripts/check-skill-ownership.sh" "$@"
