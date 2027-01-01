#!/usr/bin/env bash
# Keep OS's orca-terminal send-guard wrappers first on PATH for non-login
# `bash -c` seats (such as Antigravity run_command, Codex, and Claude) (#1189).
#
# Chained pre-existing BASH_ENV (`OM_SEND_GUARD_ORIG_BASH_ENV`) (#1198):
# - Path expansion is intentionally restricted to leading `~`/`~/` and quote-safe
#   `$VAR`/`${VAR}` parameter expansion (no `eval`, no command substitution, no
#   quote reparsing), so literal `"`/`'` work and shell syntax is never executed.
# - loading keeps native Bash `BASH_ENV` semantics: stdout/stderr are inherited,
#   non-zero command/return status does not abort `bash -e -c` (and managed seats
#   still apply the send-guard PATH afterward), and an explicit
#   `exit N` terminates the shell with code N before the command runs.
if [ -n "${OM_SEND_GUARD_ORIG_BASH_ENV:-}" ] && [ -z "${_OM_ORCA_BASH_ENV_ACTIVE:-}" ]; then
  if _om_orig_bash_env="$(
    # Expand in a subshell using only positional parameters ($1..$4) and glob
    # prefix stripping (no eval, no =~ / BASH_REMATCH, no helper function in
    # the parent shell) so no caller variable or exported function is clobbered.
    # $1 = remaining input, $2 = leading tilde prefix, $3 = accumulated result, $4 = var name
    set -- "${OM_SEND_GUARD_ORIG_BASH_ENV}" "" "" ""
    case "$1" in
      "~"|"~/"*)
        set -- "${1#\~}" "${HOME:-}" "" ""
        ;;
    esac
    if [[ "$1" == *'$'* ]]; then
      while [[ "$1" == *'$'* ]]; do
        set -- "${1#*\$}" "$2" "$3${1%%\$*}" ""
        case "$1" in
          '{'[A-Za-z_]*'}'*)
            set -- "${1#'{'}" "$2" "$3" ""
            case "${1%%'}'*}" in
              *[!A-Za-z0-9_]*)
                set -- "{${1}" "$2" "$3$" ""
                continue
                ;;
            esac
            set -- "${1#*'}'}" "$2" "$3" "${1%%'}'*}"
            ;;
          [A-Za-z_]*)
            set -- "${1#"${1%%[!A-Za-z0-9_]*}"}" "$2" "$3" "${1%%[!A-Za-z0-9_]*}"
            ;;
          *)
            set -- "$1" "$2" "$3$" ""
            continue
            ;;
        esac
        if [[ "$-" == *u* ]] && [ -z "${!4+x}" ]; then
          exit 1
        fi
        set -- "$1" "$2" "$3${!4:-}" ""
      done
    fi
    set -- "$2$3$1"
    if [ -n "$1" ] \
      && [ "$1" != "/usr/local/lib/om/templates/orca-bash-env.sh" ] \
      && [ "$1" != "${BASH_SOURCE[0]:-}" ] \
      && ! [ "$1" -ef "/usr/local/lib/om/templates/orca-bash-env.sh" ] \
      && ! [ "$1" -ef "${BASH_SOURCE[0]:-}" ] \
      && [ -f "$1" ] && [ -r "$1" ]; then
      printf '%sx' "$1"
    else
      exit 1
    fi
  )" && [ -n "${_om_orig_bash_env}" ]; then
    _om_orig_bash_env="${_om_orig_bash_env%x}"
    _OM_ORCA_BASH_ENV_ACTIVE=1 . "${_om_orig_bash_env}" || true
  fi
  unset _om_orig_bash_env
fi
if [ -n "${ORCA_TERMINAL_HANDLE:-}" ] || [ -n "${ORCA_AGENT_SESSION_ID:-}" ] \
  || [ -n "${ORCA_STRUCTURED_SESSION:-}" ] || [ "${OM_CONTEXT:-}" = coding ] \
  || [ "${CE_CONTEXT:-}" = coding ] || [ -n "${OM_AGENT_UNIT:-}" ] \
  || [ -n "${CE_AGENT_UNIT:-}" ]; then
  case ":${PATH:-}:" in
    :/usr/local/lib/om/orca-terminal:*) ;;
    *) export PATH="/usr/local/lib/om/orca-terminal${PATH:+:$PATH}" ;;
  esac
fi
