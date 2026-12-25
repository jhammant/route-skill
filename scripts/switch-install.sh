#!/usr/bin/env bash
# Point this machine at the checkout this script is in: afterwards the route command (a copy
# pipx makes), the four Claude Code skills and ultra-progress all come from here.
#
#   scripts/switch-install.sh             switch, and record what was there before
#   scripts/switch-install.sh --dry-run   say what would change; change nothing
#   scripts/switch-install.sh --undo      put back what the last switch replaced
#
# pipx copies the code, so run this again after pulling to bring the route command up to date.
# It refuses while a `route ultra` run is going, because the run's later steps would follow
# new instructions with the old code; --force goes ahead anyway. That holds for --undo too.
# If a step fails, the links are put back, so the command and the skills still match.
set -euo pipefail

usage() { sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; }

dry_run=0 undo=0 force=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) dry_run=1 ;;
    --undo) undo=1 ;;
    --force) force=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "switch-install: unknown option: $arg" >&2; usage >&2; exit 2 ;;
  esac
done

repo=$(cd "$(dirname "$0")/.." && pwd -P)
skills=${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills
bin=$HOME/.local/bin
state=${ROUTE_STATE_DIR:-$HOME/.local/state/route}
record=$state/switch-install.undo

# Each link and what it should point at, as "link|target".
links=(
  "$skills/route|$repo/skill"
  "$skills/auto|$repo/skill-auto"
  "$skills/ultra|$repo/skill-ultra"
  "$skills/ultra-progress|$repo/skill-ultra-progress"
  "$bin/ultra-progress|$repo/skill-ultra-progress/ultra_progress.py"
)

say() { printf '%s\n' "$*"; }
run() { if [ "$dry_run" = 1 ]; then say "would run: $*"; else "$@"; fi; }

# The folder the route command was installed from, when pip recorded a local one; else nothing.
installed_from() {
  python3 - "$bin/route" <<'PY'
import json, sys
from pathlib import Path
from urllib.parse import unquote, urlparse
try:
    venv = Path(sys.argv[1]).resolve().parents[1]
    [found] = venv.glob("lib/python*/site-packages/route_skill-*.dist-info/direct_url.json")
    source = urlparse(json.loads(found.read_text(encoding="utf-8"))["url"])
    if source.scheme == "file":
        print(unquote(source.path))
except (OSError, ValueError, KeyError, IndexError, TypeError):
    pass
PY
}

# Runs that have not finished and whose route process is still there, one id per line.
live_runs() {
  python3 - "$state/ultra" <<'PY'
import json, os, sys
from pathlib import Path
for path in sorted(Path(sys.argv[1]).glob("*/progress.json")):
    try:
        progress = json.loads(path.read_text(encoding="utf-8"))
        if progress.get("state") in ("done", "failed", "planned", "cancelled", "interrupted"):
            continue
        os.kill(int(progress["pid"]), 0)
    except PermissionError:
        pass
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        continue
    print(path.parent.name)
PY
}

point() {  # point LINK TARGET: make LINK a link to TARGET, or remove it when TARGET is empty
  if [ -z "$2" ]; then
    run rm -f "$1"
  else
    [ -d "$(dirname "$1")" ] || run mkdir -p "$(dirname "$1")"
    run ln -sfn "$2" "$1"
  fi
}

# Put back every link a record names: lines of "link|PATH|WHAT IT POINTED AT" (nothing: it was not there).
# Goes through all of them, and fails when one could not be put back.
put_back() {
  local left=0
  while IFS='|' read -r kind first second; do
    [ "$kind" = link ] || continue
    if [ -e "$first" ] && [ ! -L "$first" ]; then
      echo "switch-install: $first is no longer a link; left alone" >&2
      left=1
    elif [ "$(readlink "$first" 2>/dev/null || true)" = "$second" ]; then
      say "unchanged: $first -> ${second:-nothing}"
    else
      say "restore: $first -> ${second:-nothing (it was not there before)}"
      point "$first" "$second" || left=1
    fi
  done < "$1"
  return "$left"
}

command -v pipx >/dev/null || { echo "switch-install: pipx is not on PATH (https://pipx.pypa.io)" >&2; exit 1; }
running=$(live_runs | tr '\n' ' ')
if [ -n "$running" ] && [ "$force" = 0 ]; then
  echo "switch-install: a route ultra run is going (${running% }); wait for it, or pass --force" >&2
  [ "$dry_run" = 1 ] || exit 1
fi

if [ "$undo" = 1 ]; then
  [ -f "$record" ] || { echo "switch-install: nothing to undo (no $record)" >&2; exit 1; }
  source_before=$(sed -n 's/^source|\(.*\)|$/\1/p' "$record")
  switched_to=$(sed -n 's/^to|\(.*\)|$/\1/p' "$record")
  source_now=$(installed_from)
  # The route command first. If pipx fails, no link has moved yet, so the skills still match
  # the command, and the record stays for another try.
  if [ -z "$source_before" ] && [ -n "$switched_to" ] && [ "$source_now" = "$switched_to" ]; then
    # There was no route command before, or not one from a folder: only the owner knows which.
    echo "switch-install: the route command still comes from $switched_to, and what was there before was not" \
      "installed from a folder. Install that again, or run: pipx uninstall route-skill. Then run --undo again;" \
      "the links were left as they are" >&2
    exit 1
  elif [ -n "$source_before" ] && [ "$source_before" != "$source_now" ]; then
    run pipx install --force "$source_before" || {
      echo "switch-install: pipx could not install from $source_before; the links were left as they are" >&2
      exit 1
    }
  else
    say "route command: unchanged"
  fi
  put_back "$record" || {
    echo "switch-install: not everything could be put back; clear what is named above, then run --undo again" >&2
    exit 1
  }
  run rm -f "$record"
  exit 0
fi

# Check everything before changing anything.
for entry in "${links[@]}"; do
  link=${entry%%|*} target=${entry#*|}
  [ -e "$target" ] || { echo "switch-install: $target is missing from this checkout" >&2; exit 1; }
  if [ -e "$link" ] && [ ! -L "$link" ]; then
    echo "switch-install: $link is a real file or folder, not a link; move it away first" >&2
    exit 1
  fi
done

source_before=$(installed_from)
changes=0
before="source|$source_before|"$'\n'"to|$repo|"$'\n'
[ "$source_before" = "$repo" ] || changes=1
for entry in "${links[@]}"; do
  link=${entry%%|*} target=${entry#*|}
  now=$(readlink "$link" 2>/dev/null || true)
  before+="link|$link|$now"$'\n'
  [ "$now" = "$target" ] || changes=1
done

# What was there goes into a pending record first. It becomes the record --undo reads only
# once the switch has completed; if a link cannot be made, pipx fails or the script is stopped,
# the links go back and an older record is left as it was.
pending=$record.pending
give_up() {
  trap - INT TERM
  echo "switch-install: $1; putting the links back" >&2
  if put_back "$pending" >/dev/null; then
    rm -f "$pending"
  else
    echo "switch-install: some links could not be put back; $pending says what they were" >&2
  fi
  [ -z "$source_before" ] || echo "switch-install: if route no longer runs: pipx install --force $source_before" >&2
  exit 1
}
if [ "$dry_run" = 0 ]; then
  mkdir -p "$state"
  printf '%s' "$before" > "$pending"
  trap 'give_up "stopped"' INT TERM
fi

for entry in "${links[@]}"; do
  link=${entry%%|*} target=${entry#*|}
  now=$(readlink "$link" 2>/dev/null || true)
  if [ "$now" = "$target" ]; then
    say "unchanged: $link -> $target"
  else
    say "link: $link -> $target (now: ${now:-nothing})"
    point "$link" "$target" || give_up "could not make $link"
  fi
done
say "route command: install from $repo (now: ${source_before:-not installed from a folder})"
run pipx install --force "$repo" || give_up "pipx could not install from $repo"
if [ "$dry_run" = 1 ]; then
  say "dry run: nothing was changed"
  exit 0
fi
trap - INT TERM
# A second run from the same place changes nothing worth undoing; the older record is kept then.
if [ "$changes" = 1 ]; then
  mv -f "$pending" "$record"
  say "done. To go back: $0 --undo"
else
  rm -f "$pending"
  say "done. Nothing pointed anywhere else, so there is nothing new to undo."
fi
