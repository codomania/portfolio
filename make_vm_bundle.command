#!/bin/bash
# Double-click on the Mac to package the dashboard + your data for the Linux VM.
# Stop the dashboard first (close its Terminal window) so nothing is mid-save.
cd "$(dirname "$0")" || exit 1
export COPYFILE_DISABLE=1   # no macOS "._" metadata files in the archive
STAMP=$(date +%Y%m%d-%H%M)
OUT="$HOME/Desktop/portfolio-vm-$STAMP.tar.gz"
TMP=$(mktemp -d)
mkdir -p "$TMP/portfolio"
# consistent copy of the database even if something is still writing
python3 - "$TMP/portfolio/portfolio.db" <<'EOF'
import sqlite3, sys
src = sqlite3.connect("portfolio.db"); dst = sqlite3.connect(sys.argv[1]); src.backup(dst); dst.close()
EOF
cp -p *.py dashboard.html install.sh requirements.txt README.md icon.png icon-512.png "$TMP/portfolio/" 2>/dev/null; chmod +x "$TMP/portfolio/install.sh"
for f in settings.json manual_holdings.json notified.json sectors.json; do [ -f "$f" ] && cp -p "$f" "$TMP/portfolio/"; done
cp -Rp data "$TMP/portfolio/"
tar -czf "$OUT" -C "$TMP" portfolio
rm -rf "$TMP"
echo
echo "Bundle created: $OUT"
echo
echo "Copy it to the VM and install:"
echo "  scp \"$OUT\" <you>@<vm-address>:~/"
echo "  ssh <you>@<vm-address>"
echo "  tar -xzf $(basename "$OUT") && cd portfolio && chmod +x install.sh && ./install.sh"
echo
read -p "Press Enter to close…"
