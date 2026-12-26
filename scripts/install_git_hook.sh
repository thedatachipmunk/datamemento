#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
hook=$(git rev-parse --git-path hooks/pre-commit)
if [ -e "$hook" ] && ! grep -q 'DataMemento pre-commit hook' "$hook"; then
    echo "A different hook exists at $hook; refusing to overwrite it." >&2
    exit 1
fi
install -m 755 scripts/pre-commit "$hook"
echo "Installed DataMemento hook at $hook"
