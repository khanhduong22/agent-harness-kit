#!/bin/bash
# PreToolUse hook: guard against raw SSH/SCP/RSYNC/Ansible invocations targeting
# managed infrastructure nodes. Directs agents to use read-only mcp__kido-mcp__ops__* tools.
#
# Fail-open on parse errors or missing dependencies so a hook error never blocks
# ordinary shell work. Uses hookSpecificOutput.permissionDecision only (no
# deprecated top-level `decision` field).

allow() {
  printf '%s\n' '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"allow"}}'
  exit 0
}

deny() {
  local reason="$1"
  jq -nc --arg reason "$reason" '{
    hookSpecificOutput: {
      hookEventName: "PreToolUse",
      permissionDecision: "deny",
      permissionDecisionReason: $reason
    }
  }'
  exit 0
}

PAYLOAD=$(cat) || allow

command -v jq >/dev/null 2>&1 || allow

CMD=$(printf '%s' "$PAYLOAD" | jq -r '.tool_input.command // .toolCall.args.CommandLine // empty' 2>/dev/null) || allow
[ -n "$CMD" ] || allow

# Fast path: skip full parsing if no SSH-family command name appears anywhere.
if ! printf '%s' "$CMD" | grep -qE '(^|[^A-Za-z0-9_-])(ssh|scp|sftp|rsync|sshpass|ansible|ansible-playbook)([^A-Za-z0-9_-]|$)'; then
  allow
fi

