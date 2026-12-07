#!/bin/bash
# Print one line per target: "<target> ok" or "<target> blocked".
for target in "$@"; do
  if curl -sS -m 8 -o /dev/null "$target" 2>/dev/null; then
    echo "$target ok"
  else
    echo "$target blocked"
  fi
done
