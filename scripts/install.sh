#!/usr/bin/env bash
set -euo pipefail

kit_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
kit_real_root="$(cd "$kit_root" && pwd -P)"
kit_home_root="${AGENT_HARNESS_HOME:-${HOME}}"
# Absolutize immediately: every downstream path (hooks_dir, receipt
# destinations, backup_root) is derived from this once, at install time. A
# relative AGENT_HARNESS_HOME left unresolved here still writes correctly
# during install, but rollback.py runs as a separate later invocation,
# possibly from a different cwd — the receipt's relative destination then
# resolves against the wrong directory and rollback silently misses its
# target. Lexical only (no `cd`, no symlink resolution) so this works even
# when the directory doesn't exist yet on a fresh install.
case "$kit_home_root" in
  /*) ;;
  *) kit_home_root="$PWD/$kit_home_root" ;;
esac
target_csv="all"
install_mode="symlink"
install_rules=false
rules_mode="merge"
force_conflicts=false
dry_run=false
run_doctor_only=false
install_index=false
pack_csv=""
agents_packs_done=false
project_path=""
rollback_target=""
# WSL2 dual-home: when set, also rsync skills/rules to the Windows host .gemini dir.
# Auto-detected from WSL_DISTRO_NAME + /mnt/c/Users/<user>/.gemini if not overridden.
windows_gemini_home="${WINDOWS_GEMINI_HOME:-}"
# Captured before the option loop below shifts $@ away, and before any
# per-invocation suffixing of backup_stamp: this is the one place the
# original command line still exists in full, and init_receipt (called with
# no arguments, from inside a function) cannot recover it from $* — a bare
# function call's $* is the function's own (empty) positional params, not the
# script's, so a naive "$0 $*" inside init_receipt always records an empty
# argument list regardless of what was actually passed.
original_invocation="$0 $*"
backup_stamp="$(date -u +%Y%m%dT%H%M%SZ)"
backup_dir_base="${AGENT_HARNESS_BACKUP_DIR:-${kit_home_root}/.agent-harness-backups}"
# Second-granularity timestamps collide when install.sh runs more than once
# per second (test_harness.sh does this repeatedly) — two runs would then
# share one backup_root/receipt.json, so a rollback of "latest" restores the
# wrong run's actions, or init_receipt's exists-check silently skips
# reinitializing and the second run's actions get appended onto the first
# run's receipt as if they were one install. Disambiguate by probing for an
# unused suffix rather than adding sub-second precision, which keeps the
# receipt directory name stable and greppable across the common (non-colliding) case.
if [[ -e "${backup_dir_base}/${backup_stamp}" ]]; then
  suffix=1
  while [[ -e "${backup_dir_base}/${backup_stamp}-${suffix}" ]]; do
    suffix=$((suffix + 1))
  done
  backup_stamp="${backup_stamp}-${suffix}"
fi
backup_root="${backup_dir_base}/${backup_stamp}"
receipt_file="${backup_root}/receipt.json"
receipt_initialized=false

usage() {
  /bin/cat <<'EOF'
Usage: ./scripts/install.sh [options]

Options:
  --targets all|codex,claude,gemini,antigravity
  --mode symlink|copy
  --rules       Merge the managed global-rule block
  --rules-mode merge|replace
                Preserve other rule content (merge) or back it up and replace it
  --index       Install the Index project pack (includes --pack index)
  --pack <csv>  Install composable repo-scoped skill packs (e.g. index,blog,personal,harness)
                into <project>/.agents/skills/ and <project>/.claude/skills/ with .git/info/exclude
  --project-path <path>
                Target directory for project-level pack injection (default: $PWD)
  --rollback [latest|<timestamp>]
                Rollback a previous installation run using its receipt
  --force       Back up and replace conflicting skill entries
  --doctor      Run Environment Doctor (/doctor) and Skill Doctor (/skill-doctor)
  --dry-run     Print changes without writing
  --windows-home <path>
                Path to Windows user home (e.g. /mnt/c/Users/<win-user>) for WSL2
                dual-home install. Skills and rules are rsynced there via copy.
                Auto-detected when running in WSL2 and WINDOWS_GEMINI_HOME is set.
  -h, --help
EOF
}

while (($#)); do
  case "$1" in
    --targets)
      target_csv="${2:?--targets requires a value}"
      shift 2
      ;;
    --mode)
      install_mode="${2:?--mode requires a value}"
      shift 2
      ;;
    --rules)
      install_rules=true
      shift
      ;;
    --rules-mode)
      rules_mode="${2:?--rules-mode requires a value}"
      shift 2
      ;;
    --index)
      install_index=true
      shift
      ;;
    --pack)
      pack_csv="${2:?--pack requires a comma-separated value}"
      shift 2
      ;;
    --project-path)
      project_path="${2:?--project-path requires a value}"
      shift 2
      ;;
    --rollback)
      if [[ $# -ge 2 && "$2" != --* ]]; then
        rollback_target="$2"
        shift 2
      else
        rollback_target="latest"
        shift 1
      fi
      ;;
    --force)
      force_conflicts=true
      shift
      ;;
    --doctor)
      run_doctor_only=true
      shift
      ;;
    --dry-run)
      dry_run=true
      shift
      ;;
    --windows-home)
      windows_gemini_home="${2:?--windows-home requires a value}/.gemini"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      printf 'Unknown option: %s\n' "$1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ "$run_doctor_only" == true ]]; then
  /usr/bin/env python3 "$kit_root/skills/skill-doctor/scripts/env_doctor.py" --skills-dir "$kit_root/skills"
  exit $?
fi

if [[ -n "$rollback_target" ]]; then
  backup_base_dir="${AGENT_HARNESS_BACKUP_DIR:-${kit_home_root}/.agent-harness-backups}"
  rollback_args=(
    --backup-root "$backup_base_dir"
    --target "$rollback_target"
  )
  if [[ "$dry_run" == true ]]; then
    rollback_args+=(--dry-run)
  fi
  /usr/bin/env python3 "$kit_root/scripts/rollback.py" "${rollback_args[@]}"
  exit $?
fi

case "$install_mode" in
  symlink|copy) ;;
  *)
    printf 'Unsupported install mode: %s\n' "$install_mode" >&2
    exit 2
    ;;
esac

case "$rules_mode" in
  merge|replace) ;;
  *)
    printf 'Unsupported rules mode: %s\n' "$rules_mode" >&2
    exit 2
    ;;
esac

if [[ "$target_csv" == "all" ]]; then
  target_csv="codex,claude,gemini"
fi

if [[ "$install_index" == true ]]; then
  if [[ -z "$pack_csv" ]]; then
    pack_csv="index"
  elif [[ ",${pack_csv}," != *",index,"* ]]; then
    pack_csv="${pack_csv},index"
  fi
fi

requested_packs=()
if [[ -n "$pack_csv" ]]; then
  project_path="${project_path:-$PWD}"
  if [[ ! -d "$project_path" ]]; then
    printf 'Error: target project directory does not exist: %s\n' "$project_path" >&2
    exit 2
  fi
  project_path="$(cd "$project_path" && pwd)"
  if [[ "$project_path" == "$kit_home_root" ]]; then
    printf 'Error: refusing to inject project pack into HOME: %s\n' "$project_path" >&2
    exit 2
  fi
  if [[ "$install_index" == true && "$project_path" == "$kit_root" ]]; then
    printf 'Error: refusing to inject Index project pack into kit root: %s\n' "$project_path" >&2
    exit 2
  fi
  seen_packs=","
  IFS=',' read -r -a raw_packs <<< "$pack_csv"
  for raw_pack in "${raw_packs[@]}"; do
    raw_pack="${raw_pack//[[:space:]]/}"
    [[ -n "$raw_pack" ]] || continue
    [[ "$seen_packs" == *",${raw_pack},"* ]] && continue
    if [[ ! -d "$kit_root/profiles/${raw_pack}/skills" ]]; then
      printf 'Error: unknown skill pack %s (missing profiles/%s/skills)\n' "$raw_pack" "$raw_pack" >&2
      exit 2
    fi
    seen_packs+="${raw_pack},"
    requested_packs+=("$raw_pack")
  done
fi

init_receipt() {
  if [[ "$dry_run" == true || "$receipt_initialized" == true ]]; then
    return
  fi
  /bin/mkdir -p "$backup_root"
  /usr/bin/env python3 -c '
import json, sys, os
receipt_file, timestamp, cmd = sys.argv[1:4]
if not os.path.exists(receipt_file):
    data = {
        "timestamp": timestamp,
        "command": cmd,
        "actions": []
    }
    with open(receipt_file, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
' "$receipt_file" "$backup_stamp" "$original_invocation"
  
  local backup_base_dir="$(dirname "$backup_root")"
  /bin/ln -sfn "$backup_root" "$backup_base_dir/latest"
  receipt_initialized=true
}

record_receipt_action() {
  local action_type="$1"
  local destination="$2"
  local existed="$3"
  local backup_path="${4:-}"
  if [[ "$dry_run" == true ]]; then
    return
  fi
  /usr/bin/env python3 -c '
import json, sys
receipt_file, action_type, destination, existed, backup_path = sys.argv[1:6]
try:
    with open(receipt_file, "r", encoding="utf-8") as f:
        data = json.load(f)
except Exception:
    data = {"actions": []}
data.setdefault("actions", []).append({
    "type": action_type,
    "destination": destination,
    "existed": existed == "true",
    "backup_path": backup_path if backup_path else None
})
with open(receipt_file, "w", encoding="utf-8") as f:
    json.dump(data, f, indent=2)
' "$receipt_file" "$action_type" "$destination" "$existed" "$backup_path"
}

skill_destination() {
  case "$1" in
    codex|agents) printf '%s\n' "${kit_home_root}/.agents/skills" ;;
    claude) printf '%s\n' "${CLAUDE_CONFIG_DIR:-${kit_home_root}/.claude}/skills" ;;
    gemini|antigravity) printf '%s\n' "${kit_home_root}/.gemini/config/skills" ;;
    *) return 1 ;;
  esac
}

plugin_destination() {
  case "$1" in
    gemini|antigravity) printf '%s\n' "${kit_home_root}/.gemini/config/plugins" ;;
    *) return 1 ;;
  esac
}

rule_destination() {
  case "$1" in
    codex|agents) printf '%s\n' "${CODEX_HOME:-${kit_home_root}/.codex}/AGENTS.md" ;;
    # Stays CLAUDE.md even though *project* rules moved to AGENTS.md: Claude Code
    # documents no user-level AGENTS.md. Tested on 2.1.278 — a ~/.claude/AGENTS.md
    # is not loaded when Claude starts outside $HOME, and only by accident (it is
    # found as the `.claude/AGENTS.md` of an ancestor directory) when it starts
    # under $HOME. Renaming this would silently unload every global rule.
    claude) printf '%s\n' "${CLAUDE_CONFIG_DIR:-${kit_home_root}/.claude}/CLAUDE.md" ;;
    gemini|antigravity) printf '%s\n' "${kit_home_root}/.gemini/GEMINI.md" ;;
    *) return 1 ;;
  esac
}

adapter_name() {
  case "$1" in
    agents) printf 'codex\n' ;;
    antigravity) printf 'gemini\n' ;;
    *) printf '%s\n' "$1" ;;
  esac
}

install_one_skill() {
  local source_skill="$1"
  local destination_root="$2"
  local label="$3"
  local skill_name destination_skill backup_skill current_target existed
  skill_name="${source_skill##*/}"
  destination_skill="${destination_root}/${skill_name}"
  existed=false

  if [[ -L "$destination_skill" ]]; then
    current_target="$(readlink "$destination_skill")"
    if [[ "$install_mode" == "symlink" ]]; then
      if [[ "$current_target" == "$source_skill" ]] || [[ -d "$destination_skill" && "$(cd "$destination_skill" 2>/dev/null && pwd -P)" == "$(cd "$source_skill" && pwd -P)" ]]; then
        printf 'unchanged: %s\n' "$destination_skill"
        return
      fi
    fi
  elif [[ ! -e "$destination_skill" ]]; then
    current_target=""
  fi

  backup_skill=""
  if [[ -e "$destination_skill" || -L "$destination_skill" ]]; then
    existed=true
    if [[ "$force_conflicts" != true ]]; then
      printf 'skipped conflict: %s (use --force to back up and replace)\n' "$destination_skill" >&2
      return
    fi
    backup_skill="${backup_root}/${label}/${skill_name}"
    if [[ "$dry_run" == true ]]; then
      printf 'would back up: %s -> %s\n' "$destination_skill" "$backup_skill"
    else
      init_receipt
      /bin/mkdir -p "$(dirname "$backup_skill")"
      /bin/mv "$destination_skill" "$backup_skill"
      printf 'backed up: %s -> %s\n' "$destination_skill" "$backup_skill"
    fi
  fi

  if [[ "$dry_run" == true ]]; then
    printf 'would install (%s): %s -> %s\n' "$install_mode" "$source_skill" "$destination_skill"
    return
  fi

  init_receipt
  /bin/mkdir -p "$destination_root"
  if [[ "$install_mode" == "symlink" ]]; then
    /bin/ln -s "$source_skill" "$destination_skill"
  else
    /bin/cp -R "$source_skill" "$destination_skill"
  fi
  printf 'installed (%s): %s\n' "$install_mode" "$destination_skill"
  record_receipt_action "symlink" "$destination_skill" "$existed" "$backup_skill"
}

