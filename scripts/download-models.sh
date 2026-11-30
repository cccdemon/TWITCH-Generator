#!/usr/bin/env bash
# Fetch the models listed in config/models.yaml into models/ and verify their SHA-256.
# Idempotent: a file whose checksum already matches is left alone; a partial file is resumed.
#
#   scripts/download-models.sh            all models with "default: true"
#   scripts/download-models.sh --all      every model in the manifest
#   scripts/download-models.sh NAME ...   only these (the "name:" values)
#   scripts/download-models.sh --verify   check what is on disk, download nothing
#
# The manifest is read line by line (no YAML parser on a bare box): each model
# entry must list  name, file, url, sha256  and optionally default, one per line.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
MANIFEST="$ROOT/config/models.yaml"
DEST="${MODELS_DIR:-$ROOT/models}"
mkdir -p "$DEST"

mode=default; verify=0; want=()
for a in "$@"; do
  case "$a" in
    --all) mode=all ;;
    --verify) verify=1; mode=all ;;
    *) mode=named; want+=("$a") ;;
  esac
done

rc=0
handle() {  # name file url sha256 default
  local name=$1 file=$2 url=$3 sha=$4 def=$5
  [ -z "$name" ] && return 0
  if [ "$mode" = default ] && [ "$def" != true ]; then return 0; fi
  if [ "$mode" = named ] && [[ ! " ${want[*]} " == *" $name "* ]]; then return 0; fi
  local path="$DEST/$file"
  if [ -f "$path" ] && echo "$sha  $path" | sha256sum -c --status 2>/dev/null; then
    echo "ok        $file"
    return 0
  fi
  if [ "$verify" = 1 ]; then
    if [ -f "$path" ]; then echo "MISMATCH  $file"; else echo "missing   $file"; fi
    rc=1; return 0
  fi
  if [ -z "$url" ]; then
    echo "build     $file has no download URL (built locally, see config/models.yaml)"; rc=1; return 0
  fi
  echo "download  $file"
  curl -fSL --retry 3 -C - -o "$path" "$url" || { echo "FAILED    $file"; rc=1; return 0; }
  if echo "$sha  $path" | sha256sum -c --status; then
    echo "ok        $file ($(du -h "$path" | cut -f1))"
  else
    echo "MISMATCH  $file (kept for inspection; delete it to retry)"; rc=1
  fi
}

name=""; file=""; url=""; sha=""; def=""
while IFS= read -r line || [ -n "$line" ]; do
  line="${line%$'\r'}"
  case "$line" in
    "  - name:"*) handle "$name" "$file" "$url" "$sha" "$def"
                  name="${line#*name: }"; file=""; url=""; sha=""; def="" ;;
    "    file:"*)    file="${line#*file: }" ;;
    "    url:"*)     url="${line#*url: }" ;;
    "    sha256:"*)  sha="${line#*sha256: }" ;;
    "    default:"*) def="${line#*default: }" ;;
  esac
done < "$MANIFEST"
handle "$name" "$file" "$url" "$sha" "$def"
exit $rc
