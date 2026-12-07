@echo off
rem Maakt dist\Stockbeheer.exe. Uitvoeren op een Windows-pc met Python.
cd /d "%~dp0"
py -m pip install --upgrade pyinstaller
py -m PyInstaller --noconfirm --clean --onefile --noconsole --name Stockbeheer ^
  --add-data "static;static" --add-data "data\stock.db;seed" app.py
echo Klaar: dist\Stockbeheer.exe
pause