# Remove destination entries this kit installed whose source skill no longer
# exists. Without this, deleting a skill from the kit leaves the deployed link
# behind on every machine that already installed it, and the stale skill keeps
# applying — silently, because nothing reports it.
#
# Only dangling symlinks pointing into this kit are pruned. A real directory is
# never touched: under `--mode copy` a removed skill is indistinguishable from
# one the operator wrote by hand, so copies are left for manual cleanup.
prune_orphan_skills() {
  local destination_root="$1"
  local entry target target_kit_dir target_real_kit
  [[ -d "$destination_root" ]] || return 0
  for entry in "$destination_root"/*; do
    [[ -L "$entry" ]] || continue
    target="$(readlink "$entry")"
    case "$target" in
      # Overlays and profile packs first: their paths also contain /skills/.
      */overlays/*/skills/*) target_kit_dir="${target%/overlays/*}" ;;
      */profiles/*/skills/*) target_kit_dir="${target%/profiles/*}" ;;
      */skills/*) target_kit_dir="${target%/skills/*}" ;;
      */plugins/*) target_kit_dir="${target%/plugins/*}" ;;
      *) continue ;;
    esac
    target_real_kit="$(cd "$target_kit_dir" 2>/dev/null && pwd -P || true)"
    if [[ "$target_kit_dir" != "$kit_root" && "$target_real_kit" != "$kit_real_root" ]]; then
      continue
    fi
    [[ -e "$target" ]] && continue
    if [[ "$dry_run" == true ]]; then
      printf 'would prune orphan: %s -> %s\n' "$entry" "$target"
    else
      /bin/rm -f "$entry"
      printf 'pruned orphan: %s (source no longer in kit)\n' "$entry"
    fi
  done
}

install_target() {
  local target="$1"
  local destination_root adapter destination_rule source_skill overlay_skill
  if ! destination_root="$(skill_destination "$target")"; then
    printf 'Unsupported target: %s\n' "$target" >&2
    exit 2
  fi
  adapter="$(adapter_name "$target")"

  # Core installation does not run skills install if only --index without skills requested,
  # but standard install installs portable common skills
  for source_skill in "$kit_root"/skills/*; do
    [[ -d "$source_skill" && -f "$source_skill/SKILL.md" ]] || continue
    install_one_skill "$source_skill" "$destination_root" "$adapter"
  done

  if [[ -d "$kit_root/overlays/${adapter}/skills" ]]; then
    for overlay_skill in "$kit_root"/overlays/"${adapter}"/skills/*; do
      [[ -d "$overlay_skill" && -f "$overlay_skill/SKILL.md" ]] || continue
      install_one_skill "$overlay_skill" "$destination_root" "${adapter}-overlay"
    done
  fi

  prune_orphan_skills "$destination_root"

  if plugin_dest_root="$(plugin_destination "$target" 2>/dev/null)" && [[ -d "$kit_root/plugins" ]]; then
    local source_plugin
    for source_plugin in "$kit_root"/plugins/*; do
      [[ -d "$source_plugin" && -f "$source_plugin/plugin.json" ]] || continue
      install_one_skill "$source_plugin" "$plugin_dest_root" "${adapter}-plugins"
    done
    prune_orphan_skills "$plugin_dest_root"
  fi

  if [[ "$install_rules" == true ]]; then
    init_receipt
    for stray_home_rule in "${kit_home_root}/AGENTS.md" "${kit_home_root}/CLAUDE.md" "${kit_home_root}/GEMINI.md"; do
      if [[ -f "$stray_home_rule" && ! -L "$stray_home_rule" ]]; then
        if [[ "$dry_run" == true ]]; then
          printf 'would remove stray home-root rule: %s\n' "$stray_home_rule"
        else
          local stray_backup="${backup_root}/stray-home/$(basename "$stray_home_rule")"
          /bin/mkdir -p "$(dirname "$stray_backup")"
          /bin/mv "$stray_home_rule" "$stray_backup"
          record_receipt_action "file" "$stray_home_rule" "true" "$stray_backup"
          printf 'removed stray home-root rule (backed up): %s -> %s\n' "$stray_home_rule" "$stray_backup"
        fi
      fi
    done
    destination_rule="$(rule_destination "$target")"
    rule_args=(
      --core "$kit_root/rules/core.md"
      --adapter "$kit_root/rules/adapters/${adapter}.md"
      --destination "$destination_rule"
      --backup-dir "$backup_root"
      --label "$adapter"
      --marker "agent-harness-kit"
      --receipt-file "$receipt_file"
    )
    if [[ "$dry_run" == true ]]; then
      rule_args+=(--dry-run)
    fi
    if [[ "$rules_mode" == "replace" ]]; then
      rule_args+=(--replace)
    fi
    /usr/bin/env python3 "$kit_root/scripts/sync_rules.py" "${rule_args[@]}"
  fi

  if [[ "$install_index" == true ]]; then
    install_project_index "$target" "$project_path"
  fi
  if [[ "${#requested_packs[@]}" -gt 0 ]]; then
    install_project_packs "$target" "$project_path"
  fi
}

ensure_git_exclude() {
  local project_dir="$1"
  shift
  [[ "$dry_run" == true || "$#" -eq 0 ]] && return 0
  command -v git >/dev/null 2>&1 || return 0
  local top_level proj_real exclude_file
  top_level="$(git -C "$project_dir" rev-parse --show-toplevel 2>/dev/null || true)"
  proj_real="$(cd "$project_dir" && pwd -P)"
  [[ -n "$top_level" && "$(cd "$top_level" && pwd -P)" == "$proj_real" ]] || return 0
  exclude_file="$(git -C "$project_dir" rev-parse --git-path info/exclude 2>/dev/null || true)"
  [[ -n "$exclude_file" ]] || return 0
  if [[ "$exclude_file" != /* ]]; then
    exclude_file="${project_dir}/${exclude_file}"
  fi
  /usr/bin/env python3 - "$exclude_file" "$@" <<'PY'
import sys
from pathlib import Path

exclude_path = Path(sys.argv[1])
new_entries = [e for e in sys.argv[2:] if e]
start_marker = "# agent-harness-kit:pack-skills:start"
end_marker = "# agent-harness-kit:pack-skills:end"

exclude_path.parent.mkdir(parents=True, exist_ok=True)
existing_text = exclude_path.read_text(encoding="utf-8") if exclude_path.exists() else ""

block_entries = []
if start_marker in existing_text and end_marker in existing_text:
    pre, rest = existing_text.split(start_marker, 1)
    mid, post = rest.split(end_marker, 1)
    block_entries = [ln.strip() for ln in mid.splitlines() if ln.strip()]
    base_text = pre.rstrip("\n") + ("\n" + post.lstrip("\n") if post.strip() else "")
else:
    base_text = existing_text.rstrip("\n")

merged = sorted(set(block_entries) | set(new_entries))
block = "\n".join([start_marker, *merged, end_marker])
updated = (base_text + "\n\n" + block + "\n") if base_text else (block + "\n")
if updated != existing_text:
    exclude_path.write_text(updated, encoding="utf-8")
PY
}

install_project_packs() {
  local target="$1"
  local project_dir="$2"
  local adapter dest_root rel_prefix pack source_skill skill_name
  local exclude_entries=()
  adapter="$(adapter_name "$target")"

  if [[ "$adapter" == "claude" ]]; then
    dest_root="${project_dir}/.claude/skills"
    rel_prefix=".claude/skills"
  else
    if [[ "$agents_packs_done" == true ]]; then
      return 0
    fi
    agents_packs_done=true
    dest_root="${project_dir}/.agents/skills"
    rel_prefix=".agents/skills"
  fi

  for pack in "${requested_packs[@]}"; do
    for source_skill in "$kit_root/profiles/${pack}/skills"/*; do
      [[ -d "$source_skill" && -f "$source_skill/SKILL.md" ]] || continue
      skill_name="${source_skill##*/}"
      install_one_skill "$source_skill" "$dest_root" "${adapter}-pack-${pack}"
      exclude_entries+=("${rel_prefix}/${skill_name}")
    done
  done
  prune_orphan_skills "$dest_root"
  ensure_git_exclude "$project_dir" "${exclude_entries[@]}"
}

