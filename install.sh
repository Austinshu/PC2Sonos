#!/bin/bash
# PC2Sonos installer for Debian and Ubuntu. On Windows use install.ps1.
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[[ "$(uname -s)" == "Linux" ]] && exec bash "$HERE/install_linux.sh" "$@"
echo "This is for Debian and Ubuntu; on Windows use install.ps1." >&2
exit 1
