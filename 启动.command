#!/bin/zsh
set -eu
here=${0:A:h}
py=python3
if [ -d "$here/.venv" ]; then
  py="$here/.venv/bin/python"
fi
if "$py" -B -c 'import urllib.request,json;assert json.load(urllib.request.urlopen("http://127.0.0.1:18761/ready",timeout=1))["name"]=="threads-corpus-local"' 2>/dev/null; then
  open 'http://127.0.0.1:18761/'
else
  exec "$py" -B "$here/engine.py" --open
fi
