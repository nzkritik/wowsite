#!/usr/bin/env bash
# Start the site from its own virtualenv; arguments go to `python -m wowsite`.
here=$(cd "$(dirname "$0")" && pwd)
cd "$here" && exec "$here/.venv/bin/python" -m wowsite "$@"
