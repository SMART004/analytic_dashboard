@echo off
cd /d "%~dp0"
set "APP_FILES_ONLY=1"
set "APP_SCRIPT=app_files_only.py"
call Lancer_Application_Bureau.bat
