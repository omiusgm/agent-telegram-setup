@echo off
setlocal DisableDelayedExpansion
call "%~dp0windows\launch.cmd" codex
exit /b %errorlevel%
