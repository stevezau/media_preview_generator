#!/bin/bash
# PreToolUse/Bash: the name .claude/settings.json runs. The hook itself is pytest_serialize.py.
set -euo pipefail

exec python3 "$(dirname "${BASH_SOURCE[0]}")/pytest_serialize.py"
