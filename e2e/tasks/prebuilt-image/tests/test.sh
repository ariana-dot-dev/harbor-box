#!/bin/bash
check() {
  [ "$(python --version | cut -d. -f1,2)" = "Python 3.12" ] || return 1
  [ "$(cat /work/sum.txt)" = 42 ] || return 1
}
if check; then echo 1 > /logs/verifier/reward.txt; else echo 0 > /logs/verifier/reward.txt; fi
