#!/bin/sh
# Run the existing test command and keep reports outside the image build context.
set -eu
out=$1
shift
mkdir -p "$out"
export COVERAGE_FILE="$out/.coverage"
python -B -m coverage run --branch --source=. \
  --omit='*/.pixi/*,*/migrations/*,*/tests/*,*/test_bot.py' "$@"
python -B -m coverage xml -o "$out/coverage.xml"
python -B -m coverage html -d "$out/html"
python -B -m coverage report --format=markdown > "$out/summary.md"
