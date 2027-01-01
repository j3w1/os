#!/usr/bin/env bash
# The development gate: everything that must pass before a commit, in one command.
#   bash tests/run.sh          static checks, then the unit suite in parallel
#   bash tests/run.sh static   source, secrets, guidance and generated-content checks (seconds)
#   bash tests/run.sh tests    the unit suite only; options go to tools/run-tests.py
#   bash tests/run.sh plan     which checks the changes since origin/main need (tools/ci-plan.py)
#   bash tests/run.sh release [--base REF]  verify SHA256SUMS on a checkout or unpacked archive
# The unit tests are mocked; OM_LIVE_TESTS=1 adds the classes that inspect this machine. OM Browser's engine
# suite (node --test kit/browser/engine/test) runs inside them when its dependencies are installed
# (tests/test_browser_engine_suite.py: OM_BROWSER_ENGINE_MODULES, or the tree a release installed).
# On a checkout, run python3 tools/make-manifest.py first without committing SHA256SUMS; release checks never regenerate it.
set -Eeuo pipefail
unset OM_SUITE_LOCK_WAIT_US
ROOT=$(cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT"

# Remove OS's agent-terminal wrapper directories from PATH so mocked git fixtures resolve system git (#1197).
strip_wrapper_dirs() {
  [[ -n ${PATH+x} ]] || return 0
  local installed='/usr/local/lib/om/orca-terminal'
  local repo="$ROOT/kit/orca-terminal"
  local installed_real repo_real
  installed_real=$(cd -P -- "$installed" 2>/dev/null && pwd -P) || installed_real=$installed
  repo_real=$(cd -P -- "$repo" 2>/dev/null && pwd -P) || repo_real=$repo
  local rest="${PATH}:" entry norm resolved out='' sep=''
  while [[ $rest == *:* ]]; do
    entry=${rest%%:*}
    rest=${rest#*:}
    if [[ -n $entry ]]; then
      norm=$entry
      while [[ $norm == */ && $norm != / ]]; do norm=${norm%/}; done
      resolved=$(cd -P -- "$entry" 2>/dev/null && pwd -P) || resolved=$norm
      if [[ $norm == "$installed" || $norm == "$repo" || $resolved == "$installed_real" || $resolved == "$repo_real" ]]; then
        continue
      fi
    fi
    out="${out}${sep}${entry}"
    sep=':'
  done
  PATH=$out
  export PATH
}
strip_wrapper_dirs

# Side by side: none of these writes anything or needs another one (#1340). Every check runs to its end; their output
# follows in this order, and the first one that failed gives the exit code. The check of the stored times comes last.
STATIC_CHECKS=(
  'check-syntax.py'
  'check-secrets.py'
  'check-command-guidance.py'
  'render-command-reference.py --check'
  'render-model-strategy.py --check'
  'render-capabilities.py --check'
  'render-workflow.py --check'
  'render-inventory.py --check'
  'gen-theme.py --check'
)

static() {
  local check stream line held code number=0 status=0 streams=()
  for check in "${STATIC_CHECKS[@]}"; do
    # shellcheck disable=SC2086  # a check and its option are two words
    exec {stream}< <(code=0; python3 tools/$check || code=$?; printf '\nexit=%s' "$code")
    streams+=("$stream")
  done
  for stream in "${streams[@]}"; do
    held=
    code=0
    while IFS= read -r line; do
      if (( code )); then printf '%s\n' "$held"; fi
      held=$line
      code=1
    done <&"$stream"
    exec {stream}<&-
    if [[ -n $held ]]; then printf '%s\n' "$held"; fi      # output that ended without a newline
    # The subshell ends with exit=CODE on a line of its own. Anything else means the check broke off.
    code=1
    if [[ $line =~ ^exit=([0123456789]{1,3})$ ]]; then code=$((10#${BASH_REMATCH[1]})); fi
    if (( code )); then
      echo "FAIL  static check ${STATIC_CHECKS[$number]} (exit $code)"
      if (( status == 0 )); then status=$code; fi
    fi
    number=$((number + 1))
  done
  (( status == 0 )) || return "$status"
  python3 tools/run-tests.py --check-durations
}

# One whole-suite run at a time on this host: the whole-suite modes (no mode or its alias `all`, and `tests`
# without --only, --shard or --list) wait on a blocking flock. Static, plan, release, focused, shard and list runs
# never take it. Without flock it is a no-op. With flock, a lock that cannot be opened or taken stops
# the run (exit 2) rather than starting an unlocked suite; once held, the exit code is the suite's own. Children
# run with the lock descriptor closed.
whole_suite() {
  local word
  for word in "$@"; do
    if [[ $word == --only* || $word == --shard* || $word == --list ]]; then return 1; fi
  done
  return 0
}

whole_suite_lock() {
  command -v flock >/dev/null 2>&1 || return 0
  local lock=${OM_FULL_GATE_LOCK:-/tmp/om-full-gate.lock}   # one fixed path for every session kind
  if ! { exec 9>>"$lock"; } 2>/dev/null; then
    echo "run.sh: cannot open the whole-suite lock $lock; not starting an unlocked suite" >&2
    exit 2
  fi
  local lock_started lock_acquired
  lock_started=$(suite_uptime_cs) || lock_started=''
  if ! flock -n 9; then
    echo "run.sh: another whole-suite run holds $lock; waiting for it" >&2
    if ! flock 9; then
      echo "run.sh: cannot take the whole-suite lock $lock; not starting an unlocked suite" >&2
      exit 2
    fi
  fi
  export OM_FULL_GATE_LOCK=$lock   # the run that holds the lock is the gate: run-tests.py keeps its priority
  lock_acquired=$(suite_uptime_cs) || lock_acquired=''
  if [[ -n $lock_started && -n $lock_acquired ]] && (( 10#$lock_acquired >= 10#$lock_started )); then
    export OM_SUITE_LOCK_WAIT_US=$(((10#$lock_acquired - 10#$lock_started) * 10000))
  fi
}

suite_uptime_cs() {
  local uptime idle
  [[ -r /proc/uptime ]] && read -r uptime idle </proc/uptime && [[ $uptime =~ ^[0-9]{1,10}\.[0-9]{2}$ ]] || return 1
  printf '%s\n' "${uptime/./}"
}

release() {
  local base=origin/main
  if (( $# )); then
    if (( $# != 2 )) || [[ $1 != --base || -z $2 ]]; then
      echo "usage: bash tests/run.sh release [--base REF]" >&2
      return 2
    fi
    base=$2
  fi
  python3 tools/verify-release.py
}

case "${1:-all}" in
  static) static ;;
  tests) shift; if whole_suite "$@"; then whole_suite_lock; fi; python3 tools/run-tests.py "$@" 9>&- ;;
  plan) shift; python3 tools/ci-plan.py "$@" ;;
  release) shift; release "$@" ;;
  all) whole_suite_lock; static 9>&-; python3 tools/run-tests.py 9>&- ;;
  *) echo "usage: bash tests/run.sh [static | tests [options] | plan [--base REF] | release [--base REF]]" >&2; exit 2 ;;
esac
