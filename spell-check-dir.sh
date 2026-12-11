#!/usr/bin/env bash
# (c) Alexander Kostritsky 2024
# Zhuleek ne worui
# Nu ladno worui
#
# Find all .tex/.typ files and run the Russian spell checker once.
# The result is written as a single GitLab Code Quality JSON array.
#
# Optional per-repository ignore files (at the repository root):
#   spell-ignore.txt
#   .spellignore
# Lines starting with '#' are comments.  Both whole words and phrases are
# accepted; every Cyrillic word from a line is added to the ignore list.
#
# You can also disable individual lines in the source:
#   LaTeX: % spell:ignore      or  % spell:ignore-next
#   Typst: // spell:ignore     or  // spell:ignore-next

set -uo pipefail

ROOT_DIR="${1:-.}"
OUTPUT_FILE="${2:-gl-spelling-quality-report.json}"

if [ ! -d "$ROOT_DIR" ]; then
    echo "Error: Directory '$ROOT_DIR' not found" >&2
    exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DICT_ZIP="$SCRIPT_DIR/dicts/dict_pack_ru-aot-0.4.5.oxt"
GLOBAL_DICT="$SCRIPT_DIR/dicts/iu7.txt"

if [ ! -f "$DICT_ZIP" ]; then
    echo "Error: dictionary '$DICT_ZIP' not found" >&2
    exit 2
fi

if [ ! -f "$GLOBAL_DICT" ]; then
    echo "Error: word list '$GLOBAL_DICT' not found" >&2
    exit 2
fi

if [ -n "${PYTHON:-}" ]; then
    :
elif command -v python3 >/dev/null 2>&1; then
    PYTHON=python3
else
    PYTHON=python
fi

if ! command -v "$PYTHON" >/dev/null 2>&1; then
    echo "Error: '$PYTHON' not found" >&2
    exit 2
fi

echo "Searching for .tex/.typ files in: $ROOT_DIR"

# -print0 keeps file names with spaces/newlines intact; .git and build
# leftovers are pruned.
FILE_LIST=$(mktemp)
trap 'rm -f "$FILE_LIST"' EXIT

if ! find "$ROOT_DIR" \
    -type d \( \
        -name .git -o -name temp-repo-b -o -name node_modules -o \
        -name build -o -name out -o -name dist -o \
        -name .venv -o -name venv -o -name __pycache__ \
    \) -prune -o \
    -type f \( -name '*.tex' -o -name '*.typ' \) -print0 |
    sort -z >"$FILE_LIST"; then
    echo "Error: failed to enumerate .tex/.typ files" >&2
    exit 2
fi

FILES=()
while IFS= read -r -d '' file; do
    FILES+=("$file")
done <"$FILE_LIST"

if [ "${#FILES[@]}" -eq 0 ]; then
    echo "No .tex/.typ files found. Nothing to check."
    printf '[]\n' >"$OUTPUT_FILE"
    exit 0
fi

export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8

COMMAND=(
    "$PYTHON" "$SCRIPT_DIR/spell-check.py"
    --root "$ROOT_DIR"
    --dict-zip "$DICT_ZIP"
    --global-dict "$GLOBAL_DICT"
    --output "$OUTPUT_FILE"
    --max-major-words "${SPELL_RUS_MAX_MAJOR:-10}"
    --warn-major-words "${SPELL_RUS_WARN_MAJOR:-5}"
)

for ignore_file in "$ROOT_DIR/spell-ignore.txt" "$ROOT_DIR/.spellignore"; do
    if [ -f "$ignore_file" ]; then
        COMMAND+=(--project-ignore "$ignore_file")
    fi
done

COMMAND+=("${FILES[@]}")

"${COMMAND[@]}"
rc=$?

echo "Done! Results saved to: $OUTPUT_FILE"

# 0 -- clean (possibly with info/minor notes)
# 66 -- 5..10 distinct suspicious words: job is marked as a warning
# 1 -- more than 10 distinct suspicious words: spelling error
# 2 -- internal error
exit "$rc"
