# lib/env-file.sh — values in the small NAME=value files that scripts source.
# shellcheck shell=bash

# sh_quote VALUE — print VALUE so that sourcing it gives the same text back.
sh_quote() { printf "'%s'" "${1//\'/\'\\\'\'}"; }

# yaml_quote VALUE — the same for a YAML single-quoted string.
yaml_quote() { printf "'%s'" "${1//\'/\'\'}"; }

# repair_quotes FILE — up to v1.1.0 some values were written without quotes. A
# password hash or a Django key has $, & or ( in it, so sourcing the file failed.
repair_quotes() {
  local fixed
  grep -qE "^[A-Z_]+=[^'\"]" "$1" || return 0
  fixed="$(sed -E "/^[A-Z_]+=[^'\"]/ { s/'/'\\\\''/g; s/^([A-Z_]+=)(.*)\$/\1'\2'/; }" "$1")"
  [ -n "$fixed" ] || return 1
  printf '%s\n' "$fixed" > "$1"
}
