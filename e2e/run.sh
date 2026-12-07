#!/usr/bin/env bash
# Runs every e2e task on real boat sandboxes, 4 at a time, with the oracle agent.
# Fails unless every task gives reward 1. Needs BOAT_API_KEY with network.write.
set -euo pipefail
cd "$(dirname "$0")"
jobs=$(mktemp -d)
harbor run -p tasks -a oracle -n 4 -e harbor_boat:BoatEnvironment \
  --jobs-dir "$jobs" --job-name e2e -y
python3 - "$jobs/e2e" <<'PY'
import json, pathlib, sys

tasks = sorted(p.name for p in pathlib.Path("tasks").iterdir() if p.is_dir())
rewards = {}
for path in pathlib.Path(sys.argv[1]).glob("*/result.json"):
    result = json.loads(path.read_text())
    rewards[result["task_name"]] = ((result.get("verifier_result") or {}).get("rewards") or {}).get("reward")
print(rewards)
bad = [task for task in tasks if rewards.get(task) != 1.0]
sys.exit(f"FAILED: {bad}" if bad else 0)
PY
