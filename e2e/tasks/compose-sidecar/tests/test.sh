#!/bin/bash
if [ "$(cat /app/answer.txt)" = "from-the-sidecar" ]; then
  echo 1 > /logs/verifier/reward.txt
else
  echo 0 > /logs/verifier/reward.txt
fi