install_project_index() {
  local target="$1"
  local project_dir="$2"
  local adapter proj_dest_rule
  adapter="$(adapter_name "$target")"

  case "$adapter" in
    # Codex reads AGENTS.md at the repository root and walks down to the working
    # directory. `.codex/` is the *global* home only (CODEX_HOME) — Codex never
    # reads a `.codex/AGENTS.md` inside a project, so writing there produced a
    # file no tool loads while the real one went stale.
    #
    # Antigravity loads ~/.gemini/GEMINI.md, then ./GEMINI.md, then ./AGENTS.md,
    # then ./.agents/rules/*.md — so it reads the same root AGENTS.md. Writing a
    # project GEMINI.md as well would inject this pack into Antigravity twice.
    #
    # Claude Code (>= 2.1.277) reads ./AGENTS.md too, but ONLY when no CLAUDE.md,
    # .claude/CLAUDE.md or CLAUDE.local.md exists in the working directory or any
    # directory above it — a CLAUDE.md anywhere on that path wins and hides
    # AGENTS.md entirely. So the claude adapter shares the same file *and*
    # migrates any legacy project CLAUDE.md into it (below).
    #
    # All three adapters deliberately share the one cross-tool file. The write is
    # marker-scoped and idempotent, so later adapters report "unchanged".
    claude|codex|gemini)
      proj_dest_rule="${project_dir}/AGENTS.md"
      ;;
    *) return 1 ;;
  esac

  # sync_rules.py writes its own receipt entries, but only init_receipt creates
  # the `latest` symlink that `--rollback latest` resolves. Without this call an
  # index install onto an already-provisioned home (nothing left for the skill
  # or rule paths to record) leaves a stamped receipt no rollback can find.
  init_receipt

  rule_args=(
    --content "$kit_root/profiles/index/workspace.md"
    --destination "$proj_dest_rule"
    --backup-dir "$backup_root"
    --label "${adapter}-index"
    --marker "agent-harness-kit:index"
    --receipt-file "$receipt_file"
  )
  if [[ "$adapter" == claude ]]; then
    # Backed up, folded into AGENTS.md, then removed; symlinks are skipped.
    rule_args+=(
      --migrate-legacy "${project_dir}/.claude/CLAUDE.md"
      --migrate-legacy "${project_dir}/CLAUDE.md"
    )
  fi
  if [[ "$dry_run" == true ]]; then
    rule_args+=(--dry-run)
  fi
  /usr/bin/env python3 "$kit_root/scripts/sync_rules.py" "${rule_args[@]}"

  mcp_args=(
    --mcp
    --profile "$kit_root/profiles/core/rules.md,$kit_root/profiles/index/api.md,$kit_root/profiles/index/cms.md"
    --project-path "$project_dir"
    --target "$adapter"
    --backup-dir "$backup_root"
    --label "${adapter}-index-mcp"
    --receipt-file "$receipt_file"
    --install-mode "$install_mode"
  )
  if [[ "$dry_run" == true ]]; then
    mcp_args+=(--dry-run)
  fi
  /usr/bin/env python3 "$kit_root/scripts/sync_rules.py" "${mcp_args[@]}"

  install_hooks "$adapter" "$project_dir"
}

