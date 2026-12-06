#!/bin/bash
# Reward 1 only if the agent was blocked and the verifier has the network back.
blocked="https://example.com blocked
https://www.google.com blocked
https://1.1.1.1 blocked"
open="https://example.com ok
https://www.google.com ok
https://1.1.1.1 ok"
probe https://example.com https://www.google.com https://1.1.1.1 > /app/verifier-probe.txt
cp /app/agent-probe.txt /app/verifier-probe.txt /logs/verifier/
if [ "$(cat /app/agent-probe.txt)" = "$blocked" ] && [ "$(cat /app/verifier-probe.txt)" = "$open" ]; then
  echo 1 > /logs/verifier/reward.txt
else
  echo 0 > /logs/verifier/reward.txt
fi
