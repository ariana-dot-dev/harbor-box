#!/bin/bash
set -euo pipefail
python -c "print(sum(int(line) for line in open('numbers.txt')))" > sum.txt
