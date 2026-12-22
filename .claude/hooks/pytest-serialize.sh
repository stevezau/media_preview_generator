#!/bin/bash
# PreToolUse/Bash: refuse a pytest run while another one is already in flight.
#
# Several agent sessions share this host. Each `pytest` fans out to PYTEST_XDIST_AUTO_NUM_WORKERS
# processes (and the suite's e2e tests start Chromium per worker), so concurrent sessions multiply that and can
# run the machine out of memory. Scoped runs stay cheap and are still encouraged; what is not safe is two of
# them overlapping.
#
# Denies rather than waits: a hook that blocks holds the whole session, and the agent retrying a
# moment later is the cheaper failure mode.
set -uo pipefail

REPO="${CLAUDE_PROJECT_DIR:-$(git rev-parse --show-toplevel 2>/dev/null || pwd)}"
readonly REPO

payload=$(cat)
cmd=$(printf '%s' "${payload}" | jq -r '.tool_input.command // ""' 2>/dev/null) || exit 0
# `pytest` as a whole word, so a path like pytest-serialize.sh is not a run.
# Held in a variable: an unquoted `(` inside a bracket expression in `[[ =~ ]]` is a bash parse error.
readonly run_re='(^|[[:space:];&|(])pytest([[:space:]]|$)'
[[ "${cmd}" =~ ${run_re} ]] || exit 0

# Our own process tree must not count as "another run".
mine=$({ pstree -p $$ 2>/dev/null || true; } | grep -oE '\([0-9]+\)' | tr -d '()')
mine="$$ ${PPID} ${mine}"

running=""
while read -r pid args; do
  [[ -z "${pid}" ]] && continue
  [[ " ${mine} " == *" ${pid} "* ]] && continue
  # xdist workers are children of the controller; report the controller only.
  [[ "${args}" == *execnet* ]] && continue
  # Only a Python process is a test run. Other argv can name pytest without running it: the Claude CLI on GitHub
  # carries `--allowedTools "Bash(pytest *)"`, and a shell wait loop may mention it.
  [[ "$(cat "/proc/${pid}/comm" 2>/dev/null)" =~ ^(python|pytest) ]] || continue
  [[ "$(readlink -f "/proc/${pid}/cwd" 2>/dev/null)" == "${REPO}"* ]] || continue
  running="${pid}"
  break
done < <(pgrep -af '[p]ytest' 2>/dev/null)

[[ -z "${running}" ]] && exit 0

started=$(ps -o lstart= -p "${running}" 2>/dev/null | xargs)
jq -cn --arg pid "${running}" --arg started "${started}" '{
  hookSpecificOutput: {
    hookEventName: "PreToolUse",
    permissionDecision: "deny",
    permissionDecisionReason: ("Another pytest in this repo is already running (pid \($pid), started \($started)). Concurrent runs on this host oversubscribe the box. That has taken a shared host down. Wait for it to finish and retry, or narrow your run and retry once it clears.")
  }
}'
