@echo off
chcp 65001 >nul
cd /d "%~dp0"
python media_metadata_to_zhcn.py %*
pause
