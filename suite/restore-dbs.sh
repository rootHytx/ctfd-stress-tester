#!/usr/bin/env bash
# Restore the monitor.db SQLite databases for the C1-* / C2 / C4 / D4 test runs.
#
# The 8 monitor.db files (149 MB each, ~1.2 GB total) share one identical
# 1.1M-row `flag_attempts` seed pool. To keep the repo small they are stored as
# a single deduplicated zstd archive (monitor-dbs.tar.zst, ~35 MB) instead of as
# raw files. This script unpacks them back to their original locations,
# byte-for-byte identical to the originals.
#
# Usage:  cd suite && ./restore-dbs.sh
#
# Requires: zstd, tar.

set -euo pipefail
cd "$(dirname "$0")"

ARCHIVE="monitor-dbs.tar.zst"

if [ ! -f "$ARCHIVE" ]; then
  echo "error: $ARCHIVE not found next to this script" >&2
  exit 1
fi
if ! command -v zstd >/dev/null 2>&1; then
  echo "error: zstd is required (e.g. 'sudo apt install zstd')" >&2
  exit 1
fi

echo "Restoring monitor.db files from $ARCHIVE ..."
zstd -d --long=31 -q -c "$ARCHIVE" | tar -xf -
echo "Done. Restored databases:"
find . -name '*.db' -newermt '-1 minute' -printf '  %p\n' 2>/dev/null || \
  find . -name '*.db' -printf '  %p\n'