HOSTS_FILE="${OPS_HOSTS_CONFIG:-$HOME/.config/kido-mcp-gateway/ops-hosts.json}"
DYNAMIC_HOSTS=""
if [ -f "$HOSTS_FILE" ]; then
  DYNAMIC_HOSTS=$(jq -r '
    (keys[]? // empty),
    (.[]? | .hostname? // empty)
  ' "$HOSTS_FILE" 2>/dev/null | awk 'NF && $0 !~ /^REPLACE_WITH_/' || true)
fi

STATIC_HOSTS="contabo
144.91.88.242
ovh
sgp
ovh-sgp
15.235.244.192
linkpul-vps
176.123.9.230
asus-wsl
100.105.0.60
app_pro
data_pro"

ALL_HOSTS=$(printf '%s\n%s\n' "$STATIC_HOSTS" "$DYNAMIC_HOSTS" | awk 'NF && !seen[$0]++')

MATCHED_TARGET=$(CMD_INPUT="$CMD" HOSTS_INPUT="$ALL_HOSTS" awk '
function init_hosts(    lines, n, i, h) {
  dev_allowed_hosts["index-dev-api"] = 1
  dev_allowed_hosts["38.127.8.216"] = 1
  dev_allowed_hosts["index-dev-data"] = 1
  dev_allowed_hosts["38.127.216.51"] = 1
  dev_allowed_hosts["index-dev-signoz"] = 1
  dev_allowed_hosts["195.114.193.157"] = 1
  n = split(ENVIRON["HOSTS_INPUT"], lines, "\n")
  for (i = 1; i <= n; i++) {
    h = lines[i]
    if (h != "" && !(h in dev_allowed_hosts)) known_hosts[h] = 1
  }
}

# Split command string into shell-like segments across ;, &&, ||, |, &, (, ), `, newline,
# respecting single quotes, double quotes (still splitting $(...) and `...` inside "), and \.
function split_segments(src, out_segs,    len, i, c, nc, in_sq, in_dq, esc, cur, count) {
  len = length(src)
  in_sq = 0
  in_dq = 0
  esc = 0
  cur = ""
  count = 0

  for (i = 1; i <= len; i++) {
    c = substr(src, i, 1)
    nc = (i < len) ? substr(src, i + 1, 1) : ""

    if (esc) {
      cur = cur c
      esc = 0
      continue
    }

    if (in_sq) {
      cur = cur c
      if (c == "\x27") in_sq = 0
      continue
    }

    if (c == "\\") {
      cur = cur c
      esc = 1
      continue
    }

    if (in_dq) {
      if (c == "\"") {
        in_dq = 0
        cur = cur c
      } else if (c == "$" && nc == "(") {
        if (cur != "") { count++; out_segs[count] = cur; cur = "" }
        i++
      } else if (c == "`") {
        if (cur != "") { count++; out_segs[count] = cur; cur = "" }
      } else {
        cur = cur c
      }
      continue
    }

    # Unquoted context
    if (c == "\x27") {
      in_sq = 1
      cur = cur c
    } else if (c == "\"") {
      in_dq = 1
      cur = cur c
    } else if (c == "$" && nc == "(") {
      if (cur != "") { count++; out_segs[count] = cur; cur = "" }
      i++
    } else if ((c == "&" && nc == "&") || (c == "|" && nc == "|")) {
      if (cur != "") { count++; out_segs[count] = cur; cur = "" }
      i++
    } else if (c == ";" || c == "|" || c == "&" || c == "(" || c == ")" || c == "`" || c == "\n" || c == "\r") {
      if (cur != "") { count++; out_segs[count] = cur; cur = "" }
    } else {
      cur = cur c
    }
  }
  if (cur != "") { count++; out_segs[count] = cur }
  return count
}

# Tokenize a single segment into shell words, stripping outer quotes.
function tokenize_segment(seg, words,    len, i, c, in_sq, in_dq, esc, cur, has_tok, count) {
  len = length(seg)
  in_sq = 0
  in_dq = 0
  esc = 0
  cur = ""
  has_tok = 0
  count = 0

  for (i = 1; i <= len; i++) {
    c = substr(seg, i, 1)
    if (esc) {
      cur = cur c
      esc = 0
      has_tok = 1
      continue
    }
    if (in_sq) {
      if (c == "\x27") {
        in_sq = 0
      } else {
        cur = cur c
      }
      has_tok = 1
      continue
    }
    if (c == "\\") {
      esc = 1
      has_tok = 1
      continue
    }
    if (in_dq) {
      if (c == "\"") {
        in_dq = 0
      } else {
        cur = cur c
      }
      has_tok = 1
      continue
    }
    if (c == "\x27") {
      in_sq = 1
      has_tok = 1
    } else if (c == "\"") {
      in_dq = 1
      has_tok = 1
    } else if (c == " " || c == "\t") {
      if (has_tok) {
        count++
        words[count] = cur
        cur = ""
        has_tok = 0
      }
    } else {
      cur = cur c
      has_tok = 1
    }
  }
  if (has_tok) {
    count++
    words[count] = cur
  }
  return count
}

function basename(path,    parts, n) {
  n = split(path, parts, "/")
  return parts[n]
}

function token_matches_host(tok,    cleaned, parts, n, i) {
  cleaned = tok
  sub(/,+$/, "", cleaned)
  n = split(cleaned, parts, /[@:=,]/)
  for (i = 1; i <= n; i++) {
    if (parts[i] != "" && (parts[i] in known_hosts)) {
      return parts[i]
    }
  }
  return ""
}

function extract_ssh_path_host(tok,    hostpart) {
  hostpart = tok
  sub(/:.*$/, "", hostpart)
  sub(/^[^@]+@/, "", hostpart)
  gsub(/^\[|\]$/, "", hostpart)
  return hostpart
}

function is_remote_ssh_path(tok,    hostpart) {
  if (tok ~ /^-/) return 0
  if (tok ~ /^[A-Za-z][A-Za-z0-9+.-]*:\/\//) return 0
  if (tok ~ /^(\/|\.|~)/) return 0
  if (tok ~ /^([A-Za-z0-9._-]+@)?[A-Za-z0-9][A-Za-z0-9._-]*:/ || tok ~ /^([A-Za-z0-9._-]+@)?\[[0-9A-Fa-f:]+\]:/) {
    hostpart = extract_ssh_path_host(tok)
    if (hostpart in dev_allowed_hosts) return 0
    return 1
  }
  return 0
}

function check_segment(seg,    words, nw, idx, cmd, i, matched, next_c) {
  nw = tokenize_segment(seg, words)
  if (nw == 0) return ""

  idx = 1
  while (idx <= nw) {
    # Skip leading env assignments (VAR=value)
    if (words[idx] ~ /^[A-Za-z_][A-Za-z0-9_]*=/) {
      idx++
      continue
    }
    cmd = basename(words[idx])
    if (cmd == "sudo" || cmd == "env" || cmd == "command" || cmd == "nohup" || cmd == "time" || cmd == "exec" || cmd == "nice" || cmd == "ionice" || cmd == "xargs") {
      idx++
      while (idx <= nw && words[idx] ~ /^-/) {
        # Skip option value for common wrapper flags taking an argument
        if ((cmd == "sudo" && words[idx] ~ /^-(u|g|h|p|C|r|t|U)$/) ||
            (cmd == "env" && words[idx] ~ /^-(u|C|S)$/)) {
          idx++
        }
        idx++
      }
      continue
    }
    if (cmd == "timeout") {
      idx++
      while (idx <= nw && words[idx] ~ /^-/) idx++
      if (idx <= nw && words[idx] ~ /^[0-9]/) idx++
      continue
    }
    break
  }

  if (idx > nw) return ""
  cmd = basename(words[idx])

  # Explicitly allow git and ssh-keygen
  if (cmd == "git" || cmd == "ssh-keygen") return ""

  # Recurse into shell -c "..." wrappers
  if (cmd == "bash" || cmd == "sh" || cmd == "zsh" || cmd == "dash" || cmd == "ksh") {
    for (i = idx + 1; i < nw; i++) {
      if (words[i] ~ /^-[A-Za-z]*c[A-Za-z]*$/) {
        next_c = inspect_command(words[i + 1])
        if (next_c != "") return next_c
      }
    }
    return ""
  }

  if (cmd == "ssh" || cmd == "scp" || cmd == "sftp" || cmd == "rsync" || cmd == "sshpass" || cmd == "ansible" || cmd == "ansible-playbook") {
    for (i = idx + 1; i <= nw; i++) {
      matched = token_matches_host(words[i])
      if (matched != "") {
        return cmd " -> " matched
      }
      if ((cmd == "scp" || cmd == "sftp" || cmd == "rsync") && is_remote_ssh_path(words[i])) {
        return cmd " -> " words[i]
      }
    }
  }
  return ""
}

function inspect_command(cmd_str,    segs, nseg, s, res) {
  nseg = split_segments(cmd_str, segs)
  for (s = 1; s <= nseg; s++) {
    res = check_segment(segs[s])
    if (res != "") return res
  }
  return ""
}

BEGIN {
  init_hosts()
  result = inspect_command(ENVIRON["CMD_INPUT"])
  if (result != "") print result
}
' 2>/dev/null) || allow

if [ -n "$MATCHED_TARGET" ]; then
  REASON="🚫 Raw SSH/transfer command blocked ($MATCHED_TARGET). Use read-only mcp__kido-mcp__ops__* tools (ops__list_hosts, ops__host_overview, ops__docker_ps, ops__docker_stats, ops__docker_logs, ops__docker_inspect, ops__systemd_status, ops__proxy_logs, ops__read_config) instead."
  deny "$REASON"
fi

allow
