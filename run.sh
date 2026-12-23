#!/usr/bin/env sh
# Start AnkiScribe (sets up .venv on first run, and finishes a setup that failed).
# Extra arguments go to the program, e.g. --no-browser.
set -e
cd "$(dirname "$0")"
if ! .venv/bin/python -c 'import edge_tts' >/dev/null 2>&1; then
  echo "Setting up AnkiScribe..." >&2
  if command -v uv >/dev/null 2>&1; then
    # --allow-existing repairs a venv in place (say after a Python upgrade); nothing is deleted
    if [ ! -x .venv/bin/python ]; then uv venv -q --allow-existing .venv; fi
    uv pip install -q --python .venv/bin/python -e .
  else
    if [ ! -d .venv ]; then python3 -m venv .venv
    elif [ ! -x .venv/bin/python ]; then python3 -m venv --upgrade .venv; fi
    .venv/bin/python -m pip --version >/dev/null 2>&1 || .venv/bin/python -m ensurepip >/dev/null
    .venv/bin/python -m pip install -q -e .
  fi
fi
exec .venv/bin/python -m ankiscribe "$@"
