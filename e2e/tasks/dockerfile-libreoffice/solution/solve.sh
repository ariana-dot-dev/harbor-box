#!/bin/bash
set -euo pipefail
# The reference solution writes next to itself, in /solution.
id -un > /solution/ran-as.txt
soffice --headless --convert-to pdf --outdir /app/output /app/input.txt
