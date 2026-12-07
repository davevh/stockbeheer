@echo off
cd /d "%~dp0"
title Stockbeheer
if exist "python\python.exe" ("python\python.exe" app.py & goto :eof)
where py >nul 2>nul && (py app.py & goto :eof)
where python >nul 2>nul && (python app.py & goto :eof)
echo.
echo Python is niet gevonden. Neem contact op met Dave.
echo.
pause
