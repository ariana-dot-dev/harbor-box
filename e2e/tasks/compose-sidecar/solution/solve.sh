#!/bin/bash
set -euo pipefail
python -c "import urllib.request; open('/app/answer.txt', 'wb').write(urllib.request.urlopen('http://api:8000/secret.txt', timeout=10).read())"
