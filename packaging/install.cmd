@echo off
rem Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
rem SPDX-License-Identifier: BSD-3-Clause-Clear

rem Install CodeCoverageAgent; double-click, or pass install.py options.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
if not "%~1"=="" exit /b %ERRORLEVEL%
pause
