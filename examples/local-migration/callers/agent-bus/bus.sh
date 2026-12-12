#!/usr/bin/env bash
if [[ -z "${CURRIERFORGE_WSL_DISTRO-}" || "${CURRIERFORGE_WSL_LAUNCHER-}" != /* || -z "${CURRIERFORGE_SWITCH_ROOT-}" ]]; then
  printf '%s\n' 'bus: set CURRIERFORGE_WSL_DISTRO, an absolute CURRIERFORGE_WSL_LAUNCHER, and CURRIERFORGE_SWITCH_ROOT' >&2
  exit 1
fi
export MSYS_NO_PATHCONV=1
IFS=: read -r -a wsl_entries <<< "${WSLENV-}"
passthrough=BUS_DIR/u:CURRIERFORGE_SWITCH_ROOT/u:CURRIERFORGE_LEGACY_WINDOWS_ALIAS/u
for entry in "${wsl_entries[@]}"; do
  case "${entry%%/*}" in
    BUS_DIR|CURRIERFORGE_SWITCH_ROOT|CURRIERFORGE_LEGACY_WINDOWS_ALIAS|'') ;;
    *) passthrough+=":$entry" ;;
  esac
done
export WSLENV="$passthrough"
exec wsl.exe -d "$CURRIERFORGE_WSL_DISTRO" --exec "$CURRIERFORGE_WSL_LAUNCHER" "$@"
