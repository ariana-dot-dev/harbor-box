#!/bin/bash
# The grader writes next to itself, in /tests.
check() {
  id -un > /tests/ran-as.txt || return 1
  [ "$(cat /tests/ran-as.txt)" = root ] || return 1
  [ "$(cat /solution/ran-as.txt)" = root ] || return 1
  [ "$BUILT_BY_DOCKERFILE" = yes ] || return 1
  [ "$(pwd)" = /app ] || return 1
  command -v soffice >/dev/null || return 1
  [ "$(head -c 4 /app/output/input.pdf)" = "%PDF" ] || return 1
}
if check; then echo 1 > /logs/verifier/reward.txt; else echo 0 > /logs/verifier/reward.txt; fi
