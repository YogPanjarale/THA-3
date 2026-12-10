#!/usr/bin/env bash
# Build the Tailwind CSS bundle for the web UI (commit the output: app/web/static/app.css).
#
# Uses the Tailwind v4 standalone CLI (no Node needed). Download once from
#   https://github.com/tailwindlabs/tailwindcss/releases/latest
#   (tailwindcss-windows-x64.exe / tailwindcss-linux-x64 / tailwindcss-macos-arm64)
# and point TAILWIND at it, or put it on PATH as `tailwindcss`.
#
#   TAILWIND=/path/to/tailwindcss ./scripts/build_css.sh          # one-off minified build
#   TAILWIND=/path/to/tailwindcss ./scripts/build_css.sh --watch  # rebuild on template changes
set -euo pipefail
cd "$(dirname "$0")/.."
TAILWIND="${TAILWIND:-tailwindcss}"
"$TAILWIND" --input app/web/static/src.css --output app/web/static/app.css --minify "$@"
