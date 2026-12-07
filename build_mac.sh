#!/bin/bash
# Maakt dist/Stockbeheer.dmg. Uitvoeren op een Mac:  bash build_mac.sh
set -e
cd "$(dirname "$0")"
python3 -m pip install --user --upgrade pyinstaller
python3 -m PyInstaller --noconfirm --clean --windowed --name Stockbeheer \
  --add-data "static:static" --add-data "data/stock.db:seed" app.py
rm -f dist/Stockbeheer.dmg
hdiutil create -volname Stockbeheer -srcfolder dist/Stockbeheer.app -ov -format UDZO dist/Stockbeheer.dmg
echo "Klaar: dist/Stockbeheer.dmg"
