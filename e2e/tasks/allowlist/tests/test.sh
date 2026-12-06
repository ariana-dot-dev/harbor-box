#!/bin/bash
# Reward 1 only if the listed host works and the others are blocked.
expected="https://example.com ok
https://www.google.com blocked
https://1.1.1.1 blocked"
probe https://example.com https://www.google.com https://1.1.1.1 > /app/verifier-probe.txt
cp /app/agent-probe.txt /app/verifier-probe.txt /logs/verifier/
if [ "$(cat /app/agent-probe.txt)" = "$expected" ] && [ "$(cat /app/verifier-probe.txt)" = "$expected" ]; then
  echo 1 > /logs/verifier/reward.txt
else
  echo 0 > /logs/verifier/reward.txt
fi
