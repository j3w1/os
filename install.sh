#!/usr/bin/env bash
# Fresh-machine bootstrap and control-plane recovery. One visible stage at a time;
# this is not an unattended wipe/reconfigure command, and it is not the routine
# update path: after foundation, every release is installed with
#   sudo omctl host update apply --commit FULL_COMMIT
set -Eeuo pipefail
ROOT=$(cd -- "$(dirname -- "$0")" && pwd)
role=${1:-};stage=${2:-}
if [[ $role != dev ]]; then
  echo 'Usage: bash install.sh dev preflight|home|foundation|recovery [stage arguments]'
  echo 'Read docs/build/REBUILD.md first. Every command identifies its machine; disk formatting requires exact confirmation.'
  echo 'Routine releases: sudo omctl host update apply --commit FULL_COMMIT   (or --tag TAG --commit FULL_COMMIT; Arch and tools: --system; Orca: --orca; both: --all)'
  exit 2
fi
[ "$#" -ge 2 ] || exit 2
shift 2
python3 -I -B "$ROOT/tools/verify-release.py"
export PYTHONPATH="$ROOT/kit/lib"
# Run as root from a checkout the owner may own later: leave no root-owned bytecode behind.
export PYTHONDONTWRITEBYTECODE=1
case "$stage" in
  preflight) exec python3 "$ROOT/kit/bin/omctl" link preflight "$role" "$@" ;;
  home) [[ $role == dev ]] || exit 2;exec bash "$ROOT/kit/00-prepare-home.sh" "$@" ;;
  foundation) exec python3 -c 'from om_install import main; import sys; sys.exit(main())' "$role" "$@" ;;
  # Recovery uses the reviewed runner's own tree, even when another checkout is
  # selected for updates. Isolated Python excludes CWD and inherited import paths.
  recovery) exec python3 -I -B -c 'import sys; sys.path.insert(0, sys.argv.pop(1)); from om_release import recovery_main; sys.exit(recovery_main())' "$ROOT/kit/lib" "$role" "$@" ;;
  *) echo 'Unknown stage. No action performed.' >&2;exit 2 ;;
esac
