#!/usr/bin/env bash
# install.sh — add the memex zsh hook to your ~/.zshrc (idempotent).
#
# Usage:
#   ./install.sh [--dry-run] [--zshrc PATH]
#
#   --dry-run      Print the lines that would be appended; change nothing.
#   --zshrc PATH   Target zshrc (default: ${ZDOTDIR:-$HOME}/.zshrc).
#
# Safe to run repeatedly: if the hook is already configured, it does nothing.

set -euo pipefail

usage() {
  cat <<'EOF'
Usage: install.sh [--dry-run] [--zshrc PATH]

  --dry-run      Print the lines that would be appended; change nothing.
  --zshrc PATH   Target zshrc (default: ${ZDOTDIR:-$HOME}/.zshrc).
  -h, --help     Show this help.
EOF
}

dry_run=false
target=""

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run|-n)
      dry_run=true
      ;;
    --zshrc)
      shift
      if [ $# -eq 0 ] || [ -z "${1:-}" ]; then
        echo "install.sh: --zshrc requires a path" >&2
        exit 2
      fi
      target=$1
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "install.sh: unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
  shift
done

script_dir=$(cd -P -- "$(dirname -- "$0")" && pwd)
hook="$script_dir/memex.zsh"
if [ ! -f "$hook" ]; then
  echo "install.sh: hook not found at $hook" >&2
  exit 1
fi

if [ -z "$target" ]; then
  target="${ZDOTDIR:-$HOME}/.zshrc"
fi

# Quote the path for use inside a double-quoted zsh string.
quoted=$(printf '%s' "$hook" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e 's/\$/\\$/g')

marker='# memex: terminal command capture'
line="[ -f \"$quoted\" ] && source \"$quoted\""

if [ -f "$target" ] && grep -Fq "source \"$quoted\"" "$target" 2>/dev/null; then
  echo "memex zsh hook is already installed in $target"
  exit 0
fi

if [ "$dry_run" = true ]; then
  printf '%s\n' "$marker"
  printf '%s\n' "$line"
  exit 0
fi

target_dir=$(dirname -- "$target")
[ -d "$target_dir" ] || mkdir -p -- "$target_dir"
[ -f "$target" ] || : > "$target"

# Make sure we append on a fresh line.
if [ -s "$target" ] && [ "$(tail -c 1 -- "$target" | wc -l | tr -d ' ')" -eq 0 ]; then
  printf '\n' >> "$target"
fi

{
  printf '%s\n' "$marker"
  printf '%s\n' "$line"
} >> "$target"

echo "Installed memex zsh hook into $target"
echo "Restart zsh or run: source \"$target\""