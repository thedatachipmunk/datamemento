#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
for name in pre-commit commit-msg pre-push; do
    hook=$(git rev-parse --git-path "hooks/$name")
    if [ -e "$hook" ] && ! grep -q "DataMemento $name hook" "$hook"; then
        echo "A different hook exists at $hook; refusing to overwrite it." >&2
        exit 1
    fi
done
for name in pre-commit commit-msg pre-push; do
    hook=$(git rev-parse --git-path "hooks/$name")
    install -m 755 "scripts/$name" "$hook"
    echo "Installed DataMemento $name hook at $hook"
done
