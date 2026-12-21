#!/bin/bash
# PC2Sonos uninstaller for Debian and Ubuntu. On Windows use Settings > Apps.
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[[ "$(uname -s)" == "Linux" ]] && exec bash "$HERE/uninstall_linux.sh" "$@"
echo "This is for Debian and Ubuntu; on Windows use Settings > Apps." >&2
exit 1
