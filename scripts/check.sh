#!/usr/bin/env bash
# Verify the Omarchy guard plugin repo and (if installed) parity with the live plugin.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

python3 -m py_compile scripts/harness.py scripts/overseer.py
python3 -m json.tool manifest.json >/dev/null

python3 -m unittest discover -s tests -p 'test_*.py' -v

INSTALLED="${HOME}/.config/omarchy/plugins/mcpvot.guard"
if [ -d "$INSTALLED" ]; then
  if command -v omarchy >/dev/null 2>&1; then
    omarchy plugin validate "$INSTALLED"
  fi
  if ! diff -qr "$ROOT" "$INSTALLED" --exclude=.git --exclude=__pycache__ --exclude=tests --exclude=check.sh --exclude=.github >/dev/null 2>&1; then
    echo "check: installed plugin differs from repo (excluding tests/check.sh); sync before shipping" >&2
    exit 1
  fi
fi

# Guard against the old harness-facing wording returning to visible UI strings.
if grep -nE 'text:[[:space:]]*"[^"]*[Hh]arness|tooltipText:[[:space:]]*"[^"]*[Hh]arness|"label"[[:space:]]*:[[:space:]]*"[^"]*[Hh]arness' BarWidget.qml manifest.json >/tmp/guard-visible-wording.$$ 2>/dev/null; then
  cat /tmp/guard-visible-wording.$$
  rm -f /tmp/guard-visible-wording.$$
  echo "check: visible harness wording found in UI" >&2
  exit 1
fi
rm -f /tmp/guard-visible-wording.$$

echo "CHECK_OK"