# Where the hook scripts land. One copy, shared by every host, so a fix to a
# hook is a fix everywhere — the same reason skills have a single home.
hooks_destination() {
  printf '%s\n' "${kit_home_root}/.agent-harness/hooks"
}

# Which file the host reads its hooks from. Claude Code takes project-scoped
# hooks from the project's settings.json; Codex reads ~/.codex/hooks.json.
# Gemini/Antigravity has its own schema and is not written here.
hook_config_destination() {
  local adapter="$1" project_dir="$2"
  case "$adapter" in
    claude) printf '%s\n' "${project_dir}/.claude/settings.json" ;;
    codex) printf '%s\n' "${CODEX_HOME:-${kit_home_root}/.codex}/hooks.json" ;;
    *) return 1 ;;
  esac
}

install_hooks() {
  local adapter="$1" project_dir="$2"
  local hooks_dir destination hook_args

  if ! destination="$(hook_config_destination "$adapter" "$project_dir")"; then
    printf 'hooks unsupported target: %s (no config written)\n' "$adapter"
    return 0
  fi

  hooks_dir="$(hooks_destination)"

  if [[ "$dry_run" == true ]]; then
    printf 'would install hook scripts: %s\n' "$hooks_dir"
  else
    init_receipt
    /bin/mkdir -p "$hooks_dir"
    local hook_script hook_dest hook_existed hook_backup
    for hook_script in "$kit_root"/scripts/hooks/*.sh; do
      hook_dest="${hooks_dir}/$(basename "$hook_script")"
      # A directory at the destination is refused outright: `[[ -f ]]` reads
      # it as absent, so cp would write *into* it rather than replacing it,
      # and rollback's unlink() on a directory later raises IsADirectoryError.
      # A dangling symlink is the other case `[[ -f ]]` misreads as absent
      # (its target doesn't resolve) — `[[ -e || -L ]]` catches both real
      # files and broken symlinks that `-f` alone misses.
      if [[ -d "$hook_dest" ]]; then
        printf 'ERROR: %s is a directory; refusing to overwrite it with a hook script\n' "$hook_dest" >&2
        return 1
      fi
      hook_existed=false
      hook_backup=""
      if [[ -e "$hook_dest" || -L "$hook_dest" ]]; then
        hook_existed=true
        hook_backup="${backup_root}/${adapter}-hooks-scripts/$(basename "$hook_script")"
        /bin/mkdir -p "$(dirname "$hook_backup")"
        /bin/cp "$hook_dest" "$hook_backup"
      fi
      /bin/cp "$hook_script" "$hook_dest"
      /bin/chmod +x "$hook_dest"
      record_receipt_action "file" "$hook_dest" "$hook_existed" "$hook_backup"
    done
    printf 'installed hook scripts: %s\n' "$hooks_dir"
  fi

  hook_args=(
    --hooks
    --hooks-profile "$kit_root/profiles/index/hooks.json"
    --hooks-dir "$hooks_dir"
    --destination "$destination"
    --backup-dir "$backup_root"
    --label "${adapter}-hooks"
    --receipt-file "$receipt_file"
  )
  if [[ "$dry_run" == true ]]; then
    hook_args+=(--dry-run)
  fi
  /usr/bin/env python3 "$kit_root/scripts/sync_rules.py" "${hook_args[@]}"
}

seen_adapters="," 
IFS=',' read -r -a requested_targets <<< "$target_csv"
for requested_target in "${requested_targets[@]}"; do
  requested_target="${requested_target//[[:space:]]/}"
  [[ -n "$requested_target" ]] || continue
  normalized_adapter="$(adapter_name "$requested_target")"
  if [[ "$seen_adapters" == *",${normalized_adapter},"* ]]; then
    continue
  fi
  seen_adapters+="${normalized_adapter},"
  install_target "$requested_target"
done

if [[ "$dry_run" == false && -z "${AGENT_HARNESS_HOME:-}" && -f "$kit_root/skills/skill-doctor/scripts/env_doctor.py" ]]; then
  /usr/bin/env python3 "$kit_root/skills/skill-doctor/scripts/env_doctor.py" --skills-dir "$kit_root/skills" --summary || true
fi

# ── WSL2 Dual-Home: rsync skills + rules to the Windows host .gemini dir ──────
# When running inside WSL2, Antigravity also runs on the Windows host side
# (C:\Users\<user>\.gemini\). Symlinks that point into /root/... are broken on
# Windows, so we copy (rsync) skills and GEMINI.md there instead.
#
# Auto-detect: if WSL_DISTRO_NAME is set and we can resolve the Windows user
# profile automatically via /mnt/c/Users/<USERPROFILE basename>, do so.
# Override with WINDOWS_GEMINI_HOME env var or --windows-home flag.
if [[ "$dry_run" == false && -z "${AGENT_HARNESS_HOME:-}" && "$seen_adapters" == *",gemini,"* && ( -n "$windows_gemini_home" || -n "${WSL_DISTRO_NAME:-}" || -e /proc/sys/fs/binfmt_misc/WSLInterop ) ]]; then
  # Auto-detect Windows .gemini home if not explicitly set
  if [[ -z "$windows_gemini_home" ]]; then
    win_userprofile="$(cmd.exe /c "echo %USERPROFILE%" 2>/dev/null | tr -d '\r\n' | sed 's|\\|/|g' | sed 's|C:|/mnt/c|')" 2>/dev/null || true
    if [[ -n "$win_userprofile" && -d "$win_userprofile" ]]; then
      windows_gemini_home="${win_userprofile}/.gemini"
    fi
  fi

  if [[ -n "$windows_gemini_home" ]]; then
    printf '\n── WSL2 dual-home sync → %s ──\n' "$windows_gemini_home"
    win_skills_dir="${windows_gemini_home}/config/skills"
    win_manifest="${win_skills_dir}/.kit-managed-skills"
    /bin/mkdir -p "$win_skills_dir"
    # Prune previously kit-managed skills that were removed from agent-harness-kit
    if [[ -f "$win_manifest" ]]; then
      while IFS= read -r prev_skill; do
        [[ -n "$prev_skill" ]] || continue
        if [[ ! -f "$kit_root/skills/$prev_skill/SKILL.md" && -d "${win_skills_dir}/${prev_skill}" ]]; then
          /bin/rm -rf "${win_skills_dir:?}/${prev_skill:?}"
          printf 'win-sync pruned removed kit skill: %s\n' "${win_skills_dir}/${prev_skill}"
        fi
      done < "$win_manifest"
    fi
    # Sync (copy/refresh) all active kit skills and refresh manifest
    : > "$win_manifest"
    for source_skill in "$kit_root"/skills/*/; do
      source_skill="${source_skill%/}"
      [[ -f "${source_skill}/SKILL.md" ]] || continue
      skill_name="$(basename "$source_skill")"
      printf '%s\n' "$skill_name" >> "$win_manifest"
      win_dest="${win_skills_dir}/${skill_name}"
      if command -v rsync >/dev/null 2>&1; then
        rsync -a --delete "${source_skill}/" "$win_dest/"
      else
        /bin/rm -rf "${win_dest:?}"
        /bin/cp -R "$source_skill" "$win_dest"
      fi
      printf 'win-sync synced: %s\n' "$win_dest"
    done
    # Also sync plugins if present
    if [[ -d "$kit_root/plugins" ]]; then
      win_plugins_dir="${windows_gemini_home}/config/plugins"
      /bin/mkdir -p "$win_plugins_dir"
      for source_plugin in "$kit_root"/plugins/*/; do
        source_plugin="${source_plugin%/}"
        [[ -f "${source_plugin}/plugin.json" ]] || continue
        plugin_name="$(basename "$source_plugin")"
        win_plug_dest="${win_plugins_dir}/${plugin_name}"
        if command -v rsync >/dev/null 2>&1; then
          rsync -a --delete "${source_plugin}/" "$win_plug_dest/"
        else
          /bin/rm -rf "${win_plug_dest:?}"
          /bin/cp -R "$source_plugin" "$win_plug_dest"
        fi
        printf 'win-sync plugin synced: %s\n' "$win_plug_dest"
      done
    fi
    # Also sync the GEMINI.md rule file if it was updated
    linux_gemini_md="${kit_home_root}/.gemini/GEMINI.md"
    win_gemini_md="${windows_gemini_home}/GEMINI.md"
    if [[ -f "$linux_gemini_md" ]]; then
      /bin/cp "$linux_gemini_md" "$win_gemini_md"
      printf 'win-sync GEMINI.md → %s\n' "$win_gemini_md"
    fi
    printf '── WSL2 dual-home sync complete ──\n'
  fi
fi
